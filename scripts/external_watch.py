"""An INDEPENDENT storage watcher: it runs outside the bot (for example as a scheduled GitHub Action), so a crashed bot is still noticed.
Standard library only. Reads the host's own figures from the Pterodactyl API (ConsoleX) and posts to a Discord webhook.

    PTERO_URL=https://panel.example PTERO_API_KEY=... PTERO_SERVER_ID=... DISCORD_WEBHOOK_URL=... python scripts/external_watch.py

Variables: STORAGE_WARN (default 50) STORAGE_CRIT (70) STORAGE_GATE (80)  STORAGE_ALERT_ROLE_IDS (comma separated)  WATCH_REPEAT_MINUTES (60)
Warnings repeat at most once per WATCH_REPEAT_MINUTES (judged by the minute of the hour it runs); critical and emergency levels, and a server
that is not running, alert on every run. Exit code 1 at critical, so the scheduled job shows red.
(Railway: the bot's own heartbeat to healthchecks.io is the independent detector; see docs/29_STORAGE_SETUP.md.)
"""
import datetime as dt
import json
import os
import sys
import urllib.request


def get(url, key):
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}", "Accept": "Application/vnd.pterodactyl.v1+json"})
    with urllib.request.urlopen(req, timeout=20) as r:   # noqa: S310
        return json.loads(r.read())["attributes"]


def post(url, text, roles):
    if not url:
        return
    body = {"content": (" ".join(f"<@&{r}>" for r in roles) + " " + text).strip()[:1900], "allowed_mentions": {"parse": ["roles"]}}
    urllib.request.urlopen(urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "User-Agent": "TUNBank-watch/1"}), timeout=15)   # noqa: S310


def main() -> int:
    e = os.environ
    base, key, sid = e.get("PTERO_URL", "").rstrip("/"), e.get("PTERO_API_KEY", ""), e.get("PTERO_SERVER_ID", "")
    hook = e.get("DISCORD_WEBHOOK_URL", "")
    roles = [r for r in e.get("STORAGE_ALERT_ROLE_IDS", "").replace(";", ",").split(",") if r.strip().isdigit()]
    warn, crit, gate = (float(e.get(k, d)) for k, d in (("STORAGE_WARN", 50), ("STORAGE_CRIT", 70), ("STORAGE_GATE", 80)))
    repeat = int(e.get("WATCH_REPEAT_MINUTES", 60))
    if not (base and key and sid):
        print("Set PTERO_URL, PTERO_API_KEY and PTERO_SERVER_ID.")
        return 2
    try:
        res = get(f"{base}/api/client/servers/{sid}/resources", key)
        info = get(f"{base}/api/client/servers/{sid}", key)
    except Exception as exc:  # noqa: BLE001
        msg = f"🔴 TUN Bank watcher: could not read the host's status ({type(exc).__name__}). The server or the panel may be down."
        print(msg)
        post(hook, msg, roles)
        return 1
    limit_mb = int(info.get("limits", {}).get("disk", 0) or 0)
    used = int(res["resources"]["disk_bytes"])
    state = res.get("current_state", "unknown")
    pct = 100.0 * used / (limit_mb * 1024 * 1024) if limit_mb else 0.0
    free_mb = max(limit_mb - used / 1024 / 1024, 0)
    line = f"state {state} · disk {pct:.0f}% used · {free_mb:.0f} MB free of {limit_mb} MB"
    print(line)
    minute = dt.datetime.now(dt.timezone.utc).minute
    quiet = repeat > 0 and minute >= 30 and repeat >= 60 or (repeat > 0 and minute % repeat >= 30 and repeat < 60)
    if state != "running":
        post(hook, f"🔴 **TUN Bank server is {state}.** {line}", roles)
        return 1
    if pct >= gate:
        post(hook, f"🚨 **TUN Bank storage EMERGENCY** (platform view): {line}. Banking refuses new money movement; free space now.", roles)
        return 1
    if pct >= crit:
        post(hook, f"🔴 **TUN Bank storage CRITICAL** (platform view): {line}.", roles)
        return 1
    if pct >= warn and not quiet:
        post(hook, f"⚠️ TUN Bank storage warning (platform view): {line}.", [])
    return 0


if __name__ == "__main__":
    sys.exit(main())
