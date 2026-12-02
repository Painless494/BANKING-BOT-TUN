"""Recover from Google Drive on a trusted computer: list, restore a database backup, fetch and search an archive, verify a file.
Nothing here needs the bot or the host to be running. It needs the repo, Python with `cryptography`, and these variables:
GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET, GDRIVE_REFRESH_TOKEN, BACKUP_ENCRYPTION_KEY (and *_PREVIOUS for older files), optional GDRIVE_ROOT_FOLDER.

    python scripts/offsite_tool.py list [--alliance home]
    python scripts/offsite_tool.py fetch-backup --alliance home --out DIR [--latest | --name FILE]
    python scripts/offsite_tool.py fetch-archive --alliance home --period 2026-10 --out DIR
    python scripts/offsite_tool.py search --file DIR/archive-2026-10.jsonl [--table pnw_records] [--nation 123] [--contains text]
    python scripts/offsite_tool.py verify FILE.tbk
Retrieved records go ONLY to the folder you choose on your own machine. They are never sent to Discord.
"""
import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tunbank import archivecrypto as AC  # noqa: E402
from tunbank.gdrive import DriveClient, DriveError  # noqa: E402
from tunbank.offsite import Offsite  # noqa: E402


async def walk(drive, folder, prefix=""):
    out = []
    for f in await drive.list_children(folder):
        if f.get("mimeType") == "application/vnd.google-apps.folder":
            out += await walk(drive, f["id"], f"{prefix}{f['name']}/")
        else:
            out.append({**f, "path": prefix + f["name"]})
    return out


async def listing(drive, root, alliance):
    top = await drive.ensure_folder([root, alliance])
    return sorted(await walk(drive, top), key=lambda f: f.get("createdTime", ""))


async def main() -> int:
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("list", "fetch-backup", "fetch-archive"):
        p = sub.add_parser(name)
        p.add_argument("--alliance", default="home")
        if name != "list":
            p.add_argument("--out", required=True)
        if name == "fetch-backup":
            p.add_argument("--name")
            p.add_argument("--latest", action="store_true")
        if name == "fetch-archive":
            p.add_argument("--period", required=True)
    s = sub.add_parser("search")
    s.add_argument("--file", required=True)
    s.add_argument("--table")
    s.add_argument("--nation", type=int)
    s.add_argument("--contains")
    v = sub.add_parser("verify")
    v.add_argument("file")
    a = ap.parse_args()
    keys = AC.load_keys()

    if a.cmd == "verify":
        r = AC.verify_file(Path(a.file), keys)
        print(f"OK: decrypts and decompresses completely ({r['plain_bytes']:,} bytes, sha256 {r['plain_sha256'][:16]}...)")
        return 0
    if a.cmd == "search":
        n = 0
        for line in open(a.file, "rb"):
            o = json.loads(line)
            if "manifest" in o:
                continue
            r = o["r"]
            if a.table and o["t"] != a.table:
                continue
            if a.nation is not None and a.nation not in [v for k, v in r.items() if k.endswith("nation_id") or k in ("sender_id", "receiver_id", "member_nation_id", "dest_nation_id")]:
                continue
            if a.contains and a.contains.lower() not in line.decode().lower():
                continue
            print(json.dumps(o, sort_keys=True))
            n += 1
        print(f"-- {n} record(s)", file=sys.stderr)
        return 0

    drive = DriveClient.from_env()
    if drive is None:
        print("Set GDRIVE_CLIENT_ID, GDRIVE_CLIENT_SECRET and GDRIVE_REFRESH_TOKEN.")
        return 1
    root = os.environ.get("GDRIVE_ROOT_FOLDER", "TUN Bank Records")
    files = await listing(drive, root, a.alliance)
    if a.cmd == "list":
        for f in files:
            print(f"{f.get('createdTime', '')[:19]}  {int(f.get('size', 0)):>12,}  {f['path']}")
        return 0
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    if a.cmd == "fetch-backup":
        backs = [f for f in files if "/backups/" in "/" + f["path"] and f["name"].endswith(".tbk")]
        pick = next((f for f in backs if f["name"] == a.name), None) if a.name else (backs[-1] if backs else None)
        if not pick:
            print("No matching backup found. Use `list`.")
            return 1
        enc = out / pick["name"]
        await drive.download(pick["id"], enc)
        dest = out / f"restored-{a.alliance}.db"
        AC.decrypt_file(enc, dest, keys)
        info = Offsite.verify_snapshot(dest)
        print(f"Restored and verified: {dest}\n  schema version {info['schema_version']}, ledger head {info['heads']['ledger_entries']}, audit head {info['heads']['audit_log']}")
        print("Next: follow docs/30_RECOVERY_RUNBOOK.md (stage this file with /bankset restore, or place it as data/tunbank.db while the bot is stopped).")
        return 0
    if a.cmd == "fetch-archive":
        arch = [f for f in files if f["name"].startswith(f"tunbank-{a.alliance}-archive-{a.period}-")]
        if not arch:
            print(f"No archive for {a.period}. Use `list`.")
            return 1
        pick = sorted(arch, key=lambda f: f["name"])[-1]          # the highest version
        enc = out / pick["name"]
        await drive.download(pick["id"], enc)
        dest = out / f"archive-{a.period}.jsonl"
        AC.decrypt_file(enc, dest, keys)
        manifest = Offsite.check_archive_stream(iter([dest.read_bytes()]))
        print(f"Archive {a.period} verified: {sum(manifest['counts'].values()):,} records in {len(manifest['counts'])} tables -> {dest}")
        return 0
    return 1


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except (DriveError, AC.CryptoError) as exc:
        print("FAILED:", exc)
        sys.exit(1)
