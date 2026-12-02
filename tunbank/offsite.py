"""Off-site backups and monthly archives (encrypted, verified, indexed) for each database, through Google Drive.

What this does, and what it never does
  * BACKUP  = a consistent snapshot of the whole database, integrity- and hash-chain-checked, compressed, encrypted, uploaded, and verified on
              Drive (size + MD5). It is independent of archiving.
  * ARCHIVE = a monthly encrypted export of closed-month records (ledger, audit, PnW, tax, transactions, ...). It is a COPY: this module
              never deletes a single row from any ledger, audit, PnW or tax table.
  * Nothing local is removed until the off-site copy is verified, and a failure never deletes anything.
  * Secrets (keys, tokens) never appear in a log line, a Discord message or the index.
Each function takes (name, db): `name` is "home" or an alliance id, so every alliance database and the platform database are handled alike.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import hashlib
import json
import logging
import os
import re
import shutil
import sqlite3
from pathlib import Path

from . import archivecrypto as AC
from . import ledger as L
from .config import cfg_get, cfg_int
from .credentials import redact
from .gdrive import DriveAuthError, DriveClient, DriveError, DriveQuotaError
from .util import now_iso, parse_iso, utcnow

log = logging.getLogger("tunbank.offsite")
MB = 1024 * 1024

# Closed-month records that go into an archive: (table, SQL expression holding the record's own time). Missing tables are skipped and noted.
ARCHIVE_TABLES = [
    ("ledger_entries", "ts"), ("audit_log", "ts"), ("config_audit", "ts"), ("integrity_events", "ts"),
    ("transactions", "created_at"), ("pnw_records", "COALESCE(NULLIF(record_date,''),first_seen_at)"),
    ("tax_records", "COALESCE(NULLIF(record_date,''),recorded_at)"), ("tax_turns", "started_at"),
    ("adjustments", "created_at"), ("balance_transfers", "created_at"), ("conversions", "created_at"), ("deposit_intents", "created_at"),
    ("member_deposits", "created_at"), ("bulk_batches", "created_at"), ("disbursement_batches", "created_at"), ("grants", "created_at"),
    ("external_withdrawals", "created_at"), ("locks", "created_at"), ("loan_events", "ts"), ("loan_recoveries", "ts"),
    ("offshore_entries", "ts"), ("offshore_transfers", "created_at"), ("game_plays", "played_at"), ("game_prizes", "created_at"),
    ("deposit_resets", "created_at"), ("price_snapshots", "fetched_at"), ("nation_link_history", "at"),
    ("alert_log", "ts"), ("member_notifications", "created_at"), ("reconciliation_runs", "started_at"),
]
CHILDREN = [("tx_items", "tx_id", "transactions"), ("adjustment_items", "adjustment_id", "adjustments"),
            ("balance_transfer_lines", "transfer_id", "balance_transfers"), ("bulk_items", "batch_id", "bulk_batches"),
            ("disbursement_items", "batch_id", "disbursement_batches")]


class OffsiteError(Exception):
    """Safe to show to administrators."""


@dataclasses.dataclass
class JobResult:
    ok: bool
    kind: str
    label: str
    detail: str = ""
    run_id: int | None = None
    skipped: bool = False
    remote_id: str | None = None
    bytes: int = 0


def _latest_migration() -> int:
    from .db import MIGRATIONS_DIR
    return max(int(f.name[:3]) for f in MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def iso_week(d: dt.datetime) -> str:
    y, w, _ = d.isocalendar()
    return f"{y}-W{w:02d}"


class Offsite:
    def __init__(self, data_dir: Path, drive: DriveClient | None, notify=None, env=None, now=utcnow, root_name: str | None = None):
        self.data_dir, self.drive, self.notify = Path(data_dir), drive, notify
        self.env = env if env is not None else os.environ
        self.now = now
        self.root_name = root_name or self.env.get("GDRIVE_ROOT_FOLDER", "TUN Bank Records")
        self.tmp = self.data_dir / "offsite-tmp"
        self.local = self.data_dir / "offsite"
        self.lock = asyncio.Lock()                     # one job at a time: backup, archive and maintenance never overlap

    # ------------------------------------------------------------------ small helpers
    def _ts(self) -> str:
        """The service's own clock as an ISO time (the real clock in production; a fixed one in tests), used for every record it writes."""
        return self.now().strftime("%Y-%m-%dT%H:%M:%SZ")

    async def _tell(self, text: str, critical: bool = True):
        if self.notify is not None:
            try:
                await self.notify(redact(text), critical)
            except Exception:  # noqa: BLE001
                log.warning("could not deliver an off-site notification")

    def _free(self) -> int:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        return shutil.disk_usage(self.data_dir).free

    def _clean_tmp(self):
        shutil.rmtree(self.tmp, ignore_errors=True)
        self.tmp.mkdir(parents=True, exist_ok=True)

    def _run_start(self, db, kind: str, label: str) -> int | None:
        try:
            with db.tx() as c:
                return c.execute("INSERT INTO offsite_runs(kind,label,started_at,status) VALUES(?,?,?,'RUNNING')", (kind, label, self._ts())).lastrowid
        except Exception:  # noqa: BLE001 - a full disk must not prevent the attempt from being reported elsewhere
            log.warning("could not record the start of a %s run", kind)
            return None

    def _run_end(self, db, run_id, status: str, detail: str = "", bytes_: int | None = None, sha: str | None = None, remote: str | None = None):
        if run_id is None:
            return
        try:
            with db.tx() as c:
                c.execute("UPDATE offsite_runs SET status=?, finished_at=?, detail=?, bytes=?, sha256=?, remote_id=? WHERE id=?",
                          (status, self._ts(), redact(detail)[:300], bytes_, sha, remote, run_id))
        except Exception:  # noqa: BLE001
            log.warning("could not record the end of a run")

    async def _folder(self, parts: list) -> str:
        return await self.drive.ensure_folder([self.root_name, *parts])

    def _need_ready(self):
        if self.drive is None:
            raise OffsiteError("Google Drive is not configured (GDRIVE_CLIENT_ID / GDRIVE_CLIENT_SECRET / GDRIVE_REFRESH_TOKEN)")
        AC.current_key(self.env)

    # ------------------------------------------------------------------ verification of a snapshot before it is trusted
    @staticmethod
    def verify_snapshot(path: Path) -> dict:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            if con.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise OffsiteError("the snapshot failed SQLite's integrity check")
            ver = con.execute("SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0]
            heads = {}
            for table in ("ledger_entries", "audit_log"):
                v = L.verify_chain(con, table)
                if not v["ok"]:
                    raise OffsiteError(f"the snapshot's {table} hash chain does not verify: the books may be damaged. Nothing was deleted anywhere")
                row = con.execute(f"SELECT id, entry_hash FROM {table} ORDER BY id DESC LIMIT 1").fetchone()
                heads[table] = [row["id"], row["entry_hash"]] if row else None
            return {"schema_version": ver, "heads": heads}
        finally:
            con.close()

    # ------------------------------------------------------------------ weekly (or manual) full backup
    async def backup(self, name: str, db, label: str = "manual") -> JobResult:
        async with self.lock:
            return await self._backup(name, db, label)

    async def _backup(self, name: str, db, label: str) -> JobResult:
        run = self._run_start(db, "BACKUP", label)
        try:
            self._need_ready()
            self._clean_tmp()
            sizes = db.file_sizes()
            needed = int(sizes["db"] * 1.6) + 20 * MB                   # snapshot + the (smaller) encrypted copy, with margin
            if self._free() < needed:
                raise OffsiteError(f"not enough free space for a safe backup ({self._free() // MB} MB free, about {needed // MB} MB needed). "
                                   "Nothing was deleted; free space and run it again")
            stamp = self.now().strftime("%Y%m%dT%H%M%SZ")
            snap = self.tmp / f"{name}.snapshot.db"
            await asyncio.to_thread(db.snapshot_to, snap)
            info = await asyncio.to_thread(self.verify_snapshot, snap)
            kid, key = AC.current_key(self.env)
            plain_sha = await asyncio.to_thread(AC.file_sha256, snap)
            tmp_enc = self.tmp / "backup.tbk"
            enc = await asyncio.to_thread(AC.encrypt_file, snap, tmp_enc, key)
            snap.unlink(missing_ok=True)                                # the plaintext copy is gone as soon as it is encrypted
            check = await asyncio.to_thread(AC.verify_file, tmp_enc, AC.load_keys(self.env))
            if check["plain_sha256"] != plain_sha or enc["plain_sha256"] != plain_sha:
                raise OffsiteError("the encrypted backup does not decrypt back to the snapshot it was made from. It was NOT uploaded")
            fname = f"tunbank-{name}-{label}-{stamp}-{enc['sha256'][:8]}.tbk"
            when = self.now()
            folder = await self._folder([name, "backups", f"{when:%Y}", f"{when:%m}"])
            existing = await self.drive.find(fname, folder)
            if existing and existing.get("appProperties", {}).get("sha256") == enc["sha256"]:
                remote = existing                                       # already there with identical content: no duplicate upload
            else:
                remote = await self.drive.upload_file(tmp_enc, fname, folder, {"sha256": enc["sha256"], "kind": "BACKUP", "alliance": name, "label": label, "key_id": kid})
            await self.drive.verify(remote["id"], enc["bytes"], enc["md5"])
            local_copy = self.local / name
            local_copy.mkdir(parents=True, exist_ok=True)
            os.replace(tmp_enc, local_copy / fname)                     # kept locally (encrypted) only now that Drive verified it
            self._trim_local(local_copy, int(cfg_int_safe(db, "offsite_local_keep", 2)))
            period = iso_week(when)

            def index():
                with db.tx() as c:
                    c.execute("INSERT INTO archive_index(kind,period,version,record_count,counts_json,file_name,remote_id,remote_path,bytes,sha256,plain_sha256,key_id,"
                              "schema_version,created_at,verified_at,status) VALUES('BACKUP',?,COALESCE((SELECT MAX(version)+1 FROM archive_index WHERE kind='BACKUP' AND period=?),1),"
                              "0,?,?,?,?,?,?,?,?,?,?, ?,'VERIFIED')",
                              (period, period, json.dumps({"heads": info["heads"]}), fname, remote["id"], f"{self.root_name}/{name}/backups", enc["bytes"], enc["sha256"],
                               plain_sha, kid, info["schema_version"], self._ts(), self._ts()))
            await asyncio.to_thread(index)
            self._run_end(db, run, "OK", f"{enc['bytes'] // 1024} KiB uploaded and verified", enc["bytes"], enc["sha256"], remote["id"])
            self._clean_tmp()
            return JobResult(True, "BACKUP", label, "uploaded and verified", run, remote_id=remote["id"], bytes=enc["bytes"])
        except (OffsiteError, DriveError, AC.CryptoError, sqlite3.Error, OSError) as exc:
            return await self._failed(db, run, "BACKUP", label, name, exc)

    async def _failed(self, db, run, kind: str, label: str, name: str, exc: Exception) -> JobResult:
        msg = redact(str(exc) or type(exc).__name__)
        self._run_end(db, run, "FAILED", msg)
        self._clean_tmp()
        extra = " An administrator must authorise Google Drive again." if isinstance(exc, DriveAuthError) else ""
        await self._tell(f"🔴 **{kind.title()} FAILED for {name} ({label}):** {msg}.{extra} No records were deleted. "
                         "See `/storage status`.", True)
        return JobResult(False, kind, label, msg, run)

    @staticmethod
    def _trim_local(folder: Path, keep: int):
        """Keep the newest `keep` verified local encrypted copies. Only ever called after the off-site copy was verified."""
        files = sorted(folder.glob("tunbank-*.tbk"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[max(keep, 1):]:
            old.unlink(missing_ok=True)

    # ------------------------------------------------------------------ monthly archive (a copy; nothing is deleted)
    @staticmethod
    def _export_month(db_path: Path, period: str, out: Path) -> dict:
        """Write every closed-month record to `out` as JSON lines inside ONE read snapshot, so all tables agree with each other."""
        con = sqlite3.connect(str(db_path), timeout=60)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA query_only = ON")
        con.execute("BEGIN")
        try:
            present = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            counts, hashes, skipped = {}, {}, []
            with open(out, "wb") as f:
                def emit(table: str, cur):
                    h, n = hashlib.sha256(), 0
                    for row in cur:
                        line = (json.dumps({"t": table, "r": {k: (row[k] if not isinstance(row[k], bytes) else row[k].hex()) for k in row.keys()}},
                                           sort_keys=True, separators=(",", ":")) + "\n").encode()
                        f.write(line)
                        h.update(line)
                        n += 1
                    counts[table], hashes[table] = n, h.hexdigest()
                for table, expr in ARCHIVE_TABLES:
                    if table not in present:
                        skipped.append(table)
                        continue
                    emit(table, con.execute(f"SELECT * FROM {table} WHERE substr({expr},1,7)=? ORDER BY rowid", (period,)))
                for child, fk, parent in CHILDREN:
                    if child not in present or parent not in present:
                        skipped.append(child)
                        continue
                    expr = dict(ARCHIVE_TABLES)[parent]
                    emit(child, con.execute(f"SELECT * FROM {child} WHERE {fk} IN (SELECT id FROM {parent} WHERE substr({expr},1,7)=?) ORDER BY rowid", (period,)))
                heads = {}
                for t in ("ledger_entries", "audit_log"):
                    r = con.execute(f"SELECT id, entry_hash FROM {t} ORDER BY id DESC LIMIT 1").fetchone() if t in present else None
                    heads[t] = [r["id"], r["entry_hash"]] if r else None
                content = hashlib.sha256(json.dumps(sorted(hashes.items())).encode()).hexdigest()
                manifest = {"format": "TUN-BANK-ARCHIVE-1", "period": period, "exported_at": now_iso(), "schema_version": con.execute(
                    "SELECT COALESCE(MAX(version),0) FROM schema_migrations").fetchone()[0], "counts": counts, "table_sha256": hashes, "skipped": skipped,
                    "content_sha256": content, "chain_heads_at_export": heads,
                    "note": "A copy of closed-month records. Pending items are shown as they were at export; the live database remains the source of truth."}
                f.write((json.dumps({"manifest": manifest}, sort_keys=True, separators=(",", ":")) + "\n").encode())
            return manifest
        finally:
            con.rollback()
            con.close()

    @staticmethod
    def check_archive_stream(blocks) -> dict:
        """Re-read an archive from decrypted blocks and recompute every table's row count and hash. Returns the manifest if it all agrees."""
        counts, hashes, manifest, buf = {}, {}, None, b""
        for block in blocks:
            buf += block
            *lines, buf = buf.split(b"\n")
            for line in lines:
                obj = json.loads(line)
                if "manifest" in obj:
                    manifest = obj["manifest"]
                    continue
                t = obj["t"]
                counts[t] = counts.get(t, 0) + 1
                hashes.setdefault(t, hashlib.sha256()).update(line + b"\n")
        if buf.strip() or manifest is None:
            raise OffsiteError("the archive has no complete manifest at its end")
        for t, n in manifest["counts"].items():
            if counts.get(t, 0) != n:
                raise OffsiteError(f"archive table {t}: {counts.get(t, 0)} rows found, the manifest says {n}")
            if n and hashes[t].hexdigest() != manifest["table_sha256"][t]:
                raise OffsiteError(f"archive table {t} does not match its recorded checksum")
        return manifest

    def months_to_archive(self, db, now: dt.datetime | None = None) -> list:
        """Closed months (oldest first) that have records but no VERIFIED archive. The current month is never archived, and a month waits a
        day after it closes so late records settle."""
        now = now or self.now()
        with db.read() as c:
            first = c.execute("SELECT MIN(m) FROM (SELECT substr(ts,1,7) m FROM ledger_entries UNION ALL SELECT substr(ts,1,7) FROM audit_log "
                              "UNION ALL SELECT substr(COALESCE(NULLIF(record_date,''),first_seen_at),1,7) FROM pnw_records)").fetchone()[0]
            done = {r[0] for r in c.execute("SELECT period FROM archive_index WHERE kind='ARCHIVE' AND status='VERIFIED'")}
        if not first:
            return []
        out, y, m = [], int(first[:4]), int(first[5:7])
        cutoff = (now - dt.timedelta(days=1)).strftime("%Y-%m")
        while f"{y:04d}-{m:02d}" < cutoff:
            p = f"{y:04d}-{m:02d}"
            if p not in done:
                out.append(p)
            y, m = (y + 1, 1) if m == 12 else (y, m + 1)
        return out

    async def archive_month(self, name: str, db, period: str) -> JobResult:
        async with self.lock:
            return await self._archive_month(name, db, period)

    async def _archive_month(self, name: str, db, period: str) -> JobResult:
        run = self._run_start(db, "ARCHIVE", period)
        try:
            self._need_ready()
            self._clean_tmp()
            needed = int(min(db.file_sizes()["db"], 400 * MB) * 1.2) + 20 * MB
            if self._free() < needed:
                raise OffsiteError(f"not enough free space to build the {period} archive ({self._free() // MB} MB free, about {needed // MB} MB needed). Nothing was deleted")
            plain = self.tmp / f"{name}-{period}.jsonl"
            manifest = await asyncio.to_thread(self._export_month, db.path, period, plain)
            kid, key = AC.current_key(self.env)
            tmp_enc = self.tmp / "archive.tbk"
            enc = await asyncio.to_thread(AC.encrypt_file, plain, tmp_enc, key)
            plain.unlink(missing_ok=True)

            def reread():
                return self.check_archive_stream(AC.decrypt_blocks(tmp_enc, AC.load_keys(self.env)))
            again = await asyncio.to_thread(reread)
            if again["content_sha256"] != manifest["content_sha256"] or again["counts"] != manifest["counts"]:
                raise OffsiteError(f"the encrypted {period} archive does not read back as exported. It was NOT uploaded")
            total = sum(manifest["counts"].values())
            with db.read() as c:
                prior = c.execute("SELECT version, counts_json FROM archive_index WHERE kind='ARCHIVE' AND period=? AND status='VERIFIED' ORDER BY version DESC LIMIT 1", (period,)).fetchone()
            if prior and json.loads(prior["counts_json"]).get("content_sha256") == manifest["content_sha256"]:
                self._run_end(db, run, "SKIPPED", f"{period} is already archived with identical content (version {prior['version']})")
                self._clean_tmp()
                return JobResult(True, "ARCHIVE", period, "already archived, identical content", run, skipped=True)
            version = (prior["version"] + 1) if prior else 1
            fname = f"tunbank-{name}-archive-{period}-v{version}-{enc['sha256'][:8]}.tbk"
            folder = await self._folder([name, "archives", period[:4], period[5:7]])
            remote = await self.drive.find(fname, folder)
            if not (remote and remote.get("appProperties", {}).get("sha256") == enc["sha256"]):
                remote = await self.drive.upload_file(tmp_enc, fname, folder, {"sha256": enc["sha256"], "kind": "ARCHIVE", "alliance": name, "period": period,
                                                                                  "version": version, "key_id": kid})
            await self.drive.verify(remote["id"], enc["bytes"], enc["md5"])

            def index():
                with db.tx() as c:
                    c.execute("INSERT INTO archive_index(kind,period,version,record_count,counts_json,file_name,remote_id,remote_path,bytes,sha256,plain_sha256,key_id,"
                              "schema_version,created_at,verified_at,status) VALUES('ARCHIVE',?,?,?,?,?,?,?,?,?,?,?,?,?,?,'VERIFIED')",
                              (period, version, total, json.dumps({"content_sha256": manifest["content_sha256"], "counts": manifest["counts"]}), fname, remote["id"],
                               f"{self.root_name}/{name}/archives/{period[:4]}/{period[5:7]}", enc["bytes"], enc["sha256"], enc["plain_sha256"], kid,
                               manifest["schema_version"], self._ts(), self._ts()))
            await asyncio.to_thread(index)
            self._run_end(db, run, "OK", f"{total} records archived and verified (v{version})", enc["bytes"], enc["sha256"], remote["id"])
            self._clean_tmp()
            return JobResult(True, "ARCHIVE", period, f"{total} records, version {version}", run, remote_id=remote["id"], bytes=enc["bytes"])
        except (OffsiteError, DriveError, AC.CryptoError, sqlite3.Error, OSError, ValueError) as exc:
            return await self._failed(db, run, "ARCHIVE", period, name, exc)

    # ------------------------------------------------------------------ index mirror (survives the loss of the database)
    async def publish_index(self, name: str, db) -> bool:
        try:
            self._need_ready()
            with db.read() as c:
                rows = [dict(r) for r in c.execute("SELECT * FROM archive_index ORDER BY id")]
                runs = [dict(r) for r in c.execute("SELECT kind,label,started_at,finished_at,status,bytes,sha256,remote_id FROM offsite_runs ORDER BY id DESC LIMIT 50")]
            self._clean_tmp()
            raw = self.tmp / "index.json"
            raw.write_text(json.dumps({"alliance": name, "generated_at": now_iso(), "archive_index": rows, "recent_runs": runs}, sort_keys=True))
            kid, key = AC.current_key(self.env)
            enc = await asyncio.to_thread(AC.encrypt_file, raw, self.tmp / "index.tbk", key)
            raw.unlink(missing_ok=True)
            folder = await self._folder([name, "index"])
            fname = f"index-{name}-{self.now():%Y%m%d}-{enc['sha256'][:8]}.tbk"
            remote = await self.drive.find(fname, folder) or await self.drive.upload_file(self.tmp / "index.tbk", fname, folder, {"sha256": enc["sha256"], "kind": "INDEX"})
            await self.drive.verify(remote["id"], enc["bytes"], enc["md5"])
            kids = sorted(await self.drive.list_children(folder), key=lambda f: f.get("createdTime", ""), reverse=True)
            for old in kids[12:]:                                      # the mirror is a derived copy of the database's own index: only the newest 12 are kept
                await self.drive.delete(old["id"])
            self._clean_tmp()
            return True
        except (OffsiteError, DriveError, AC.CryptoError, sqlite3.Error, OSError) as exc:
            log.warning("index mirror not published: %s", redact(str(exc)))
            self._clean_tmp()
            return False

    # ------------------------------------------------------------------ restore test (a backup that cannot be restored is not a backup)
    async def restore_test(self, name: str, db) -> JobResult:
        async with self.lock:
            run = self._run_start(db, "RESTORE_TEST", "latest-backup")
            try:
                self._need_ready()
                with db.read() as c:
                    row = c.execute("SELECT * FROM archive_index WHERE kind='BACKUP' AND status='VERIFIED' ORDER BY id DESC LIMIT 1").fetchone()
                if not row:
                    raise OffsiteError("there is no verified backup to test yet")
                self._clean_tmp()
                need = int(row["bytes"] * 1.2) + int((db.file_sizes()["db"]) * 1.3) + 20 * MB
                if self._free() < need:
                    msg = f"not enough free space to test a restore ({self._free() // MB} MB free, about {need // MB} MB needed). Restoration is NOT being tested: run it off-server"
                    self._run_end(db, run, "SKIPPED", msg)
                    await self._tell(f"🟡 Restore test skipped for {name}: {msg}", False)
                    return JobResult(False, "RESTORE_TEST", "latest-backup", msg, run, skipped=True)
                enc_path = self.tmp / "dl.tbk"
                await self.drive.download(row["remote_id"], enc_path)
                if AC.file_sha256(enc_path) != row["sha256"]:
                    raise OffsiteError("the downloaded backup's checksum is not the recorded one")
                restored = self.tmp / "restored.db"
                out = await asyncio.to_thread(AC.decrypt_file, enc_path, restored, AC.load_keys(self.env))
                enc_path.unlink(missing_ok=True)
                if out["plain_sha256"] != row["plain_sha256"]:
                    raise OffsiteError("the restored database is not the one that was backed up")
                info = await asyncio.to_thread(self.verify_snapshot, restored)
                # the restored copy must be an earlier state of THIS bank: its newest ledger and audit entries must be identical in the live database
                con = sqlite3.connect(str(restored))
                con.row_factory = sqlite3.Row
                try:
                    for table, head in info["heads"].items():
                        if head:
                            with db.read() as c:
                                live = c.execute(f"SELECT entry_hash FROM {table} WHERE id=?", (head[0],)).fetchone()
                            if not live or live["entry_hash"] != head[1]:
                                raise OffsiteError(f"the restored {table} is not a prefix of the live one: the history differs")
                finally:
                    con.close()
                restored.unlink(missing_ok=True)
                self._run_end(db, run, "OK", "downloaded, decrypted, verified and matched to the live chains", row["bytes"], row["sha256"], row["remote_id"])
                self._clean_tmp()
                return JobResult(True, "RESTORE_TEST", "latest-backup", "restore verified", run)
            except (OffsiteError, DriveError, AC.CryptoError, sqlite3.Error, OSError) as exc:
                return await self._failed(db, run, "RESTORE_TEST", "latest-backup", name, exc)

    # ------------------------------------------------------------------ scheduling (called every few minutes)
    async def tick(self, name: str, db, now: dt.datetime | None = None, config_db=None) -> list:
        """Run whatever is due for this database: the weekly backup, one missing monthly archive, a periodic restore test. Never raises.
        `config_db` is where the switches are read (the platform owner's database), so an alliance's admins cannot switch off its backups."""
        now = now or self.now()
        out = []
        cfg = config_db or db
        try:
            with cfg.read() as c:
                backup_on = cfg_int(c, "offsite_backup_enabled") == 1
                archive_on = cfg_int(c, "offsite_archive_enabled") == 1
                weekday, hour = cfg_int(c, "offsite_backup_weekday"), cfg_int(c, "offsite_backup_hour_utc")
            slot = (now - dt.timedelta(days=now.weekday())).replace(hour=hour, minute=0, second=0, microsecond=0) + dt.timedelta(days=weekday)
            if slot > now:
                slot -= dt.timedelta(days=7)                       # the most recent scheduled time: a missed slot is caught up at once
            label = f"weekly-{iso_week(slot)}"
            with db.read() as c:
                done = c.execute("SELECT 1 FROM offsite_runs WHERE kind='BACKUP' AND label=? AND status='OK'", (label,)).fetchone()
                last = c.execute("SELECT started_at FROM offsite_runs WHERE kind='BACKUP' AND label=? ORDER BY id DESC LIMIT 1", (label,)).fetchone()
                tries = c.execute("SELECT COUNT(*) FROM offsite_runs WHERE kind='BACKUP' AND label=?", (label,)).fetchone()[0]
            due_at = slot
            recent = last and (now - parse_iso(last["started_at"])).total_seconds() < 1800
            if backup_on and not done and now >= due_at and not recent and tries < 8:
                out.append(await self.backup(name, db, label))
            if archive_on:
                todo = self.months_to_archive(db, now)
                if todo:
                    with db.read() as c:
                        failing = c.execute("SELECT started_at FROM offsite_runs WHERE kind='ARCHIVE' AND label=? AND status='FAILED' ORDER BY id DESC LIMIT 1", (todo[0],)).fetchone()
                    if not (failing and (now - parse_iso(failing["started_at"])).total_seconds() < 3600):
                        out.append(await self.archive_month(name, db, todo[0]))
            if any(r.ok and not r.skipped for r in out):
                await self.publish_index(name, db)
            if backup_on:
                with db.read() as c:
                    t = c.execute("SELECT finished_at FROM offsite_runs WHERE kind='RESTORE_TEST' AND status='OK' ORDER BY id DESC LIMIT 1").fetchone()
                    have = c.execute("SELECT 1 FROM archive_index WHERE kind='BACKUP' AND status='VERIFIED'").fetchone()
                if have and (not t or (now - parse_iso(t["finished_at"])).days >= 30):
                    with db.read() as c:
                        tried = c.execute("SELECT started_at FROM offsite_runs WHERE kind='RESTORE_TEST' ORDER BY id DESC LIMIT 1").fetchone()
                    if not (tried and (now - parse_iso(tried["started_at"])).total_seconds() < 86400):
                        out.append(await self.restore_test(name, db))
        except Exception:  # noqa: BLE001 - the scheduler must never take the bot down
            log.exception("off-site scheduler error for %s", name)
        return out

    # ------------------------------------------------------------------ retention of EXTERNAL backups (off by default)
    @staticmethod
    def plan_retention(files: list, weekly_keep: int = 8, monthly_keep: int = 12) -> dict:
        """Which backup files may be removed. Keeps the newest `weekly_keep`, then the first backup of each of the last `monthly_keep` months,
        and ALWAYS the newest one. `files` = [{"id","name"}] named like tunbank-<alliance>-<label>-<YYYYMMDDTHHMMSSZ>-<sha8>.tbk."""
        def stamp(f):
            m = re.search(r"-(\d{8}T\d{6}Z)-", f["name"])
            return m.group(1) if m else None
        dated = sorted([f for f in files if stamp(f)], key=stamp, reverse=True)
        keep = {f["id"] for f in dated[:max(weekly_keep, 1)]}
        seen_months = []
        for f in sorted(dated, key=stamp):                               # oldest first: the first backup of each month is the monthly one
            mo = stamp(f)[:6]
            if mo not in seen_months:
                seen_months.append(mo)
                if mo in sorted(set(stamp(x)[:6] for x in dated), reverse=True)[:monthly_keep]:
                    keep.add(f["id"])
        if dated:
            keep.add(dated[0]["id"])
        return {"keep": [f for f in dated if f["id"] in keep], "remove": [f for f in dated if f["id"] not in keep]}

    async def prune_external(self, name: str, db, dry_run: bool = True) -> dict:
        async with self.lock:
            self._need_ready()
            with db.read() as c:
                enabled = cfg_int(c, "offsite_prune_external") == 1
                newest = c.execute("SELECT remote_id FROM archive_index WHERE kind='BACKUP' AND status='VERIFIED' ORDER BY id DESC LIMIT 1").fetchone()
            root = await self._folder([name, "backups"])
            files = []

            async def walk(folder):
                for f in await self.drive.list_children(folder):
                    if f.get("mimeType") == "application/vnd.google-apps.folder":
                        await walk(f["id"])
                    else:
                        files.append(f)
            await walk(root)
            plan = self.plan_retention(files)
            removed = 0
            if enabled and not dry_run and newest and any(k["id"] == newest["remote_id"] for k in plan["keep"]):
                for f in plan["remove"]:
                    await self.drive.delete(f["id"])
                    removed += 1
            return {"keep": len(plan["keep"]), "would_remove": len(plan["remove"]), "removed": removed, "enabled": enabled}


def cfg_int_safe(db, key: str, default: int) -> int:
    try:
        with db.read() as c:
            return cfg_int(c, key)
    except Exception:  # noqa: BLE001
        return default


def status_summary(conn) -> dict:
    """Everything the status report needs about backups and archives, from the database's own records."""
    one = lambda q, *a: conn.execute(q, a).fetchone()   # noqa: E731
    b = one("SELECT created_at, verified_at, file_name, bytes, period, status FROM archive_index WHERE kind='BACKUP' ORDER BY id DESC LIMIT 1")
    vb = one("SELECT created_at, verified_at, period FROM archive_index WHERE kind='BACKUP' AND status='VERIFIED' ORDER BY id DESC LIMIT 1")
    va = one("SELECT created_at, period, record_count, version FROM archive_index WHERE kind='ARCHIVE' AND status='VERIFIED' ORDER BY id DESC LIMIT 1")
    archived = one("SELECT COALESCE(SUM(record_count),0) FROM (SELECT period, MAX(version) v, record_count FROM archive_index WHERE kind='ARCHIVE' AND status='VERIFIED' GROUP BY period)")[0]
    failed = [dict(r) for r in conn.execute(
        "SELECT kind,label,started_at,detail FROM offsite_runs r WHERE status='FAILED' AND started_at>=? AND NOT EXISTS "
        "(SELECT 1 FROM offsite_runs o WHERE o.kind=r.kind AND o.label=r.label AND o.status='OK')", ((utcnow() - dt.timedelta(days=14)).strftime("%Y-%m-%dT%H:%M:%SZ"),))]
    rt = one("SELECT finished_at, status, detail FROM offsite_runs WHERE kind='RESTORE_TEST' ORDER BY id DESC LIMIT 1")
    return {"last_backup": dict(b) if b else None, "last_verified_backup": dict(vb) if vb else None, "last_verified_archive": dict(va) if va else None,
            "archived_records": archived, "failed": failed, "restore_test": dict(rt) if rt else None,
            "backup_on": cfg_int(conn, "offsite_backup_enabled") == 1, "archive_on": cfg_int(conn, "offsite_archive_enabled") == 1}
