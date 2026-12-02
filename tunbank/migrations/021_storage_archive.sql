-- 021: storage monitoring, off-site backups and monthly archives. Purely additive: no existing table is touched.
-- (Nothing here is ledger evidence. The archive index is never deleted, so the record of what was archived and verified is permanent.)

CREATE TABLE storage_events (                -- the history of storage levels, alerts and gate changes
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        TEXT NOT NULL,
    kind      TEXT NOT NULL,                 -- LEVEL / ALERT / GATE_ON / GATE_OFF / RESUME_BLOCKED / FAULT / CLEANUP / MAINTENANCE
    level     TEXT,
    used_pct  REAL,
    free_bytes INTEGER,
    source    TEXT,                          -- which measurement the figures come from
    detail    TEXT,
    notified  INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX idx_storage_events_ts ON storage_events(ts);

CREATE TABLE offsite_runs (                  -- every backup / archive / restore-test / maintenance attempt, with its outcome
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL CHECK (kind IN ('BACKUP','ARCHIVE','RESTORE_TEST','CLEANUP','MAINTENANCE')),
    label       TEXT NOT NULL,               -- weekly / manual / pre-migration / 2026-10 ...
    started_at  TEXT NOT NULL,
    finished_at TEXT,
    status      TEXT NOT NULL DEFAULT 'RUNNING' CHECK (status IN ('RUNNING','OK','FAILED','SKIPPED')),
    attempts    INTEGER NOT NULL DEFAULT 1,
    bytes       INTEGER,
    sha256      TEXT,
    remote_id   TEXT,
    detail      TEXT                         -- a safe sentence: never a secret, never a record
);
CREATE INDEX idx_offsite_runs_kind ON offsite_runs(kind, started_at);

CREATE TABLE archive_index (                 -- what was archived or backed up, where it is, and whether it was verified
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    kind            TEXT NOT NULL CHECK (kind IN ('ARCHIVE','BACKUP')),
    period          TEXT NOT NULL,           -- 2026-10 for a monthly archive; 2026-W48 for a weekly backup
    version         INTEGER NOT NULL DEFAULT 1,
    record_count    INTEGER NOT NULL DEFAULT 0,
    counts_json     TEXT NOT NULL DEFAULT '{}',
    file_name       TEXT NOT NULL,
    remote_id       TEXT,
    remote_path     TEXT,
    bytes           INTEGER,
    sha256          TEXT,                    -- of the encrypted file as uploaded
    plain_sha256    TEXT,                    -- of the content before compression and encryption
    key_id          TEXT,                    -- which encryption key (an id, never the key)
    schema_version  INTEGER,
    created_at      TEXT NOT NULL,
    verified_at     TEXT,
    status          TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','UPLOADED','VERIFIED','FAILED')),
    UNIQUE (kind, period, version)
);
CREATE TRIGGER trg_archive_index_nodelete BEFORE DELETE ON archive_index
BEGIN SELECT RAISE(ABORT, 'archive index rows can never be deleted'); END;
