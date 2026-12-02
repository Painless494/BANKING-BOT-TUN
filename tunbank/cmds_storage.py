"""/storage: the storage and backup status report, and the safe manual actions (backup, cleanup, maintenance, restore test).

Everything here is for administrators. Nothing shows a record, an amount, a key, a token or a URL: only sizes, counts, times and states.
"""
from __future__ import annotations

import asyncio
import os
from typing import Optional

import discord
from discord import app_commands

from . import alerts as A
from . import offsite as O
from . import storage as S
from .ui import Services, confirm, need_owner, reply, thinking

COLORS = {"NORMAL": A.GREEN, "MONITOR": A.GREEN, "WARNING": A.ORANGE, "URGENT": A.ORANGE, "CRITICAL": A.RED, "EMERGENCY": A.RED}


def mb(n: int) -> str:
    return f"{n / S.MB:,.1f} MB"


def ago(iso: str | None) -> str:
    if not iso:
        return "never"
    from .util import parse_iso, utcnow
    d = utcnow() - parse_iso(iso)
    return f"{d.days}d ago" if d.days else f"{d.seconds // 3600}h ago" if d.seconds >= 3600 else f"{max(d.seconds // 60, 1)}m ago"


def register(storage: app_commands.Group, svc: Services):
    def ctx():
        return svc.storage                      # the bot's monitor and off-site service (shared by every alliance)

    async def gather(interaction) -> dict:
        st = ctx()
        snap = st.monitor.last if st.monitor and st.monitor.last else None
        if snap is None and st.monitor is not None:
            snap = await st.monitor.run_once()

        def read():
            with svc.db.read() as c:
                summary = O.status_summary(c)
                gate, reason = S.gate_on(c), c.execute("SELECT value FROM system_state WHERE key='storage_gate_reason'").fetchone()
                pending = st.offsite.months_to_archive(svc.db) if st.offsite else []
                events = [dict(r) for r in c.execute("SELECT ts,kind,level,detail FROM storage_events ORDER BY id DESC LIMIT 5")]
            return summary, gate, (reason[0] if reason else ""), pending, events
        summary, gate, reason, pending, events = await asyncio.to_thread(read)
        quota = None
        if st.offsite and st.offsite.drive is not None:
            try:
                quota = await st.offsite.drive.quota()
            except Exception:  # noqa: BLE001
                quota = {"error": True}
        return {"snap": snap, "summary": summary, "gate": gate, "reason": reason, "pending": pending, "events": events, "quota": quota,
                "dbs": [(n, d.file_sizes()) for n, d in st.databases()]}

    def card(g: dict) -> A.Card:
        snap, sm = g["snap"], g["summary"]
        c = A.Card("💾 Storage & backups", "", COLORS.get(snap.level if snap else "NORMAL", A.BLUE), kind="STORAGE")
        if snap is None:
            c.description = "The storage monitor is off or has not run yet."
        else:
            e = snap.effective
            c.add("Storage level", f"**{S.LEVEL_TEXT[snap.level]}**\n{e.used_pct:.0f}% used · {mb(e.used_bytes)} of {mb(e.capacity_bytes)} · {mb(e.free_bytes)} free\n"
                  f"Measured by: {e.source}" + (f"\n_{snap.note}_" if snap.note else ""))
            other = snap.container
            if snap.platform is not None:
                c.add("Platform's own figure", (f"{snap.platform.used_pct:.0f}% used ({snap.platform.source})" if snap.platform.ok else f"unavailable: {snap.platform.detail}")
                      + "\nThe platform figure can lag behind the real one.", True)
            p = snap.parts
            c.add("Where the space goes", f"Databases {mb(p['database_files'])} · WAL {mb(p['wal'])} · SHM {mb(p['shm'])}\nBackup copies {mb(p['backups'])} · Logs {mb(p['logs'])}\n"
                  f"Everything else {mb(max(other.used_bytes - sum(p.values()), 0)) if other.ok else '?'}")
        c.add("Databases", "\n".join(f"{n}: {mb(s['db'])} (+WAL {mb(s['wal'])})" for n, s in g["dbs"])[:1000] or "-", True)
        c.add("Emergency gate", ("🚨 **ON** — new money movement refused. " + (g["reason"] or "")) if g["gate"] else "off", True)
        lb, lv = sm["last_backup"], sm["last_verified_backup"]
        c.add("Last backup", (f"{ago(lb['created_at'])} · {lb['status']}" if lb else "none yet") + (f"\nLast **verified**: {ago(lv['created_at'])}" if lv else "\nNo verified backup yet")
              + ("" if sm["backup_on"] else "\n⚠️ weekly backups are switched OFF"))
        va = sm["last_verified_archive"]
        c.add("Archives", f"{sm['archived_records']:,} records archived · last verified: " + (f"{va['period']} (v{va['version']})" if va else "none yet")
              + (f"\nWaiting: {', '.join(g['pending'][:4])}" if g["pending"] else "") + ("" if sm["archive_on"] else "\n⚠️ monthly archives are switched OFF"))
        rt = sm["restore_test"]
        c.add("Restore test", f"{rt['status']} · {ago(rt['finished_at'])}" if rt else "never run: restoration is untested")
        q = g["quota"]
        c.add("Google Drive", "not configured" if q is None else "unreachable" if q.get("error") else
              (f"{q['pct']:.0f}% of {q['limit'] / 1e9:.0f} GB used" if q["pct"] is not None else f"{q['used'] / 1e9:.1f} GB used (no limit reported)"), True)
        a = S.alert_settings()
        c.add("Alerts go to", f"webhook {'✅' if a['webhook'] else '❌'} · channel {'✅' if a['channel_id'] else '❌'} · roles {len(a['roles'])} · heartbeat {'✅' if a['heartbeat'] else '❌'}", True)
        if sm["failed"]:
            c.add("⚠️ Failed or pending", "\n".join(f"{f['kind']} {f['label']}: {f['detail']}" for f in sm["failed"][:5])[:1000])
        if g["events"]:
            c.add("Recent storage events", "\n".join(f"`{e['ts'][5:16]}` {e['kind']} {e['level'] or ''} {e['detail'] or ''}" for e in g["events"])[:1000])
        return c

    @storage.command(name="status", description="Owner: disk use, backups, archives, restore test and the storage gate")
    async def status(interaction: discord.Interaction):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        await reply(interaction, card=card(await gather(interaction)))

    @storage.command(name="check", description="Owner: measure storage right now")
    async def check(interaction: discord.Interaction):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        snap = await ctx().monitor.run_once()
        await reply(interaction, f"{S.LEVEL_TEXT[snap.level]}: {snap.effective.used_pct:.0f}% used, {mb(snap.effective.free_bytes)} free ({snap.effective.source}).")

    @storage.command(name="backup", description="Owner: take an encrypted off-site backup of this alliance's database now")
    async def backup(interaction: discord.Interaction):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        r = await ctx().offsite.backup(ctx().name_of(svc.db), svc.db, "manual")
        await reply(interaction, ("✅ Backup uploaded and verified." if r.ok else f"🔴 Backup failed: {r.detail}. Nothing was deleted.") + " See `/storage status`.")

    @storage.command(name="restoretest", description="Owner: download the latest backup, decrypt and verify it (restore rehearsal)")
    async def restoretest(interaction: discord.Interaction):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        r = await ctx().offsite.restore_test(ctx().name_of(svc.db), svc.db)
        await reply(interaction, ("✅ " if r.ok else "🟡 " if r.skipped else "🔴 ") + r.detail)

    @storage.command(name="archives", description="Owner: the archive index (periods, record counts, verification), never the records themselves")
    async def archives(interaction: discord.Interaction):
        if not await need_owner(svc, interaction):
            return

        def read():
            with svc.db.read() as c:
                return [dict(r) for r in c.execute("SELECT kind,period,version,record_count,status,verified_at,file_name FROM archive_index ORDER BY id DESC LIMIT 20")]
        rows = await asyncio.to_thread(read)
        c = A.Card("🗂️ Archive index", "Records are retrieved with `scripts/offsite_tool.py` on a trusted computer, never in Discord.", A.BLUE)
        c.add("Latest first", "\n".join(f"`{r['kind'][:1]}` **{r['period']}** v{r['version']} · {r['record_count']:,} records · {r['status']}" for r in rows)[:1000] or "Nothing archived yet.")
        await reply(interaction, card=c)

    @storage.command(name="cleanup", description="Owner: report or run removal of old logs only. Never ledger, audit, PnW or tax records")
    @app_commands.describe(run="Actually remove it (default: only report). Needs a verified backup and archived months")
    async def cleanup(interaction: discord.Interaction, run: bool = False):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        if not run:
            with svc.db.read() as c:
                plan = {"plan": S.cleanup_plan(c)}
            card_ = A.Card("🧹 Cleanup (dry run)", "Only these categories can ever be removed, only past their retention period, only for months with a verified "
                           "off-site archive, and only after a verified backup. Ledger, audit, PnW, tax, price and balance records are never touched.", A.BLUE)
            for cat, p in plan["plan"].items():
                card_.add(cat.replace("_", " "), f"{p['rows']:,} rows could go (older than {p['retention_days']} days, {p['archived_months']} archived month(s))\n{p['why']}")
            return await reply(interaction, card=card_)
        card_ = A.Card("🧹 Run cleanup?", "This removes non-evidentiary clutter that is already safely archived. Nothing else.", A.ORANGE)
        if not await confirm(svc, interaction, card_):
            return await reply(interaction, "Cancelled. Nothing was removed.")
        res = await asyncio.to_thread(S.run_cleanup, svc.db, str(interaction.user.id), True)
        await reply(interaction, ("Removed: " + ", ".join(f"{k} {v:,}" for k, v in res["removed"].items())) if res["executed"] else f"Nothing was removed: {res['reason']}.")

    @storage.command(name="maintenance", description="Owner: compact the database file safely (WAL checkpoint and VACUUM) when conditions allow")
    @app_commands.describe(run="Actually do it (default: only check whether it is safe)")
    async def maintenance(interaction: discord.Interaction, run: bool = False):
        if not await need_owner(svc, interaction):
            return
        await thinking(interaction)
        if run and not await confirm(svc, interaction, A.Card("🧰 Compact the database?", "Banking pauses for the few seconds this takes. It only runs if a verified "
                                                              "backup exists, free space is sufficient and nothing is in flight.", A.ORANGE)):
            return await reply(interaction, "Cancelled.")
        res = await asyncio.to_thread(S.maintenance, svc.db, svc.settings.data_dir, not run)
        b, a = res["before"], res["after"]
        await reply(interaction, (f"Compacted: {mb(res['reclaimed_bytes'])} reclaimed." if res["vacuumed"] else f"Not run: {res['reason']}.") +
                    f"\nDatabase {mb(b['db'])} → {mb(a['db'])}, WAL {mb(b['wal'])} → {mb(a['wal'])}.")
