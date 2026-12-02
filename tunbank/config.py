"""Configuration.

Two kinds of settings:
  1. SECRETS / deployment settings come from the .env file (locally) or from
     Railway's "Variables" tab (in production). They never go in the code.
  2. BANK settings (log channel, limits, thresholds...) live inside the
     database and are changed with the /bankset commands, so upgrades never
     touch them.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .util import now_iso


class ConfigError(Exception):
    """Problem with the setup, with a message a beginner can act on."""


@dataclass(frozen=True)
class BankAccess:
    """One alliance bank the bot can read from and (maybe) send from.

    PnW rule (from the API documentation): the nation that performs a withdrawal is the nation that owns
    the API key used, and a verified bot key is linked to ONE account. So sending money OUT of a bank needs
    the credentials of a nation that belongs to that bank's alliance and may withdraw from it."""
    name: str                   # "main" or "offshore"
    alliance_id: int
    read_key: str = field(repr=False)               # API key that can view this alliance's bank   (repr=False: never printed)
    api_key: str | None = field(repr=False)         # API key of the nation that owns bot_key (None = cannot send from this bank)
    bot_key: str | None = field(repr=False)


@dataclass
class Settings:
    discord_token: str = field(repr=False)          # every secret below has repr=False so it can never appear in a log or error
    pnw_api_key: str = field(repr=False)
    pnw_bot_key: str = field(repr=False)
    pnw_bot_key_api_key: str = field(repr=False)
    alliance_id: int
    data_dir: Path
    owner_ids: set = field(default_factory=set)
    guild_id: int | None = None
    pnw_url: str = "https://api.politicsandwar.com/graphql"
    pnw_auth_mode: str = "query"
    offshore: BankAccess | None = None          # set when OFFSHORE_ALLIANCE_ID is configured
    main_bot_key: str = field(default="", repr=False)       # optional: credentials of a MAIN-alliance nation (for main -> offshore)
    main_bot_api_key: str = field(default="", repr=False)
    offshore_nation_id: int | None = None
    alliance_receiver_type: int = 2             # PnW receiver_type for "an alliance" (1 = nation)
    members_intent: bool = False                 # ENABLE_MEMBERS_INTENT=1 (also switch it on in the Discord developer portal)
    credential_key: str = field(default="", repr=False)     # Fernet key that encrypts members' API keys (CREDENTIAL_ENCRYPTION_KEY)

    @property
    def main(self) -> BankAccess:
        if self.offshore is not None:           # offshore mode: PNW_BOT_KEY is not assumed to belong to the main alliance
            return BankAccess("main", self.alliance_id, self.pnw_api_key,
                              self.main_bot_api_key or None, self.main_bot_key or None)
        return BankAccess("main", self.alliance_id, self.pnw_api_key, self.pnw_bot_key_api_key, self.pnw_bot_key)

    @property
    def banks(self) -> list:
        return [self.main] + ([self.offshore] if self.offshore else [])

    @property
    def bank_ids(self) -> set:
        return {b.alliance_id for b in self.banks}

    @property
    def deposit_bot_key(self) -> str | None:
        """The verified bot key used to start a deposit on a member's behalf (with THEIR api key)."""
        return self.main.bot_key or (self.offshore.bot_key if self.offshore else None)

    @property
    def payout(self) -> BankAccess:
        """The bank that member withdrawals and payments are sent from (offshore when there is one)."""
        return self.offshore or self.main

    @property
    def db_path(self) -> Path:
        return self.data_dir / "tunbank.db"

    @property
    def backup_dir(self) -> Path:
        return self.data_dir / "backups"


def _need(name: str) -> str:
    val = os.environ.get(name, "").strip()
    if not val or val.lower().startswith("paste"):
        raise ConfigError(
            f"The setting {name} is missing. Add it to your .env file "
            "(or to the Variables tab on Railway). See docs/02_SETUP_ENV.md."
        )
    return val


