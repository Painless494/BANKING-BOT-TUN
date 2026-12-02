"""Phase 0: a READ-ONLY storage audit of a TUN Bank database (point it at a backup or other copy).

    python scripts/storage_audit.py <path/to/tunbank.db> [--data-dir DIR] [--json out.json]

It never writes to the database (opened read-only, immutable) and never prints row contents: only table names, row counts and sizes.
No member data, no amounts, no keys, no tokens appear in the output. Run it on a BACKUP COPY, with the bot stopped or on a copy, so the
WAL has been merged (a database with an un-merged -wal next to it is reported as such).
"""
from __future__ import annotations

import argparse
import importlib.metadata as md
import json
import os
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Where each table keeps its time, to estimate growth per day (None = no time column worth using).
TIME_COL = {"pnw_records": "first_seen_at", "tax_records": "recorded_at", "ledger_entries": "created_at", "audit_log": "ts",
            "reconciliation_runs": "started_at", "alert_log": "ts", "member_notifications": "created_at", "transactions": "created_at",
            "price_snapshots": "fetched_at", "tax_turns": "announced_at", "game_plays": "played_at", "config_audit": "ts",
            "integrity_events": "created_at", "member_deposits": "created_at"}
# How each table is treated by the approved retention policy (docs/28_STORAGE_RETENTION.md).
CLASS = {
    "ledger_entries": "PERMANENT (hash chain)", "audit_log": "PERMANENT (hash chain)", "config_audit": "PERMANENT (hash chain)",
    "pnw_records": "PERMANENT (evidence, deletion blocked)", "tax_records": "PERMANENT (evidence, tied to pnw_records)",
    "price_snapshots": "PERMANENT (valuation evidence, deletion blocked)", "transactions": "PERMANENT", "balances": "PERMANENT",
    "members": "PERMANENT", "integrity_events": "PERMANENT", "game_plays": "PERMANENT", "game_prizes": "PERMANENT",
    "reconciliation_runs": "CLUTTER candidate (thin old OK runs; keep newest, all non-OK, one per day)",
    "alert_log": "CLUTTER candidate (Discord delivery log, older than retention)",
    "member_notifications": "CLUTTER candidate (delivered/skipped DMs older than retention)",
}
CHART_ONLY = {"matplotlib", "numpy", "pillow", "fonttools", "kiwisolver", "contourpy", "cycler", "pyparsing", "python-dateutil", "packaging"}


def dir_bytes(p: Path) -> int:
    t = 0
    for r, _, fs in os.walk(p):
        for f in fs:
            try:
                t += os.path.getsize(os.path.join(r, f))
            except OSError:
                pass
    return t


