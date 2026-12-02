"""Storage monitoring, the emergency gate, safe cleanup and SQLite maintenance.

Priorities, in order: (1) financial integrity, (2) never lose a record, (3) keep the bot useful.
  * This module NEVER deletes ledger, hash-chain, audit, PnW, tax, price or any other permanent evidence. The only deletions it can
    make are the three clutter categories in `CLEANUP_CATEGORIES`, and only when explicitly enabled and a verified off-site backup exists.
  * At the emergency level it refuses NEW money movement (through ledger.assert_can_mutate, before any record or send is created).
    Payments already recorded finish; money that already left the bank is still booked; inbound tax and deposit records are still read
    (PnW only shows about 14 days of history, so inbound ingestion is never paused on purpose).
  * Alerts go through a plain Discord webhook (and a heartbeat URL) that need no database write, so they work when the disk is full.
"""
from __future__ import annotations

import asyncio
import dataclasses
import datetime as dt
import json
import logging
import os
import shutil
import sqlite3
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import ledger as L
from .config import cfg_int
from .credentials import redact, register_secret
from .util import now_iso, utcnow

log = logging.getLogger("tunbank.storage")

LEVELS = ("NORMAL", "MONITOR", "WARNING", "URGENT", "CRITICAL", "EMERGENCY")
RANK = {n: i for i, n in enumerate(LEVELS)}
LEVEL_TEXT = {
    "NORMAL": "Normal", "MONITOR": "Routine monitoring", "WARNING": "Warning", "URGENT": "Urgent: archive / approved cleanup",
    "CRITICAL": "Critical: administrator action required", "EMERGENCY": "EMERGENCY: new money movement is refused",
}
MB = 1024 * 1024
# Money-moving operations the emergency gate refuses (see ledger.assert_can_mutate). "release" is allowed on purpose: it only frees funds.
GATED_OPS = frozenset({"withdraw", "convert", "lock", "adjust", "import"})


# ---------------------------------------------------------------------------------------------------- measurement
@dataclasses.dataclass
class Measurement:
    source: str
    ok: bool
    used_bytes: int = 0
    capacity_bytes: int = 0
    detail: str = ""

    @property
    def free_bytes(self) -> int:
        return max(self.capacity_bytes - self.used_bytes, 0)

    @property
    def used_pct(self) -> float:
        return 100.0 * self.used_bytes / self.capacity_bytes if self.capacity_bytes else 0.0


def dir_bytes(path: Path) -> int:
    total = 0
    for root, _, files in os.walk(path, followlinks=False):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def host_mode() -> str:
    """volume = the data directory is on its own volume whose size the OS reports (Railway). directory = a quota on the server's folder
    (ConsoleX / Pterodactyl): the OS shows the host's whole disk, so the folder is measured against a configured capacity."""
    mode = os.environ.get("STORAGE_MODE", "auto").lower()
    if mode in ("volume", "directory"):
        return mode
    return "directory" if (os.environ.get("PTERO_URL") or os.environ.get("STORAGE_CAPACITY_MB")) else "volume"


def measure_container(data_dir: Path, root: Path | None = None, capacity_mb: str = "") -> Measurement:
    """What the bot itself can see, right now. Always available, never delayed."""
    root = Path(os.environ.get("STORAGE_ROOT") or root or data_dir)
    try:
        if host_mode() == "directory":
            cap = str(capacity_mb or os.environ.get("STORAGE_CAPACITY_MB") or "").strip()
            if not cap.replace(".", "", 1).isdigit():
                return Measurement("container (folder size)", False, detail="capacity unknown: set STORAGE_CAPACITY_MB (for example 512)")
            return Measurement("container (folder size)", True, dir_bytes(root), int(float(cap) * MB), f"folder {root.name}/ measured against the configured capacity")
        du = shutil.disk_usage(data_dir)
        return Measurement("container (volume)", True, du.used, du.total, "df of the data volume")
    except OSError as exc:
        return Measurement("container", False, detail=f"could not measure: {type(exc).__name__}")


def _http_json(url: str, headers: dict, timeout: float = 15.0) -> dict:
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:                    # noqa: S310 - https URL from the owner's own configuration
        return json.loads(r.read().decode())