def resolve_data_dir() -> Path:
    """Where the database lives. Must be a PERSISTENT place on Railway."""
    explicit = os.environ.get("DATA_DIR", "").strip()
    volume = os.environ.get("RAILWAY_VOLUME_MOUNT_PATH", "").strip()
    on_railway = bool(
        os.environ.get("RAILWAY_ENVIRONMENT")
        or os.environ.get("RAILWAY_PROJECT_ID")
        or os.environ.get("RAILWAY_SERVICE_ID")
    )
    if on_railway and os.environ.get("ALLOW_EPHEMERAL_DB") != "1":
        if not volume:
            raise ConfigError(
                "SAFETY STOP: this bot is running on Railway but no Volume is "
                "attached. Without a Volume your database would be ERASED on every "
                "deploy. Add a Volume mounted at /data (docs/04_DEPLOY_RAILWAY.md), "
                "then redeploy."
            )
        path = Path(explicit or volume).resolve()
        vol = Path(volume).resolve()
        if path != vol and vol not in path.parents:
            raise ConfigError(
                f"SAFETY STOP: DATA_DIR ({path}) is not inside your Railway Volume "
                f"({vol}). Set DATA_DIR to {vol} or remove the DATA_DIR variable."
            )
        return path
    return Path(explicit or "data").resolve()


def load_settings() -> Settings:
    try:
        from dotenv import load_dotenv

        load_dotenv(override=False)  # real environment variables (Railway) win over .env
    except ImportError:  # pragma: no cover
        pass

    api_key = _need("PNW_API_KEY")
    try:
        alliance_id = int(_need("ALLIANCE_ID"))
    except ValueError as exc:
        raise ConfigError("ALLIANCE_ID must be a number, e.g. 1234") from exc
    owners = set()
    for part in os.environ.get("OWNER_DISCORD_IDS", "").replace(";", ",").split(","):
        part = part.strip()
        if part:
            if not part.isdigit():
                raise ConfigError("OWNER_DISCORD_IDS must be numbers separated by commas")
            owners.add(int(part))
    if not owners:
        raise ConfigError(
            "OWNER_DISCORD_IDS is missing. Put your own Discord user ID there so "
            "you can configure the bot (docs/02_SETUP_ENV.md)."
        )
    guild = os.environ.get("GUILD_ID", "").strip()

    def opt(name: str) -> str:
        v = os.environ.get(name, "").strip()
        return "" if v.lower().startswith("paste") else v

    offshore = None
    off_id = opt("OFFSHORE_ALLIANCE_ID")
    if off_id:
        if not off_id.isdigit():
            raise ConfigError("OFFSHORE_ALLIANCE_ID must be a number")
        if int(off_id) == alliance_id:
            raise ConfigError("OFFSHORE_ALLIANCE_ID must be DIFFERENT from ALLIANCE_ID (main alliance and offshore are separate)")
        for needed in ("OFFSHORE_API_KEY", "OFFSHORE_BOT_KEY"):
            if not opt(needed):
                raise ConfigError(f"{needed} is missing. With an offshore, these are the credentials of the nation that "
                                  "operates the offshore (docs/10_OFFSHORE.md).")
        offshore = BankAccess("offshore", int(off_id), opt("OFFSHORE_API_KEY"), opt("OFFSHORE_API_KEY"), opt("OFFSHORE_BOT_KEY"))
        bot_key = opt("PNW_BOT_KEY")                      # optional in offshore mode
    else:
        bot_key = _need("PNW_BOT_KEY")
    nation = opt("OFFSHORE_NATION_ID")
    return Settings(
        discord_token=_need("DISCORD_TOKEN"),
        pnw_api_key=api_key,
        pnw_bot_key=bot_key,
        pnw_bot_key_api_key=os.environ.get("PNW_BOT_KEY_API_KEY", "").strip() or api_key,
        alliance_id=alliance_id,
        data_dir=resolve_data_dir(),
        owner_ids=owners,
        guild_id=int(guild) if guild.isdigit() else None,
        pnw_url=os.environ.get("PNW_API_URL", "https://api.politicsandwar.com/graphql").strip(),
        pnw_auth_mode=os.environ.get("PNW_AUTH_MODE", "query").strip().lower(),
        offshore=offshore,
        main_bot_key=opt("MAIN_BOT_KEY"),
        main_bot_api_key=opt("MAIN_BOT_API_KEY"),
        offshore_nation_id=int(nation) if nation.isdigit() else None,
        alliance_receiver_type=int(opt("ALLIANCE_RECEIVER_TYPE") or 2),
        credential_key=opt("CREDENTIAL_ENCRYPTION_KEY"),
        members_intent=opt("ENABLE_MEMBERS_INTENT").strip().lower() in ("1", "true", "yes", "on"),
    )


