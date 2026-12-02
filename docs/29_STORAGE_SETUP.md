# 29. Storage and backup: setup and safe rollout

Everything is **off or passive until you configure it**: nothing uploads without Google credentials and a key, nothing is cleaned unless you enable it,
and the monitor only alerts where you tell it to. The one active default is the **emergency gate** (new money movement refused at 80% used or 100 MB free).

## Environment variables (set on the host; never commit them)
| Variable | Purpose |
|---|---|
| `STORAGE_ALERT_WEBHOOK_URL` | A Discord webhook in a **private admin channel**. Works even when the database cannot be written. |
| `STORAGE_ALERT_ROLE_IDS`, `STORAGE_ALERT_USER_IDS` | Roles pinged, and users DMed, for critical alerts. |
| `STORAGE_ALERT_CHANNEL_ID` | Optional second route through the bot itself. |
| `STORAGE_HEARTBEAT_URL` | A healthchecks.io check URL. The bot pings it on every check; if pings stop (bot crashed or frozen) healthchecks alerts you. It pings `/fail` at critical. |
| `STORAGE_CAPACITY_MB` | **ConsoleX: `512`.** Makes the bot measure its own folder against that capacity. Not needed on Railway (the volume reports its size). |
| `STORAGE_MODE`, `STORAGE_ROOT` | Optional: `volume` or `directory`, and the folder to measure. |
| `PTERO_URL`, `PTERO_API_KEY`, `PTERO_SERVER_ID` | ConsoleX: the panel's own disk figure (a client API key). Shown beside the bot's own measurement; the higher one decides. |
| `GDRIVE_CLIENT_ID`, `GDRIVE_CLIENT_SECRET`, `GDRIVE_REFRESH_TOKEN`, `GDRIVE_ROOT_FOLDER` | Google Drive (folder default "TUN Bank Records"). |
| `BACKUP_ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY_PREVIOUS` | From `scripts/make_backup_key.py`. Keep two copies **off the server**. |

Railway vs ConsoleX: the same code and settings; only these variables differ. On Railway also use the healthchecks heartbeat as the independent detector.
On ConsoleX additionally install the external watcher (`deploy/storage-watch.github-workflow.yml`, copy it to `.github/workflows/`).

## Google Drive (dedicated account)
1. Create a Google account for TUN Banking records (15 GB free).
2. console.cloud.google.com: new project, enable the **Google Drive API**, OAuth consent screen **External**, add only that account as a test user, then **Publish app ("In production")**. Leaving it in "Testing" makes tokens expire after 7 days and backups silently stop. The `drive.file` scope needs no Google review.
3. Credentials, OAuth client ID, type **Desktop app**. Note the client id and secret.
4. On your own computer: `python scripts/gdrive_authorize.py`, sign in as the dedicated account, copy the refresh token it prints.
5. Set the three `GDRIVE_*` variables and `BACKUP_ENCRYPTION_KEY`, then **before relying on it**: `python scripts/gdrive_selftest.py` (uploads, verifies, downloads, decrypts, shows Drive free space). I could not run this against your real account; it is a required step.
Folders are created as `TUN Bank Records/<alliance>/{backups,archives,index}/<year>/<month>`. The bot only sees files it created itself.

## Settings (`/bankset config` > Storage & backups)
Thresholds 40/50/60/70 and the gate (80% / 100 MB), check interval, `offsite_backup_enabled`, weekday and hour, `offsite_archive_enabled`,
`offsite_local_keep`, and the cleanup and external-prune switches. In multi-alliance mode these switches are read from the **platform owner's** database,
and `/storage` is for the platform owner only; alliance admins cannot switch off an alliance's backups.

## Safe rollout order
1. Take a manual backup and run `scripts/rehearse_upgrade.py <that backup>`: migration **021** is additive (three new tables) but rehearse it anyway. Deploy.
2. Set the alert variables. Run `/storage check` and `/storage status`; confirm the alert reaches the private channel.
3. Set the key and Google variables; run `scripts/gdrive_selftest.py`. Then `/bankset config` turn **on** `offsite_backup_enabled`: the first backup runs at once (the missed slot is caught up) and a restore rehearsal follows. Check `/storage status`.
4. Turn on `offsite_archive_enabled`. One closed month is archived per 10-minute tick until caught up. Check `/storage archives`.
5. Only now consider `storage_cleanup_enabled` (see `docs/31_STORAGE_RETENTION.md`).
6. On ConsoleX install from `requirements-lite.txt`.

## Limits to know
* Railway's platform figure is not queried (no verified API here): the bot's own measurement of the volume is used, plus the healthchecks heartbeat.
* The Pterodactyl and Google calls are tested against local fakes over real HTTP, not your live accounts.
* A backup needs free space of about 1.6x the database and VACUUM about 2.2x; when it cannot run it says so and alerts instead of risking the disk.