def measure_pterodactyl_sync(base: str, key: str, server_id: str) -> Measurement:
    """ConsoleX runs Pterodactyl: the panel's client API reports the server's disk use and its disk limit. The figure can lag the real one."""
    h = {"Authorization": f"Bearer {key}", "Accept": "Application/vnd.pterodactyl.v1+json"}
    try:
        res = _http_json(f"{base.rstrip('/')}/api/client/servers/{server_id}/resources", h)["attributes"]
        info = _http_json(f"{base.rstrip('/')}/api/client/servers/{server_id}", h)["attributes"]
        limit_mb = int(info.get("limits", {}).get("disk", 0) or 0)
        used = int(res["resources"]["disk_bytes"])
        if not limit_mb:
            return Measurement("pterodactyl API", False, used, 0, "the panel reports no disk limit")
        return Measurement("pterodactyl API", True, used, limit_mb * MB, f"server state {res.get('current_state', '?')}; the panel's disk figure may lag")
    except (urllib.error.URLError, KeyError, ValueError, TimeoutError, OSError) as exc:
        return Measurement("pterodactyl API", False, detail=f"unavailable ({type(exc).__name__})")


def breakdown(data_dir: Path, root: Path | None = None) -> dict:
    """Where the bytes are, in sizes only: databases, WAL/SHM, backups, logs, everything else."""
    out = {"database_files": 0, "wal": 0, "shm": 0, "backups": 0, "logs": 0}
    for p in Path(data_dir).rglob("*"):
        try:
            if not p.is_file():
                continue
            n, size = p.name, p.stat().st_size
        except OSError:
            continue
        if "backups" in p.parts or "platform-backups" in p.parts:
            out["backups"] += size
        elif n.endswith("-wal"):
            out["wal"] += size
        elif n.endswith("-shm"):
            out["shm"] += size
        elif n.endswith(".db"):
            out["database_files"] += size
    for p in Path(root or data_dir).glob("*.log"):
        out["logs"] += p.stat().st_size
    return out


@dataclasses.dataclass
class Snapshot:
    taken_at: str
    container: Measurement
    platform: Measurement | None
    effective: Measurement
    level: str
    gate_reason: str | None
    parts: dict
    note: str = ""


def thresholds(conn) -> dict:
    return {"status": cfg_int(conn, "storage_pct_status"), "warning": cfg_int(conn, "storage_pct_warning"), "urgent": cfg_int(conn, "storage_pct_urgent"),
            "critical": cfg_int(conn, "storage_pct_critical"), "gate_pct": cfg_int(conn, "storage_gate_pct"), "gate_free_mb": cfg_int(conn, "storage_gate_free_mb")}


def classify(used_pct: float, free_bytes: int, th: dict) -> tuple[str, str | None]:
    """(level, reason the emergency gate is on or None). The gate trips on whichever comes first: the % used or the free-space floor."""
    if used_pct >= th["gate_pct"]:
        return "EMERGENCY", f"{used_pct:.0f}% used (gate at {th['gate_pct']}%)"
    if th["gate_free_mb"] and free_bytes <= th["gate_free_mb"] * MB:
        return "EMERGENCY", f"only {free_bytes / MB:.0f} MB free (gate at {th['gate_free_mb']} MB)"
    for name, key in (("CRITICAL", "critical"), ("URGENT", "urgent"), ("WARNING", "warning"), ("MONITOR", "status")):
        if used_pct >= th[key]:
            return name, None
    return "NORMAL", None


def take_snapshot(data_dir: Path, th: dict, capacity_mb: str = "", root: Path | None = None, platform: Measurement | None = None) -> Snapshot:
    c = measure_container(data_dir, root, capacity_mb)
    candidates = [m for m in (c, platform) if m is not None and m.ok]
    if not candidates:
        eff = c if not c.ok else (platform or c)
        return Snapshot(now_iso(), c, platform, eff, "NORMAL", None, breakdown(data_dir, root), "No measurement is available: storage is NOT being monitored right now.")
    eff = max(candidates, key=lambda m: m.used_pct)                          # the more worrying figure decides
    level, gate = classify(eff.used_pct, eff.free_bytes, th)
    note = ""
    if platform is not None and platform.ok and c.ok and abs(platform.used_pct - c.used_pct) >= 5:
        note = (f"The two measurements differ ({c.source} {c.used_pct:.0f}% vs {platform.source} {platform.used_pct:.0f}%). The platform figure can lag; "
                f"the higher one is used for safety.")
    return Snapshot(now_iso(), c, platform, eff, level, gate, breakdown(data_dir, root), note)