# ------------------------------------------------------------------ bank config
# key -> (default, description)
DEFAULTS: dict[str, tuple[str, str]] = {
    "econ_log_channel_id": ("", "Discord channel ID for the private ECON log"),
    "dm_members": ("1", "1 = DM members when their account changes (master switch for every bank DM)"),
    "dm_deposits": ("1", "1 = DM a member when a deposit of theirs is credited"),
    "dm_withdrawals": ("1", "1 = DM a member when money is withdrawn from their account (including outside TUN Bank)"),
    "dm_transfers": ("1", "1 = DM members about balance transfers between members"),
    "dm_changes": ("1", "1 = DM a member about staff changes: adjustments, reserved/released funds, loans settled from their deposit"),
    "dm_member_choice": ("0", "1 = members may switch the bank DMs above off for themselves with /nation alerts"),
    "price_ttl_seconds": ("300", "How long market prices are cached"),
    "price_stale_seconds": ("1800", "Prices older than this are flagged STALE"),
    "price_change_warn_pct": ("40", "Warn when a price moves more than this % between snapshots"),
    "scan_interval_seconds": ("120", "How often PnW bank records are scanned"),
    "reconcile_interval_seconds": ("900", "How often automatic reconciliation runs"),
    "confirm_timeout_seconds": ("90", "How long a confirmation screen stays valid"),
    "stale_sync_minutes": ("30", "Warn if no successful PnW scan for this long"),
    "large_credit_value": ("2000000000", "Deposits worth more than this ($) raise a WARNING"),
    "mass_change_nations": ("25", "Warn if this many accounts get adjustments/openings within 1 hour"),
    "stuck_tx_minutes": ("10", "In-flight transactions older than this need review"),
    "auto_emergency_lock": ("1", "1 = CRITICAL integrity findings trigger the EMERGENCY LOCK"),
    "self_withdraw_enabled": ("1", "1 = members may use /bank withdrawself"),
    "econ_locked_withdraw_enabled": ("0", "1 = staff may withdraw from a member's LOCKED funds"),
    "require_alliance_member_deposit": ("1", "1 = only credit deposits from current alliance members"),
    "approval_threshold_value": ("0", "ECON withdrawals worth more than this ($) need a 2nd approver (0 = off)"),
    "approval_expiry_minutes": ("60", "How long an approval request stays open"),
    "tag_ignore": ("#ignore", "Deposit note that marks an alliance donation"),
    "tag_loan": ("#loan", "Deposit note that marks a loan repayment"),
    "system_tags": ("", "Comma-separated notes that mark a SYSTEM transaction, not a member deposit (blank = none)"),
    "backup_keep_daily": ("30", "How many daily backups to keep"),
    "opening_import_allowed": ("1", "1 = spreadsheet opening-balance import is allowed"),
    "trade_alert_channel_id": ("", "Discord channel ID for trade alerts (blank = use the ECON log)"),
    "trade_monitor_enabled": ("1", "1 = watch members' trades and alert when a rule is broken"),
    "trade_poll_seconds": ("120", "How often to check PnW for new trades"),
    "trade_price_enabled": ("1", "1 = alert on trades far from the market price"),
    "trade_price_upper": ("10", "Alert when the price is at least this many TIMES the market price"),
    "trade_price_lower": ("10", "Alert when the price is at most 1/this of the market price"),
    "trade_price_resources": ("*", "Which resources the price rule watches: * = all, or e.g. food,steel"),
    "trade_price_min_value": ("0", "Ignore price anomalies on trades worth less than this many $ (0 = watch everything)"),
    "trade_nationalist_enabled": ("1", "1 = alert when a Nationalist sells a resource they are barred from selling"),
    "trade_nationalist_scope": ("ALL", "ALL = every sale counts, GLOBAL = only sales on the global market"),
    "trade_embargo_enabled": ("1", "1 = alert on trades with members of embargoed alliances"),
    "panel_channel_id": ("", "Discord channel where the TUN Bank panel lives"),
    "panel_message_id": ("", "The posted TUN Bank panel message (set automatically)"),
    "excess_per_city": ("", "Most a nation should keep PER CITY, e.g. money=5m food=10k steel=500. Limit = amount x the nation's current city count; anything above is 'excess'."),
    "excess_holdings": ("", "OLD fixed limits (no longer used; kept so nothing is lost). Use excess_per_city."),
    "member_send_enabled": ("1", "1 = members may send their available funds to another nation (Send Funds)"),
    "loan_auto_recovery": ("1", "1 = when a loan goes OVERDUE it is settled automatically against the member's cash deposit (cash may go negative)"),
    "conversion_enabled": ("1", "1 = members may convert resources inside their TUN Bank balance (ledger only)"),
    "conversion_max_value": ("0", "Largest single conversion, in $ of market value (0 = no cap)"),
    "warchest_per_city": ("food=1000 steel=100 aluminum=100", "Warchest per city for /grant warchest at ratio 1, e.g. food=1000 steel=100 aluminum=100 (a nation with 12 cities gets 12x this)"),
    "grant_infra_target": ("0", "Standard infrastructure level every city is raised to by /grant infrastructure (0 = not configured)"),
    "grant_land_target": ("0", "Standard land (acres) every city is raised to by /grant land (0 = not configured)"),
    "grant_infra_max_usd": ("0", "Largest infrastructure grant to one nation, in $ (0 = no cap). A bigger calculation is flagged for review, not sent"),
    "grant_land_max_usd": ("0", "Largest land grant to one nation, in $ (0 = no cap)"),
    "grant_city_max_usd": ("0", "Largest city grant to one nation, in $ (0 = no cap)"),
    "daily_cash_threshold": ("0", "Cash level in $ used by /transfer raws no_daily_cash: cash is only sent up to this level (0 = not configured)"),
    "econ_report_donations": ("0", "1 = alliance donations (#ignore) count as revenue in the economy report; 0 = tax only"),
    "econ_report_weekly": ("0", "1 = post the economy report automatically every Monday for the week that just ended"),
    "econ_report_monthly": ("0", "1 = post the economy report automatically on the 1st for the month that just ended"),
    "econ_report_channel_id": ("", "Channel for the automatic economy reports (blank = the ECON log channel)"),
    "games_enabled": ("0", "1 = the games (Spin of Fortune, ...) are open. Off until staff have checked the prize table"),
    "games_day_start_hour_utc": ("0", "Hour (UTC, 0-23) when the daily limit resets. 0 = midnight UTC, like a PnW day"),
    "games_public_results": ("all", "Who sees results in the channel: all, wins (prizes only), jackpots, none"),
    "games_announce_channel_id": ("", "Channel for public game results (blank = the channel where the player played)"),
    "games_play_role_id": ("", "Discord role that may play (blank = every member with a linked nation)"),
    "games_season_start": ("", "The last spin number before the current season began (set by /gameset newseason). Blank = all time"),
    "games_leaderboard_size": ("10", "How many players the leaderboard shows"),
    "spin_enabled": ("1", "1 = Spin of Fortune is open (also needs games_enabled)"),
    "spin_per_day": ("1", "How many spins each member gets per day"),
    "spin_animation": ("1", "1 = show a short spinning animation before the result"),
    "spin_daily_prize_cap": ("0", "Most prize value (in dollars) the spin may hand out per day. 0 = no cap. Needs live prices"),
    "spin_panel_title": ("🎰 Spin of Fortune", "Title of the spin panel"),
    "spin_panel_text": ("Press **SPIN** for your daily prize! Prizes are paid by the alliance bank after staff approve them.", "Text of the spin panel"),
    "spin_limit_reset_at": ("", "Spins made before this moment do not count toward today's limit (set by /gameset newseason let_everyone_spin_again)"),
    "spin_panel_stay_last": ("1", "1 = the panel is moved back below any new message in its channel, so it is always the last message"),
    "spin_panel_min_seconds": ("8", "Least seconds between two moves of the panel (3 or more). Protects a busy channel from constant re-posting"),
    "games_show_odds": ("0", "1 = members can see the odds (chances) of each prize. Off: members see the prizes only"),
    "spin_panel_channel_id": ("", "Where the spin panel was posted (set by /gameset panel)"),
    "spin_panel_message_id": ("", "The spin panel message (set by /gameset panel)"),
    "storage_monitor_enabled": ("1", "1 = watch disk use and alert / restrict money movement when space runs low"),
    "storage_check_seconds": ("300", "How often (seconds) the storage monitor measures disk use"),
    "storage_pct_status": ("40", "Routine storage reporting starts at this % used"),
    "storage_pct_warning": ("50", "Warning to the designated administrators at this % used"),
    "storage_pct_urgent": ("60", "Urgent alert, and safe archive / approved cleanup, at this % used"),
    "storage_pct_critical": ("70", "Critical alert at this % used: an administrator must act"),
    "storage_gate_pct": ("80", "Emergency gate (new money movement refused) at this % used ..."),
    "storage_gate_free_mb": ("100", "... or when this many MB or fewer are free, whichever happens first"),
    "storage_realert_hours": ("6", "While storage stays at warning or worse, repeat the alert every this many hours"),
    "storage_capacity_mb": ("", "Capacity (MB) when the host does not report it (for example 512 on ConsoleX). Blank = detect"),
    "offsite_backup_enabled": ("0", "1 = take weekly encrypted full backups and upload them to Google Drive"),
    "offsite_backup_weekday": ("6", "Weekly backup day (0 = Monday ... 6 = Sunday, UTC)"),
    "offsite_backup_hour_utc": ("3", "Weekly backup hour (UTC)"),
    "offsite_archive_enabled": ("0", "1 = create monthly encrypted archives of the previous month and upload them to Google Drive"),
    "offsite_local_keep": ("2", "How many verified local backup copies to keep once an off-site copy is verified (the rest are removed)"),
    "offsite_prune_external": ("0", "1 = remove external backups beyond the retention rules (weekly 8 weeks, monthly 12 months). Off by default"),
    "storage_cleanup_enabled": ("0", "1 = remove non-evidentiary clutter (old delivery logs, thinned reconciliation runs). Off: only a dry-run report"),
    "storage_keep_alert_log_days": ("180", "Cleanup: keep the alert delivery log this many days"),
    "storage_keep_notifications_days": ("180", "Cleanup: keep delivered / skipped member DM records this many days"),
    "storage_keep_recon_days": ("180", "Cleanup: keep every reconciliation run this many days, then one per day"),
    "storage_require_backup_days": ("10", "Cleanup and VACUUM only run if a verified off-site backup is at most this many days old"),
    "no_daily_cash_enabled": ("0", "1 = the no_daily_cash option of /transfer raws may be used. Off until the exact rule is confirmed by the owner (the current calculation is a placeholder)"),
    "disburse_live_kinds": ("", "Which disbursements may actually SEND, comma separated: RAWS, WARCHEST_GRANT, CITY_GRANT, INFRA_GRANT, LAND_GRANT (empty = previews only)"),
    "disburse_ignore_tag": ("1", "1 = alliance-funded transfers carry the donation note (#ignore) in PnW so they are never treated as a member's deposit or withdrawal"),
    "disburse_max_nations": ("50", "Most nations one /transfer or /grant command may include"),
    "pnw_rule_overrides": ("{}", "Corrections to the built-in game rules, as JSON. Change them with /grantset rule, not by hand"),
    "external_withdrawal_mode": ("auto", "auto = deduct a member's balance when money leaves the offshore for them outside TUN Bank (only when confident) · review = always ask ECON first · off = old behaviour (warning only)"),
    "external_withdrawal_exclude_words": ("grant,payment,payout,reimburs,refund,supplier,supply,loan,bounty,prize,reward,salary,expense,warchest,war chest,project,trade,rebuild", "Notes containing any of these words are never deducted automatically (comma separated); they go to ECON review"),
    "external_withdrawal_exempt_nations": ("", "Nation ids (comma separated) that are never charged automatically, e.g. nations that receive alliance expense payments"),
    "reconcile_gate_enabled": ("1", "1 = open reconciliation deficits/ownership shortfalls block banking; 0 = they are still detected and reported but do NOT block (every other safeguard stays on)"),
    "recon_net_tolerance": ("0", "Reconciliation: overall net shortfall (in $) tolerated before RECONCILIATION REQUIRED is raised"),
    "net_worth_withdraw_limit": ("1", "1 = a member's own withdrawal may not be worth more than their net deposit worth"),
    "net_worth_include_locked": ("1", "1 = locked balances count towards net deposit worth (0 = available funds only)"),
    "config_audit_channel_id": ("", "Discord channel ID for the private configuration/security audit log"),
    "member_deposit_enabled": ("1", "1 = members who linked their own API key may start deposits from Discord"),
    "tax_alert_channel_id": ("", "Discord channel ID for the one-per-turn tax summary (blank = use the ECON log)"),
    "tax_alert_settle_seconds": ("180", "Wait this long after the last tax record of a turn before posting its summary"),
    "offshore_access": ("STAFF", "Who may run /bank offshore: STAFF (Bankers+, default), ADMIN, or MEMBERS"),
    "offshore_keep_in_main": ("", "Amounts that must stay in the MAIN bank, e.g. money=100m (blank = none)"),
    "grant_min_level": ("MINISTER", "Lowest staff level that may give a grant: BANKER, MINISTER or ADMIN"),
    "icon_money": ("", "Icon for Cash (blank = default; use /bankset seticon)"),
    "icon_food": ("", "Icon for Food"),
    "icon_coal": ("", "Icon for Coal"),
    "icon_oil": ("", "Icon for Oil"),
    "icon_uranium": ("", "Icon for Uranium"),
    "icon_iron": ("", "Icon for Iron"),
    "icon_bauxite": ("", "Icon for Bauxite"),
    "icon_lead": ("", "Icon for Lead"),
    "icon_gasoline": ("", "Icon for Gasoline"),
    "icon_munitions": ("", "Icon for Munitions"),
    "icon_steel": ("", "Icon for Steel"),
    "icon_aluminum": ("", "Icon for Aluminum"),
}


def cfg_get(conn, key: str) -> str:
    row = conn.execute("SELECT value FROM bank_config WHERE key=?", (key,)).fetchone()
    if row is not None:
        return row["value"]
    if key not in DEFAULTS:
        raise KeyError(key)
    return DEFAULTS[key][0]


def cfg_int(conn, key: str) -> int:
    try:
        return int(float(cfg_get(conn, key) or 0))
    except ValueError:
        return int(float(DEFAULTS[key][0] or 0))


def cfg_bool(conn, key: str) -> bool:
    return cfg_get(conn, key).strip() in ("1", "true", "True", "yes")


def cfg_set(conn, key: str, value: str, actor: str):
    if key not in DEFAULTS:
        raise KeyError(key)
    from . import configaudit as CA

    previous = cfg_get(conn, key)
    CA.record(conn, actor=actor, setting=key, previous=previous, new=str(value), category=CA.category_for_setting(key))
    conn.execute(
        "INSERT INTO bank_config(key,value,updated_at,updated_by) VALUES(?,?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
        "updated_at=excluded.updated_at, updated_by=excluded.updated_by",
        (key, str(value), now_iso(), actor),
    )
