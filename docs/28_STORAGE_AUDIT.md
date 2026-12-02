# 28. Storage audit (Phase 0) and capacity conclusions

**Read this first.** The audit script (`scripts/storage_audit.py`) is read-only and prints only table names, counts and sizes. I could only run it on the
database that came in the project zip, which is an old, tiny sample (schema v6, 4 members, 192 records, no tax records). **It says almost nothing about
your production growth.** To get the real numbers, run it on a backup copy of the production database and send me the output:

    python scripts/storage_audit.py data/backups/daily-YYYY-MM-DD.db --json audit.json

## What was measured here
| Item | Finding |
|---|---|
| Disk monitoring before this work | None. No free-space check, no handling of a full disk. |
| Local backups | Defaults keep up to **30 daily + 10 pre-migration full copies on the same volume** (up to 40x the database). The biggest storage risk was the backups themselves. |
| Backup method | SQLite-safe (online backup API, integrity check, atomic rename) but it held the single database lock while copying. Now a separate read connection is used. |
| WAL mode | On. `journal_size_limit` is now 16 MB so the WAL file shrinks after a checkpoint. |
| Dependencies | Chart packages (matplotlib, numpy, pillow, fonttools, kiwisolver ...) measured about **100+ MB** on this machine (a proxy; the host's image differs). Charts are the only user, are already imported lazily, and a missing package already gives a friendly message. `requirements-lite.txt` leaves them out. |
| Logging | stdout only (no log files on the volume). |
| Retention deletes | None existed. `reconciliation_runs`, `alert_log` and delivered DM records grew forever. |

## Cost per record, measured with the current schema
Measured by driving the bot's own scanner with 5,400 simulated tax records (150 nations x 36 turns) and 10 reconciliation runs:

| Record | Cost | Notes |
|---|---|---|
| Tax record (all-in) | **about 660 bytes** | 548 in `pnw_records` (raw payload) + 115 in `tax_records`. Every tax record is stored twice, and both copies are permanent evidence that cannot be deleted. |
| Reconciliation run | about 410 bytes with the simulated payload; a real run holding all resources is probably 0.7-1.5 KB | 96 runs a day at the default 15-minute interval, never pruned. |

These use a simulated PnW payload, so real tax records may be somewhat larger. Treat them as estimates until the production audit confirms them.

## Growth estimate (150 members, 12 turns a day)
* Tax: about 54,000 records a month, about **36 MB a month, about 430 MB a year**, permanent.
* Reconciliation runs: about 1-4 MB a month (about 14-50 MB a year). This is the main thing the approved cleanup can thin.
* Ledger, audit, transactions, notifications: small by comparison.
Scale linearly with membership: 50 members is about a third of this.

## Capacity conclusions
* **Railway** (volume resizable on paid plans, 5 GB on Hobby): comfortable for years. Resize before it matters; the monitor warns at 50%.
* **ConsoleX 512 MB** (assuming it counts the whole server folder, including Python packages; please confirm):
  * With `requirements-lite.txt` the packages cost roughly 40 MB, leaving about 470 MB.
  * Safe operation needs working space: a backup needs about 1.6x the database free, VACUUM about 2.2x. In practice the database must stay under about **120-130 MB**.
  * At 150 members that is reached in **roughly 3-4 months**; at 50 members roughly 10-12 months.
  * Since the permanent evidence tables may not be pruned under the current rules, the free ConsoleX plan is **not sustainable for years of records**. Options: a larger plan, Railway, or approving the checkpointed-pruning design (Option 2, see `docs/31_STORAGE_RETENTION.md`). I have not built or enabled anything for Option 2.

## What changed because of these findings
Monitoring and the emergency gate, much smaller local backup retention (only after an off-site copy is verified), no local backup that could fill the disk, off-site encrypted backups and archives, safe cleanup of non-evidentiary clutter (off by default), a safe VACUUM, and optional charts.