# ---------------------------------------------------------------------------------------------------- alerts that need no database
def post_webhook(url: str, text: str, role_ids=(), timeout: float = 15.0) -> bool:
    """A plain Discord webhook POST (standard library only). Works when the database is unwritable and when the event loop is busy."""
    if not url:
        return False
    body = {"content": (" ".join(f"<@&{r}>" for r in role_ids) + " " + text).strip()[:1900], "allowed_mentions": {"parse": ["roles"]}}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "TUNBank-storage/1"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout):                   # noqa: S310
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning("storage webhook failed: %s", redact(type(exc).__name__))
        return False


def ping_heartbeat(url: str, failing: bool, summary: str, timeout: float = 10.0) -> bool:
    """A dead-man's-switch ping (for example healthchecks.io). The external service alerts when pings STOP, so a crashed bot is noticed."""
    if not url:
        return False
    target = url.rstrip("/") + ("/fail" if failing else "")
    req = urllib.request.Request(target, data=summary[:500].encode(), method="POST", headers={"User-Agent": "TUNBank-storage/1"})
    try:
        with urllib.request.urlopen(req, timeout=timeout):                   # noqa: S310
            return True
    except Exception as exc:  # noqa: BLE001
        log.warning("heartbeat ping failed: %s", type(exc).__name__)
        return False


def alert_settings() -> dict:
    """Where alerts go. From the environment only: nothing personal is hard-coded in the source."""
    roles = [r.strip() for r in os.environ.get("STORAGE_ALERT_ROLE_IDS", "").replace(";", ",").split(",") if r.strip().isdigit()]
    hook = os.environ.get("STORAGE_ALERT_WEBHOOK_URL", "").strip()
    beat = os.environ.get("STORAGE_HEARTBEAT_URL", "").strip()
    for secret in (hook, beat, os.environ.get("PTERO_API_KEY", "")):
        register_secret(secret)                                              # never appears in a log line
    return {"webhook": hook, "roles": roles, "channel_id": os.environ.get("STORAGE_ALERT_CHANNEL_ID", "").strip(), "heartbeat": beat}


# ---------------------------------------------------------------------------------------------------- the gate
def gate_on(conn) -> bool:
    return L.get_state(conn, "storage_gate") == "1"


def set_gate(conn, on: bool, reason: str, actor: str = "system:storage") -> bool:
    """Switch the emergency gate for this database. True if it changed. Recorded in the audit chain."""
    if gate_on(conn) == on:
        return False
    L.set_state(conn, "storage_gate", "1" if on else "0")
    L.set_state(conn, "storage_gate_reason", reason if on else "")
    L.audit(conn, actor, "STORAGE_GATE_ON" if on else "STORAGE_GATE_OFF", "storage", {"reason": reason})
    return True


def gate_message(conn) -> str:
    return ("STORAGE GATE: the server is running out of space, so new money movement is refused to protect the books. Payments already in progress "
            f"finish and deposits are still recorded. Reason: {L.get_state(conn, 'storage_gate_reason', '') or 'low storage'}. "
            "An administrator must free space (see /storage status); the bot resumes by itself once storage is healthy and the integrity checks pass.")


def integrity_ok(db) -> tuple[bool, str]:
    """May the gate be lifted? Only if the books verify: no emergency lock, no blocking findings, both hash chains intact."""
    with db.read() as conn:
        st = L.integrity_state(conn)
        if st["state"] in ("EMERGENCY_LOCK", "RECONCILIATION_REQUIRED"):
            return False, f"integrity state is {st['state']}"
        for table in ("ledger_entries", "audit_log"):
            if not L.verify_chain(conn, table)["ok"]:
                return False, f"the {table} hash chain does not verify"
        if conn.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            return False, "the database failed a quick integrity check"
    return True, ""


