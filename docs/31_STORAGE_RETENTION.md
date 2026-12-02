# 31. What is kept, what may be cleaned, and what needs your approval

## Never deleted by anything built here
Ledger entries and the audit log (both hash chains), config audit, PnW records, tax records and tax turns, price snapshots, transactions and their
items, balances, members, integrity events, locks, loans and their events, deposits, withdrawals, adjustments, transfers, bulk batches, grants,
game plays and prizes, and the archive index. Their delete-blocking triggers and the hash-chain / reconciliation rules are untouched.

## Monthly archives (a COPY; nothing is removed)
Closed months (never the current one, and a month waits a day so late records settle) are exported as encrypted JSON lines, uploaded to Drive, re-read and
checked against a per-table checksum and row count, verified on Drive by size and MD5, then indexed. Pending, disputed or open items are included as
they were at export; the live database is untouched and remains the source of truth. If late records appear later, the next run writes version 2; both stay.

## Non-evidentiary clutter that cleanup MAY remove (proposed, OFF by default: needs your approval)
Cleanup only runs if you switch `storage_cleanup_enabled` on, a verified off-site backup newer than 10 days exists, no emergency lock or open finding exists,
and the row's month already has a verified archive that contains it. Every run is written to the audit chain.

| Category | Proposed retention | Why it is safe |
|---|---|---|
| `alert_log` (Discord delivery log) | 180 days | A copy of what was posted. The financial record of each event is in the ledger and audit log. It is also inside the archives. |
| `member_notifications` that are SENT or SKIPPED | 180 days | Delivered or skipped DM records. Pending and failed ones are never touched. Also in the archives. |
| `reconciliation_runs` with result OK | 180 days, then the last OK run of each day is kept | Every non-OK run, every run inside the period, the newest run and the newest run with a ledger head (what the next reconciliation compares with) are always kept. Also in the archives. |

Note: after a cleanup, a restore-safety comparison that counts rows in these three tables can show them as lower. That check stays strict on purpose.

## External backup retention (OFF by default: needs your approval)
Proposed: keep the newest 8 weekly backups and the first backup of each of the last 12 months, and always the newest verified one. Archives and the
archive index are never pruned. The Drive index mirror keeps its newest 12 files. Enable with `offsite_prune_external`; a dry run is the default.

## Needs a separate decision from you (not built, not enabled)
* **Option 2, checkpointed pruning** of ledger / audit / PnW / tax history after archiving. It would need a migration that replaces the blanket delete-blocking
  triggers with ones that allow deleting only archived rows, a stored chain anchor so verification starts from a verified checkpoint, and carry-forward
  balances so reconciliation still passes. It changes core safeguards, so it needs your explicit approval and its own design and tests.
* Any production migration or destructive action. Migration 021 is additive; see `docs/29_STORAGE_SETUP.md` for the safe rollout.
