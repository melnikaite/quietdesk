-- Initial schema. See SPEC.md §4 for the pipeline these tables support.

CREATE TABLE sources (
    id              TEXT PRIMARY KEY,      -- e.g. "slack:enneo", "mail:gmail:eugene"
    kind            TEXT NOT NULL,         -- slack | telegram | mail_imap | mail_graph | teams
    display_name    TEXT NOT NULL,
    config_json     TEXT NOT NULL DEFAULT '{}',  -- non-secret settings; secrets live alongside, see config.py
    enabled         INTEGER NOT NULL DEFAULT 1,
    status          TEXT NOT NULL DEFAULT 'unconfigured',  -- unconfigured | ok | error
    last_error      TEXT,
    last_polled_at  TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE threads (
    id              TEXT PRIMARY KEY,
    source          TEXT NOT NULL REFERENCES sources(id),
    thread_key      TEXT NOT NULL,
    title           TEXT,
    title_source    TEXT NOT NULL DEFAULT 'auto',  -- auto | manual (sticky once manual)
    summary         TEXT,                          -- rolling summary for long threads, see SPEC.md §4.4
    last_message_at TEXT,
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (source, thread_key)
);

CREATE TABLE messages (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    source                  TEXT NOT NULL REFERENCES sources(id),
    external_id             TEXT NOT NULL,
    thread_id               TEXT NOT NULL REFERENCES threads(id),
    author                  TEXT NOT NULL,
    author_display          TEXT,
    text                    TEXT NOT NULL DEFAULT '',
    ts                      TEXT NOT NULL,
    edited_at               TEXT,
    deep_link               TEXT,
    reply_to_external_id    TEXT,
    attachments_json        TEXT NOT NULL DEFAULT '[]',
    raw_json                TEXT NOT NULL DEFAULT '{}',
    seen_in_ui              INTEGER NOT NULL DEFAULT 0,   -- local-only "opened in our UI" state
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (source, external_id)
);
CREATE INDEX idx_messages_thread ON messages(thread_id, ts);

-- Explicit, per-source read-cursor state — "read up to this message" — kept
-- separate from seen_in_ui on purpose (SPEC.md §8): the two never conflate.
CREATE TABLE read_cursors (
    source                  TEXT NOT NULL REFERENCES sources(id),
    thread_key               TEXT NOT NULL,
    up_to_external_id       TEXT NOT NULL,
    marked_at               TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    PRIMARY KEY (source, thread_key)
);

CREATE TABLE reactions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    message_id      INTEGER NOT NULL REFERENCES messages(id),
    emoji           TEXT NOT NULL,
    author          TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (message_id, emoji, author)
);

CREATE TABLE tasks (
    id                      TEXT PRIMARY KEY,
    title                   TEXT NOT NULL,
    title_source            TEXT NOT NULL DEFAULT 'auto',
    urgency                 INTEGER NOT NULL DEFAULT 2,
    importance              INTEGER NOT NULL DEFAULT 2,
    environment             TEXT NOT NULL DEFAULT 'unknown',
    category                TEXT NOT NULL DEFAULT 'fyi',
    clients_affected_json   TEXT NOT NULL DEFAULT '[]',
    priority_source         TEXT NOT NULL DEFAULT 'auto',  -- auto | manual; auto never overrides manual
    priority_score          REAL NOT NULL DEFAULT 0,
    status                  TEXT NOT NULL DEFAULT 'open',  -- open | done
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    updated_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE task_threads (
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    thread_id   TEXT NOT NULL REFERENCES threads(id),
    PRIMARY KEY (task_id, thread_id)
);

CREATE TABLE sessions (
    task_id     TEXT PRIMARY KEY REFERENCES tasks(id),
    session_id  TEXT NOT NULL UNIQUE,
    cwd         TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- Canonical chat history — NOT the claude-agent-sdk jsonl file, which is an
-- implementation detail of one AgentBridge backend (SPEC.md §7).
CREATE TABLE turns (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    role        TEXT NOT NULL,             -- user | assistant | system
    origin      TEXT NOT NULL,             -- interactive | daemon_batch
    route       TEXT,                      -- reply | local_query | agent_task | NULL for non-routed turns
    content     TEXT NOT NULL,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
CREATE INDEX idx_turns_session ON turns(session_id, created_at);

-- Persisted per-session FIFO (SPEC.md §7) — survives a daemon restart.
CREATE TABLE turn_queue (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  TEXT NOT NULL REFERENCES sessions(session_id),
    prompt      TEXT NOT NULL,
    model       TEXT NOT NULL,
    mode        TEXT NOT NULL,             -- headless | interactive
    status      TEXT NOT NULL DEFAULT 'pending',  -- pending | running | done | failed
    error       TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    started_at  TEXT,
    finished_at TEXT
);
CREATE INDEX idx_turn_queue_session_status ON turn_queue(session_id, status, created_at);

CREATE TABLE outbox (
    id                      TEXT PRIMARY KEY,
    task_id                 TEXT NOT NULL REFERENCES tasks(id),
    thread_id               TEXT NOT NULL REFERENCES threads(id),
    kind                    TEXT NOT NULL DEFAULT 'text',  -- text | voice
    text                    TEXT,
    audio_path              TEXT,
    reply_to_external_id    TEXT,
    status                  TEXT NOT NULL DEFAULT 'draft',  -- draft | sent | failed
    sent_external_id        TEXT,
    created_at              TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    sent_at                 TEXT
);

CREATE TABLE contacts (
    id                  TEXT PRIMARY KEY,
    source              TEXT NOT NULL REFERENCES sources(id),
    external_author_id  TEXT NOT NULL,
    display_name        TEXT,
    language            TEXT,
    tone                TEXT,
    timezone            TEXT,
    notes               TEXT,
    UNIQUE (source, external_author_id)
);

-- Self-learning prompt components (SPEC.md §6) — every automatic addition is
-- inspectable, toggleable, and traceable to the correction that produced it.
CREATE TABLE prompt_components (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt_name         TEXT NOT NULL,      -- classifier | router
    kind                TEXT NOT NULL,      -- base | few_shot | prior
    content             TEXT NOT NULL,
    source_correction_id INTEGER REFERENCES corrections(id),
    enabled             INTEGER NOT NULL DEFAULT 1,
    version             INTEGER NOT NULL DEFAULT 1,
    created_at          TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

CREATE TABLE corrections (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,     -- priority | category | merge | split | route
    task_id     TEXT REFERENCES tasks(id),
    thread_id   TEXT REFERENCES threads(id),
    before_json TEXT NOT NULL DEFAULT '{}',
    after_json  TEXT NOT NULL DEFAULT '{}',
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

-- `meta` itself is bootstrapped by storage.migrate() before this migration
-- runs (it has to exist to track schema_version in the first place).
