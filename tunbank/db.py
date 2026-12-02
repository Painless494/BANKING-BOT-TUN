"""SQLite database access, safe migrations and backups."""
from __future__ import annotations

import contextlib
import logging
import os
import re
import sqlite3
import threading
from pathlib import Path

from .util import now_iso, sha256_bytes

log = logging.getLogger("tunbank.db")

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
DB_FILENAME = "tunbank.db"


class DatabaseError(Exception):
    pass


class Database:
    """One shared SQLite connection, guarded by a lock.

    - `with db.tx() as conn:` runs everything inside ONE all-or-nothing
      transaction (BEGIN IMMEDIATE ... COMMIT, or ROLLBACK on any error).
    - `with db.read() as conn:` is for read-only queries.
    """

    def __init__(self, path: str | os.PathLike, extra_migrations_dir: str | os.PathLike | None = None):
        # extra_migrations_dir: migrations that exist ONLY for this database (the platform registry's), applied after the shared ones.
        self.extra_migrations_dir = Path(extra_migrations_dir) if extra_migrations_dir else None
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = self._open()

    def _open(self) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.path), isolation_level=None, check_same_thread=False, timeout=30
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")  # safety over speed
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA journal_size_limit = 16777216")   # after a checkpoint the WAL file shrinks back to at most 16 MB instead of staying huge
        return conn

    # Functions called (best effort, never raising) when a write fails because the disk or the database is full. The storage monitor
    # registers one, so administrators are warned at once, even though nothing can be written to the database at that moment.
    fault_hooks: list = []

    @staticmethod
    def is_full_error(exc: BaseException) -> bool:
        return isinstance(exc, sqlite3.OperationalError) and any(w in str(exc).lower() for w in ("disk is full", "database or disk is full", "database is full"))

    def _note_fault(self, exc: BaseException) -> None:
        if self.is_full_error(exc):
            for hook in list(Database.fault_hooks):
                try:
                    hook(self, exc)
                except Exception:  # noqa: BLE001
                    pass

    @contextlib.contextmanager
    def tx(self):
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException as exc:
                self._rollback()
                self._note_fault(exc)
                raise
            else:
                try:
                    self.conn.execute("COMMIT")
                except BaseException as exc:
                    self._rollback()                      # a failed COMMIT (for example a full disk) must never leave a transaction open
                    self._note_fault(exc)
                    raise

    def _rollback(self) -> None:
        try:
            if self.conn.in_transaction:
                self.conn.execute("ROLLBACK")
        except sqlite3.Error:
            pass

    @contextlib.contextmanager
    def read(self):
        with self._lock:
            yield self.conn

    def close(self):
        with self._lock:
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            except sqlite3.Error:
                pass
            self.conn.close()

    # ------------------------------------------------------------ maintenance
    def checkpoint(self, mode: str = "PASSIVE") -> tuple:
        """Merge the WAL into the database file. TRUNCATE also shrinks the WAL file. Returns (busy, wal_pages, checkpointed_pages)."""
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            raise DatabaseError("unknown checkpoint mode")
        with self._lock:
            r = self.conn.execute(f"PRAGMA wal_checkpoint({mode})").fetchone()
        return tuple(r)

    def vacuum(self) -> None:
        """Rebuild the file so deleted pages are given back to the disk. Holds the database lock (banking waits) and needs free space of about
        the database's size: the caller (storage.maintenance) checks both BEFORE calling this."""
        with self._lock:
            if self.conn.in_transaction:
                raise DatabaseError("a transaction is open; not vacuuming")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            self.conn.execute("VACUUM")
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")

    def file_sizes(self) -> dict:
        def size(p: Path) -> int:
            try:
                return p.stat().st_size
            except OSError:
                return 0
        return {"db": size(self.path), "wal": size(self.path.with_name(self.path.name + "-wal")), "shm": size(self.path.with_name(self.path.name + "-shm"))}

    # ------------------------------------------------------------ backups
    def snapshot_to(self, dest: str | os.PathLike) -> Path:
        """A consistent copy taken through a SEPARATE read connection, so it never holds the banking lock.

        In WAL mode a reader does not block writers: the copy is one read snapshot (SQLite's online backup API, a single step), however
        busy the bot is, and banking carries on while it runs. The copy is integrity-checked and moved into place atomically."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".partial")
        tmp.unlink(missing_ok=True)
        src = sqlite3.connect(str(self.path), timeout=60)
        try:
            src.execute("PRAGMA query_only = ON")
            target = sqlite3.connect(str(tmp))
            try:
                src.backup(target)
            finally:
                target.close()
        finally:
            src.close()
        check = sqlite3.connect(str(tmp))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if result != "ok":
            tmp.unlink(missing_ok=True)
            raise DatabaseError(f"Snapshot failed its integrity check: {result}")
        os.replace(tmp, dest)
        return dest

    def backup_to(self, dest: str | os.PathLike) -> Path:
        """Make a consistent copy of the live database (safe while the bot runs)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".partial")
        if tmp.exists():
            tmp.unlink()
        with self._lock:
            target = sqlite3.connect(str(tmp))
            try:
                self.conn.backup(target)
            finally:
                target.close()
        check = sqlite3.connect(str(tmp))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        if result != "ok":
            tmp.unlink(missing_ok=True)
            raise DatabaseError(f"Backup failed its integrity check: {result}")
        os.replace(tmp, dest)
        return dest

    # --------------------------------------------------------- migrations
    def migrate(self, backup_dir: str | os.PathLike | None = None) -> list[str]:
        """Apply any new migration files. Takes a backup first if there is
        existing data. Returns the names of migrations applied."""
        with self._lock:
            self.conn.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                " version INTEGER PRIMARY KEY, name TEXT NOT NULL,"
                " checksum TEXT NOT NULL, applied_at TEXT NOT NULL)"
            )
            applied = {
                r["version"]: r
                for r in self.conn.execute("SELECT * FROM schema_migrations")
            }
            files = sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))
            if self.extra_migrations_dir is not None:
                files = sorted(files + list(self.extra_migrations_dir.glob("[0-9][0-9][0-9]_*.sql")), key=lambda f: f.name)
                versions = [int(f.name[:3]) for f in files]
                if len(versions) != len(set(versions)):
                    raise DatabaseError("The shared and platform-only migration files use the same version number twice.")
            pending = []
            for f in files:
                version = int(f.name[:3])
                text = f.read_bytes()
                checksum = sha256_bytes(text)
                if version in applied:
                    if applied[version]["checksum"] != checksum:
                        raise DatabaseError(
                            f"Migration {f.name} was edited after it was applied. "
                            "Never edit old migration files - add a new one instead."
                        )
                else:
                    pending.append((version, f, text, checksum))
            for v in applied:
                if not any(int(f.name[:3]) == v for f in files):
                    raise DatabaseError(
                        f"The database has migration {v} but that file is missing "
                        "from this version of the bot. Do NOT run an older bot version "
                        "against a newer database."
                    )
            if not pending:
                return []

            if applied and backup_dir:
                stamp = now_iso().replace(":", "").replace("-", "")
                bpath = Path(backup_dir) / f"pre-migration-{stamp}.db"
                self.backup_to(bpath)
                log.info("Pre-migration backup written to %s", bpath)

            done = []
            for version, f, text, checksum in pending:
                sql = text.decode("utf-8")
                script = (
                    "BEGIN IMMEDIATE;\n" + sql + "\n"
                    f"INSERT INTO schema_migrations(version,name,checksum,applied_at) "
                    f"VALUES({version}, '{f.name}', '{checksum}', '{now_iso()}');\n"
                    "COMMIT;"
                )
                try:
                    self.conn.executescript(script)
                except sqlite3.Error as exc:
                    with contextlib.suppress(sqlite3.Error):
                        self.conn.execute("ROLLBACK")
                    raise DatabaseError(
                        f"Migration {f.name} failed and was rolled back: {exc}"
                    ) from exc
                done.append(f.name)
                log.info("Applied migration %s", f.name)
            return done

    def integrity_ok(self) -> bool:
        with self._lock:
            return self.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def prune_backups(backup_dir: Path, keep_daily: int = 30, keep_premigration: int = 10):
    """Delete old automatic backups, keeping the newest ones."""
    for pattern, keep in (("daily-*.db", keep_daily), ("pre-migration-*.db", keep_premigration)):
        files = sorted(backup_dir.glob(pattern))
        for old in files[: max(0, len(files) - keep)]:
            old.unlink(missing_ok=True)


def safe_filename(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)[:80]