# ---------------------------------------------------------------------------------------------------- the monitor
class Monitor:
    """Measures, classifies, alerts and gates. One per process; the databases of every alliance are passed in by the bot."""

    def __init__(self, data_dir: Path, home_db, databases, root: Path | None = None, platform_probe=None, notify_channel=None, on_urgent=None):
        self.data_dir, self.home_db, self.databases, self.root = Path(data_dir), home_db, databases, root
        self.platform_probe = platform_probe          # () -> Measurement | None   (sync; run in a thread)
        self.notify_channel = notify_channel          # async (text) -> None   posts in the private alert channel through the bot
        self.on_urgent = on_urgent                    # async () -> None       safe archival / approved cleanup / maintenance
        self.last_level = "NORMAL"
        self.last_alert_at: float = 0.0
        self.last: Snapshot | None = None
        self.fault_at: str | None = None
        self._resume_blocked_note = ""

    # -- the disk-full hook (called from any thread): warn at once, no database needed
    def on_fault(self, db, exc) -> None:
        self.fault_at = now_iso()
        cfg = alert_settings()
        post_webhook(cfg["webhook"], f"🚨 **TUN Bank: a database write FAILED because the disk is full** ({Path(db.path).name}). "
                     "The transaction was rolled back completely, so no balance is half-changed. Free space now; see /storage status.", cfg["roles"])

    async def _record(self, kind: str, snap: Snapshot, detail: str = "", notified: bool = False):
        def write():
            with self.home_db.tx() as conn:
                conn.execute("INSERT INTO storage_events(ts,kind,level,used_pct,free_bytes,source,detail,notified) VALUES(?,?,?,?,?,?,?,?)",
                             (now_iso(), kind, snap.level, round(snap.effective.used_pct, 2), snap.effective.free_bytes, snap.effective.source, detail[:400], int(notified)))
        try:
            await asyncio.to_thread(write)
        except Exception:  # noqa: BLE001 - a full disk must not stop the alerts that follow
            log.warning("could not record a storage event (the disk may be full)")

    async def _tell(self, text: str, critical: bool) -> bool:
        cfg = alert_settings()
        sent = await asyncio.to_thread(post_webhook, cfg["webhook"], text, cfg["roles"] if critical else ())
        if self.notify_channel is not None:
            try:
                await self.notify_channel(text, critical)
                sent = True
            except Exception:  # noqa: BLE001
                log.warning("could not post the storage alert in Discord")
        if not sent:
            log.error("STORAGE ALERT could not be delivered anywhere: %s", redact(text))
        return sent

    def _describe(self, s: Snapshot) -> str:
        e = s.effective
        return (f"{LEVEL_TEXT[s.level]} · **{e.used_pct:.0f}% used** · {e.free_bytes / MB:.0f} MB free of {e.capacity_bytes / MB:.0f} MB "
                f"(source: {e.source})" + (f" · {s.note}" if s.note else ""))

    async def run_once(self) -> Snapshot:
        with self.home_db.read() as conn:
            th, cap = thresholds(conn), cfg_text(conn, "storage_capacity_mb")
            interval_h = max(cfg_int(conn, "storage_realert_hours"), 1)
        plat = None
        if self.platform_probe is not None:
            plat = await asyncio.to_thread(self.platform_probe)
        snap = await asyncio.to_thread(take_snapshot, self.data_dir, th, cap, self.root, plat)
        self.last = snap
        prev, now = self.last_level, time.monotonic()
        rose, fell = RANK[snap.level] > RANK[prev], RANK[snap.level] < RANK[prev]
        if not snap.effective.ok:
            await self._tell("⚠️ **TUN Bank cannot measure its storage right now** (" + snap.effective.detail + "). Space is NOT being monitored.", True)
        if rose or (RANK[snap.level] >= RANK["WARNING"] and now - self.last_alert_at >= interval_h * 3600):
            if RANK[snap.level] >= RANK["WARNING"]:
                icon = {"WARNING": "⚠️", "URGENT": "🟠", "CRITICAL": "🔴", "EMERGENCY": "🚨"}[snap.level]
                await self._tell(f"{icon} **TUN Bank storage {snap.level}**: {self._describe(snap)}", snap.level in ("CRITICAL", "EMERGENCY"))
                self.last_alert_at = now
            await self._record("LEVEL", snap, "", True)
        elif fell:
            await self._record("LEVEL", snap, f"was {prev}")
            if RANK[prev] >= RANK["WARNING"]:
                await self._tell(f"✅ TUN Bank storage is back to **{snap.level}**: {self._describe(snap)}", False)
        self.last_level = snap.level
        await self._apply_gate(snap, th)
        if RANK[snap.level] >= RANK["URGENT"] and self.on_urgent is not None:
            try:
                await self.on_urgent()
            except Exception:  # noqa: BLE001
                log.exception("the urgent storage actions failed")
        cfg = alert_settings()
        if cfg["heartbeat"]:
            await asyncio.to_thread(ping_heartbeat, cfg["heartbeat"], RANK[snap.level] >= RANK["CRITICAL"] or not snap.effective.ok,
                                    f"{snap.level} {snap.effective.used_pct:.0f}% used, {snap.effective.free_bytes // MB} MB free")
        return snap

    async def _apply_gate(self, snap: Snapshot, th: dict):
        for name, db in self.databases():
            try:
                def state():
                    with db.read() as conn:
                        return gate_on(conn)
                on = await asyncio.to_thread(state)
                if snap.gate_reason and not on:
                    def trip():
                        with db.tx() as conn:
                            return set_gate(conn, True, snap.gate_reason)
                    if await asyncio.to_thread(trip):
                        await self._record("GATE_ON", snap, f"{name}: {snap.gate_reason}", True)
                        await self._tell(f"🚨 **Emergency storage gate ON for {name}**: new money movement is refused. {snap.gate_reason}. "
                                         "Deposits and tax records are still being recorded; payments in progress finish.", True)
                elif on and not snap.gate_reason:
                    healthy = snap.effective.used_pct <= th["gate_pct"] - 5 and snap.effective.free_bytes > th["gate_free_mb"] * MB * 1.5
                    if not healthy:
                        continue                                              # inside the hysteresis band: stay gated, avoid flapping
                    ok, why = await asyncio.to_thread(integrity_ok, db)
                    if not ok:
                        if why != self._resume_blocked_note:
                            self._resume_blocked_note = why
                            await self._record("RESUME_BLOCKED", snap, f"{name}: {why}")
                            await self._tell(f"⚠️ Storage is healthy again for {name}, but the gate stays ON: {why}. An administrator must review.", True)
                        continue

                    def release():
                        with db.tx() as conn:
                            return set_gate(conn, False, "storage healthy and integrity checks passed")
                    if await asyncio.to_thread(release):
                        self._resume_blocked_note = ""
                        await self._record("GATE_OFF", snap, name, True)
                        await self._tell(f"✅ Storage gate OFF for {name}: storage is healthy and the integrity checks passed.", False)
            except Exception:  # noqa: BLE001 - one database failing must never stop the others being protected
                log.exception("could not apply the storage gate to %s", name)
                if snap.gate_reason:
                    await self._tell(f"🚨 Storage is at EMERGENCY level but the gate could NOT be switched on for {name} (the database cannot be written). "
                                     "Banking writes will fail safely and roll back completely, but free space immediately.", True)


