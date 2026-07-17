-- Restarting a session in a new project's cwd (SPEC.md §7.x "Projects")
-- needs more than one `sessions` row per task over time: the old row stays
-- for `turns` history (its session_id is an FK target, so it can't be
-- deleted or repointed while old turns reference it), and a new row takes
-- over as the active one. `task_id` can no longer be the primary key.
--
-- Gotcha (verified empirically, not just from docs): with `foreign_keys=ON`
-- (which storage.connect() sets before running migrations), `ALTER TABLE
-- ... RENAME TO` silently rewrites OTHER tables' FK clauses that point at
-- the renamed table -- `turns.session_id REFERENCES sessions(session_id)`
-- becomes `REFERENCES "sessions_old"(session_id)`, which then dangles once
-- sessions_old is dropped (later DML against turns/sessions raises "no
-- such table: sessions_old"). `legacy_alter_table=ON` only suppresses this
-- rewrite when `foreign_keys` is also OFF -- neither pragma alone is
-- enough. Both are restored to their normal values at the end.
PRAGMA foreign_keys = OFF;
PRAGMA legacy_alter_table = ON;

ALTER TABLE sessions RENAME TO sessions_old;

CREATE TABLE sessions (
    session_id  TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(id),
    cwd         TEXT NOT NULL,
    active      INTEGER NOT NULL DEFAULT 1,
    archived_at TEXT,
    created_at  TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
-- At most one active session per task; any number of archived ones.
CREATE UNIQUE INDEX idx_sessions_one_active_per_task ON sessions(task_id) WHERE active = 1;
CREATE INDEX idx_sessions_task ON sessions(task_id);

INSERT INTO sessions (session_id, task_id, cwd, active, created_at)
SELECT session_id, task_id, cwd, 1, created_at FROM sessions_old;

DROP TABLE sessions_old;

PRAGMA legacy_alter_table = OFF;
PRAGMA foreign_keys = ON;
