-- Working-directory resolution for Claude sessions (SPEC.md §7.x
-- "Projects"): a session needs the actual repo (its CLAUDE.md, tests,
-- tooling), not a sterile sandbox. `hints_json` holds optional matching
-- signals ({"channels": [...], "repos": ["owner/repo", ...],
-- "jira_prefixes": [...], "clients": [...]}) used for deterministic
-- matching (e.g. against thread_refs' github_pr ref_values) and as context
-- for the local-model-based suggestion — the local model only ever
-- proposes, the confirmation is the user's.
CREATE TABLE projects (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    path         TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    hints_json   TEXT NOT NULL DEFAULT '{}',
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);

ALTER TABLE sources ADD COLUMN default_project_id TEXT REFERENCES projects(id);

ALTER TABLE tasks ADD COLUMN project_id TEXT REFERENCES projects(id);
ALTER TABLE tasks ADD COLUMN project_source TEXT NOT NULL DEFAULT 'auto'
    CHECK (project_source IN ('auto', 'manual'));