def cfg_text(conn, key: str) -> str:
    from .config import cfg_get
    return cfg_get(conn, key)


# ---------------------------------------------------------------------------------------------------- safe cleanup (non-evidentiary only)
CLEANUP_CATEGORIES = {
    "alert_log": "Discord alert delivery log older than the retention period. The financial record of each event is in the ledger and audit log.",
    "member_notifications": "Delivered or skipped member-DM records older than the retention period. Pending and failed ones are never touched.",
    "reconciliation_runs": "Old reconciliation runs thinned to one per day after the retention period. Every non-OK run, every run inside the "
                           "retention period and the newest run are always kept, so the last-head check and the daily history stay intact.",
}


def last_verified_backup(conn):
    return conn.execute("SELECT finished_at, label FROM offsite_runs WHERE kind='BACKUP' AND status='OK' ORDER BY id DESC LIMIT 1").fetchone()


def verified_backup_age_days(conn) -> float | None:
    r = last_verified_backup(conn)
    if not r or not r["finished_at"]:
        return None
    from .util import parse_iso
    return (utcnow() - parse_iso(r["finished_at"])).total_seconds() / 86400


def _cut(days: int) -> str:
    return (utcnow() - dt.timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def archived_periods(conn) -> list:
    """Months that have a VERIFIED off-site archive. Cleanup may only touch rows belonging to these months."""
    return [r[0] for r in conn.execute("SELECT DISTINCT period FROM archive_index WHERE kind='ARCHIVE' AND status='VERIFIED'")]


def _in(col: str, periods: list) -> tuple:
    return (f"substr({col},1,7) IN ({','.join('?' * len(periods))})", list(periods)) if periods else ("0", [])


def cleanup_plan(conn) -> dict:
    """What a cleanup WOULD remove, with counts. Reads only. A row is only ever a candidate if it is older than its retention period AND its
    month already has a verified off-site archive (the archive contains these tables), so nothing is removed that is not already safe elsewhere."""
    a, n, r = (cfg_int(conn, "storage_keep_alert_log_days"), cfg_int(conn, "storage_keep_notifications_days"), cfg_int(conn, "storage_keep_recon_days"))
    months = archived_periods(conn)
    wa, pa = _in("ts", months)
    wn, pn = _in("created_at", months)
    plan = {"alert_log": {"retention_days": a, "rows": conn.execute(f"SELECT COUNT(*) FROM alert_log WHERE ts<? AND {wa}", [_cut(a), *pa]).fetchone()[0]},
            "member_notifications": {"retention_days": n, "rows": conn.execute(
                f"SELECT COUNT(*) FROM member_notifications WHERE status IN ('SENT','SKIPPED') AND created_at<? AND {wn}", [_cut(n), *pn]).fetchone()[0]},
            "reconciliation_runs": {"retention_days": r, "rows": len(_recon_victims(conn, _cut(r), months))}}
    for cat, p in plan.items():
        p["why"] = CLEANUP_CATEGORIES[cat]
        p["archived_months"] = len(months)
    return plan


def _recon_victims(conn, cutoff: str, months: list) -> list:
    """OK runs older than the cutoff whose month is archived, except the last OK run of each UTC day, the newest run overall, and the newest run
    that carries a ledger head (the 'previous head' the next reconciliation compares with)."""
    keep_latest = {r[0] for r in conn.execute("SELECT MAX(id) FROM reconciliation_runs WHERE result='OK' GROUP BY substr(started_at,1,10)")}
    newest = conn.execute("SELECT MAX(id) FROM reconciliation_runs").fetchone()[0]
    newest_head = conn.execute("SELECT MAX(id) FROM reconciliation_runs WHERE ledger_head_id IS NOT NULL").fetchone()[0]
    keep = keep_latest | {newest, newest_head}
    where, args = _in("started_at", months)
    return [r[0] for r in conn.execute(f"SELECT id FROM reconciliation_runs WHERE result='OK' AND started_at<? AND {where} ORDER BY id", [cutoff, *args]) if r[0] not in keep]


def run_cleanup(db, actor: str = "system:storage", force: bool = False) -> dict:
    """Remove the approved clutter. Safe by construction: needs cleanup enabled (or force for an admin who read the dry-run), a verified off-site
    backup no older than storage_require_backup_days, and no emergency lock or open finding. Returns what was (or would be) removed."""
    with db.read() as conn:
        enabled = cfg_int(conn, "storage_cleanup_enabled") == 1
        need = cfg_int(conn, "storage_require_backup_days")
        age = verified_backup_age_days(conn)
        st = L.integrity_state(conn)
        plan = cleanup_plan(conn)
    out = {"plan": plan, "executed": False, "removed": {}, "reason": ""}
    if not (enabled or force):
        out["reason"] = "cleanup is switched off (dry-run report only)"
    elif age is None or age > need:
        out["reason"] = f"no verified off-site backup newer than {need} days: nothing is removed until one exists"
    elif st["state"] in ("EMERGENCY_LOCK", "RECONCILIATION_REQUIRED"):
        out["reason"] = f"the bank is in {st['state']}: no cleanup while the books are under review"
    else:
        removed = {}
        with db.tx() as conn:
            a, n, r = plan["alert_log"]["retention_days"], plan["member_notifications"]["retention_days"], plan["reconciliation_runs"]["retention_days"]
            months = archived_periods(conn)
            wa, pa = _in("ts", months)
            wn, pn = _in("created_at", months)
            removed["alert_log"] = conn.execute(f"DELETE FROM alert_log WHERE ts<? AND {wa}", [_cut(a), *pa]).rowcount
            removed["member_notifications"] = conn.execute(
                f"DELETE FROM member_notifications WHERE status IN ('SENT','SKIPPED') AND created_at<? AND {wn}", [_cut(n), *pn]).rowcount
            victims = _recon_victims(conn, _cut(r), months)
            for i in range(0, len(victims), 500):
                chunk = victims[i:i + 500]
                conn.execute(f"DELETE FROM reconciliation_runs WHERE id IN ({','.join('?' * len(chunk))})", chunk)
            removed["reconciliation_runs"] = len(victims)
            L.audit(conn, actor, "STORAGE_CLEANUP", "clutter", {"removed": removed, "categories": list(CLEANUP_CATEGORIES)})
        out.update(executed=True, removed=removed)
    return out


# ---------------------------------------------------------------------------------------------------- SQLite maintenance
def maintenance(db, data_dir: Path, dry_run: bool = False) -> dict:
    """Checkpoint the WAL and compact the file (VACUUM), but only when it is SAFE: a verified recent off-site backup, enough free space for
    VACUUM's temporary copy, no payment or bulk batch in flight, and something worth reclaiming. Measures what was actually reclaimed."""
    before = db.file_sizes()
    out = {"before": before, "after": before, "vacuumed": False, "reason": "", "reclaimed_bytes": 0}
    with db.read() as conn:
        need_days = cfg_int(conn, "storage_require_backup_days")
        age = verified_backup_age_days(conn)
        busy = conn.execute("SELECT (SELECT COUNT(*) FROM transactions WHERE status IN ('PENDING','CONFIRMED','RECONCILIATION_REQUIRED','AWAITING_REVIEW')) + "
                            "(SELECT COUNT(*) FROM bulk_batches WHERE status='RUNNING')").fetchone()[0]
        free_pages = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
        locked = L.integrity_state(conn)["emergency_lock"]
    reclaimable = free_pages * page_size
    du = shutil.disk_usage(data_dir)
    needed = int(before["db"] * 2.2) + 50 * MB            # VACUUM in WAL mode writes a full copy through the WAL, then merges it back
    if age is None or age > need_days:
        out["reason"] = f"no verified off-site backup newer than {need_days} days"
    elif locked:
        out["reason"] = "emergency lock is active"
    elif busy:
        out["reason"] = f"{busy} payment(s) or batch(es) in flight: maintenance waits"
    elif reclaimable < max(5 * MB, before["db"] // 10):
        out["reason"] = f"only {reclaimable / MB:.1f} MB could be reclaimed: not worth the lock"
        if not dry_run:
            db.checkpoint("TRUNCATE")
            out["after"] = db.file_sizes()
    elif du.free < needed:
        out["reason"] = f"not enough free space for VACUUM ({du.free / MB:.0f} MB free, about {needed / MB:.0f} MB needed): not attempted"
    elif dry_run:
        out["reason"] = "dry run: VACUUM would run"
    else:
        db.vacuum()
        with db.read() as conn:
            ok = conn.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        out.update(vacuumed=True, after=db.file_sizes(), reason="" if ok else "quick_check FAILED after VACUUM: restore from the verified backup")
        out["ok"] = ok
        out["reclaimed_bytes"] = (before["db"] + before["wal"]) - (out["after"]["db"] + out["after"]["wal"])
    return out


class Hub:
    """What the commands and the bot loops share: the monitor, the off-site service and the list of databases."""

    def __init__(self, monitor: Monitor, offsite, databases):
        self.monitor, self.offsite, self.databases = monitor, offsite, databases   # databases() -> [(name, Database)] including the platform's

    def name_of(self, db) -> str:
        for n, d in self.databases():
            if d is db:
                return n
        return "home"
