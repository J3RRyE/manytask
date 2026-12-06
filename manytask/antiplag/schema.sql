CREATE TABLE IF NOT EXISTS sources (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    automatic_day TEXT
);

CREATE TABLE IF NOT EXISTS scripts (
    name TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    code TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS templates (
    id TEXT PRIMARY KEY,
    payload TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    target TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued',
    error TEXT,
    summary TEXT,
    created TEXT NOT NULL,
    finished TEXT
);

CREATE INDEX IF NOT EXISTS jobs_source ON jobs(kind, target, created);
CREATE INDEX IF NOT EXISTS jobs_queue ON jobs(status, created);

CREATE TABLE IF NOT EXISTS moss_settings (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    accounts TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS local_sessions (id TEXT PRIMARY KEY, expires INTEGER NOT NULL);