def audit_db(path: Path) -> dict:
    out: dict = {"file": path.name, "file_bytes": path.stat().st_size}
    out["wal_bytes"] = path.with_name(path.name + "-wal").stat().st_size if path.with_name(path.name + "-wal").exists() else 0
    out["shm_bytes"] = path.with_name(path.name + "-shm").stat().st_size if path.with_name(path.name + "-shm").exists() else 0
    out["wal_note"] = ("a -wal file sits next to this copy: its pages are NOT included below; audit a checkpointed backup" if out["wal_bytes"] else "no WAL beside this copy")
    con = sqlite3.connect(f"file:{path}?mode=ro&immutable=1", uri=True)
    con.row_factory = sqlite3.Row
    one = lambda q: con.execute(q).fetchone()[0]   # noqa: E731
    out.update(page_size=one("PRAGMA page_size"), pages=one("PRAGMA page_count"), free_pages=one("PRAGMA freelist_count"),
               auto_vacuum=one("PRAGMA auto_vacuum"), schema_version=(one("SELECT COALESCE(MAX(version),0) FROM schema_migrations") if con.execute(
                   "SELECT 1 FROM sqlite_master WHERE name='schema_migrations'").fetchone() else None))
    out["free_bytes_inside_file"] = out["free_pages"] * out["page_size"]
    try:                                                                                          # per-object sizes (tables AND indexes)
        sizes = {r[0]: r[1] for r in con.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name")}
        out["size_source"] = "dbstat (exact pages)"
    except sqlite3.Error:
        sizes, out["size_source"] = {}, "estimate (dbstat not available in this SQLite)"
    index_of = {r["name"]: r["tbl_name"] for r in con.execute("SELECT name, tbl_name FROM sqlite_master WHERE type='index'")}
    tables = [r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")]
    rows = []
    for t in tables:
        n = one(f'SELECT COUNT(*) FROM "{t}"')
        tbl = sizes.get(t, 0)
        idx = sum(s for name, s in sizes.items() if index_of.get(name) == t)
        total = tbl + idx
        row = {"table": t, "rows": n, "table_bytes": tbl, "index_bytes": idx, "total_bytes": total,
               "bytes_per_row": round(total / n) if n and total else None, "class": CLASS.get(t, "operational")}
        col = TIME_COL.get(t)
        if col and n:
            try:
                lo, hi = (con.execute(f'SELECT MIN("{col}"), MAX("{col}") FROM "{t}"').fetchone())
                row["first"], row["last"] = (lo or "")[:10], (hi or "")[:10]
            except sqlite3.Error:
                pass
        rows.append(row)
    rows.sort(key=lambda r: -r["total_bytes"])
    out["tables"] = rows
    out["tables_total_bytes"] = sum(r["total_bytes"] for r in rows)

    # ---- duplicate / redundant storage patterns (sizes only)
    dup = {}
    have = lambda t: t in tables   # noqa: E731
    if have("tax_records") and have("pnw_records"):
        r = con.execute("SELECT COUNT(*), COALESCE(SUM(LENGTH(p.raw_json)),0) FROM tax_records t JOIN pnw_records p ON p.id=t.pnw_record_id").fetchone()
        dup["tax_records_also_in_pnw_records"] = {"rows": r[0], "raw_json_bytes_in_pnw_records": r[1],
                                                  "note": "every tax record is stored twice (raw payload in pnw_records + summary in tax_records); both are permanent evidence"}
    if have("pnw_records"):
        r = con.execute("SELECT COALESCE(SUM(LENGTH(raw_json)),0), COUNT(*) FROM pnw_records").fetchone()
        dup["pnw_records_raw_payload_bytes"] = r[0]
    out["duplicate_storage"] = dup

    # ---- growth (per day, from the span of timestamps and bytes per row)
    growth = []
    for r in rows:
        if r.get("first") and r.get("last") and r["bytes_per_row"]:
            from datetime import date
            try:
                days = max((date.fromisoformat(r["last"]) - date.fromisoformat(r["first"])).days + 1, 1)
            except ValueError:
                continue
            per_day = r["rows"] / days
            growth.append({"table": r["table"], "rows_per_day": round(per_day, 1), "mb_per_month": round(per_day * 30 * r["bytes_per_row"] / 1e6, 2),
                           "span_days": days, "confidence": "low" if days < 14 or r["rows"] < 200 else "medium"})
    growth.sort(key=lambda g: -g["mb_per_month"])
    out["growth_estimate"] = {"tables": growth, "total_mb_per_month": round(sum(g["mb_per_month"] for g in growth), 2),
                              "uncertainty": "Extrapolated from the time span in THIS copy. A short span or a small sample (confidence 'low') says little about "
                                             "production. Re-run on a production backup with several weeks of data, and give the member count."}
    return out


def audit_backups(data_dir: Path, db_bytes: int, keep_daily: int, keep_pre: int) -> dict:
    b = data_dir / "backups"
    files = sorted(b.glob("*.db")) if b.exists() else []
    kinds: dict = {}
    for f in files:
        k = "pre-migration" if f.name.startswith("pre-migration") else "daily" if f.name.startswith("daily-") else "other"
        e = kinds.setdefault(k, {"files": 0, "bytes": 0})
        e["files"] += 1
        e["bytes"] += f.stat().st_size
    worst = (keep_daily + keep_pre) * db_bytes
    return {"present": kinds, "retention_defaults": {"daily": keep_daily, "pre_migration": keep_pre},
            "worst_case_local_footprint_bytes": worst, "worst_case_copies_of_db": keep_daily + keep_pre,
            "note": "Backups sit on the SAME volume as the database: at the defaults the local copies alone can reach this size."}


def audit_dependencies() -> dict:
    req = [re.split(r"[<>=!~ ]", l.strip())[0].lower() for l in (ROOT / "requirements.txt").read_text().splitlines() if l.strip() and not l.startswith("#")]
    dists = {}
    for d in md.distributions():
        name = (d.metadata["Name"] or "").lower()
        try:
            size = sum(f.locate().stat().st_size for f in (d.files or []) if f.locate().exists())
        except OSError:
            size = 0
        dists[name] = size
    top = sorted(dists.items(), key=lambda kv: -kv[1])[:12]
    chart = sum(s for n, s in dists.items() if n in CHART_ONLY)
    src = (ROOT / "tunbank" / "charts.py").read_text()
    return {"declared_requirements": req, "installed_top": [{"package": n, "bytes": s} for n, s in top],
            "chart_only_packages_installed_bytes": chart, "chart_only_packages": sorted(n for n in dists if n in CHART_ONLY),
            "charts_essential_to_banking": False,
            "evidence": "matplotlib is imported lazily inside tunbank/charts.py and a missing package raises a friendly ChartError; /chart is the only user "
                        "(no ledger, balance, withdrawal, deposit, grant or reconciliation code imports it)." if "import matplotlib" in src else "see charts.py",
            "note": "Sizes are measured on the machine running this audit; the deployment image will differ. ConsoleX counts everything in the server directory."}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("db")
    ap.add_argument("--data-dir", default=None)
    ap.add_argument("--json", default=None)
    a = ap.parse_args()
    path = Path(a.db)
    data_dir = Path(a.data_dir) if a.data_dir else path.parent
    rep = {"database": audit_db(path)}
    rep["backups"] = audit_backups(data_dir, rep["database"]["file_bytes"], 30, 10)
    rep["dependencies"] = audit_dependencies()
    st = os.statvfs(data_dir)
    rep["volume"] = {"measured_by": "os.statvfs of the data directory (inside the container)", "total_bytes": st.f_blocks * st.f_frsize,
                     "free_bytes": st.f_bavail * st.f_frsize, "data_dir_bytes": dir_bytes(data_dir),
                     "note": "Platform dashboards (Railway) or the Pterodactyl API (ConsoleX) may show a different or delayed figure."}
    mb = lambda n: f"{n / 1e6:,.2f} MB"   # noqa: E731
    d = rep["database"]
    print(f"DATABASE {d['file']}: {mb(d['file_bytes'])}  WAL {mb(d['wal_bytes'])}  SHM {mb(d['shm_bytes'])}  schema v{d['schema_version']}  "
          f"free-inside-file {mb(d['free_bytes_inside_file'])}  sizes: {d['size_source']}")
    print(f"  {d['wal_note']}")
    print("\nLARGEST TABLES (incl. indexes)")
    for r in d["tables"][:10]:
        print(f"  {r['table']:26s}{r['rows']:>9,} rows {mb(r['total_bytes']):>11}  {str(r['bytes_per_row'] or '-'):>6} B/row   {r['class']}")
    print("\nDUPLICATE / REDUNDANT STORAGE")
    for k, v in d["duplicate_storage"].items():
        print(f"  {k}: {v}")
    g = d["growth_estimate"]
    print(f"\nGROWTH ESTIMATE ~{g['total_mb_per_month']} MB/month  ({g['uncertainty']})")
    for t in g["tables"][:6]:
        print(f"  {t['table']:26s}{t['rows_per_day']:>9} rows/day  {t['mb_per_month']:>8} MB/month  confidence {t['confidence']}")
    b = rep["backups"]
    print(f"\nLOCAL BACKUPS present: {b['present'] or 'none'}; at default retention up to {b['worst_case_copies_of_db']} copies = {mb(b['worst_case_local_footprint_bytes'])}")
    dep = rep["dependencies"]
    print(f"\nDEPENDENCIES: chart-only packages installed here = {mb(dep['chart_only_packages_installed_bytes'])}; charts essential to banking: {dep['charts_essential_to_banking']}")
    v = rep["volume"]
    print(f"\nVOLUME ({v['measured_by']}): total {mb(v['total_bytes'])}, free {mb(v['free_bytes'])}, data dir {mb(v['data_dir_bytes'])}")
    if a.json:
        Path(a.json).write_text(json.dumps(rep, indent=2))
        print(f"\nmachine-readable summary: {a.json}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
