# 30. Recovery runbook

Keep this where you can read it when the bot is down. **Never paste a key, a token or a database into Discord.**

## What you need (kept off the server)
* `BACKUP_ENCRYPTION_KEY` (and any `BACKUP_ENCRYPTION_KEY_PREVIOUS`): in your password manager AND on paper. **Without it the backups and archives cannot be opened.**
* The dedicated Google account, or its OAuth client id / secret / refresh token.
* A trusted computer with this repository, Python 3.12 and `pip install cryptography`.
Set `GDRIVE_CLIENT_ID`, `GDRIVE_CLIENT_SECRET`, `GDRIVE_REFRESH_TOKEN`, `BACKUP_ENCRYPTION_KEY` in that computer's shell.

## A. The database is damaged but the server is fine
1. Stop the bot. Copy the damaged `data/tunbank.db*` somewhere safe (do not delete it).
2. `python scripts/offsite_tool.py list --alliance home` and pick the newest backup.
3. `python scripts/offsite_tool.py fetch-backup --alliance home --latest --out restore/`. It downloads, decrypts and **verifies** (integrity check and both hash chains) and prints the ledger and audit heads.
4. Put the verified file on the server as `data/restore_pending.db` (the volume's file manager, or Railway's shell) and start the bot. It validates the file, saves the current database as `backups/pre-restore-...db` (needs free space about the size of the database), then applies it.
5. Run `/ledger reconcile` and open `/bank review`. Anything that happened after the backup shows up as a difference: PnW remains the source of truth, and the scanner re-reads recent bank and tax records. Records older than PnW's short history window cannot be re-read, which is why backups are weekly and archives monthly.

## B. The disk is full and the bot is down
1. Do not delete anything from `data/*.db`. In the host's file manager remove the largest **local backup copies** in `data/backups/` and `data/offsite/` first (verify the off-site backup exists: `scripts/offsite_tool.py list`).
2. Restart. The storage monitor reports the level; the emergency gate lifts by itself once space is healthy and the integrity checks pass. If it reports the gate stays on because an integrity check failed, treat it as case A.
3. ConsoleX: the server stops when the limit is exceeded, but the files are still reachable through the panel, so you can do step 1 there.

## C. The host is lost (new Railway project or ConsoleX server)
Follow `docs/18_MOVE_TO_ANOTHER_RAILWAY.md` for the environment, then restore with A. Re-set `BACKUP_ENCRYPTION_KEY` first: otherwise the new bot cannot read its own history.

## D. Retrieve old records
`python scripts/offsite_tool.py fetch-archive --alliance home --period 2026-10 --out archive/` then
`python scripts/offsite_tool.py search --file archive/archive-2026-10.jsonl --table tax_records --nation 12345`.
Results appear only on your computer, never in Discord. `/storage archives` shows the index (periods, counts, verification).

## E. Google access stopped working
The bot alerts "authorise Google Drive again". Run `scripts/gdrive_authorize.py` on your computer, set the new `GDRIVE_REFRESH_TOKEN`, restart. If it keeps expiring after a week the Google consent screen is still in "Testing": publish it ("In production").

## F. The key is lost
Backups and archives made with it cannot be opened by anyone. Set a new `BACKUP_ENCRYPTION_KEY` immediately so new backups work, and take a manual backup (`/storage backup`). Old files can only be read if you find the old key.

## Drills
* Automatic: the bot downloads, decrypts and verifies the latest backup every 30 days and compares its newest ledger and audit entries with the live ones (`/storage status` shows the result). If the server lacks the space it says restoration is **untested**.
* Quarterly, by hand: do steps A.2-A.3 on your computer and `scripts/rehearse_upgrade.py` on the result. Write down the date.
