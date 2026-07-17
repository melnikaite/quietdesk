-- Persisted self-review proposals (SPEC.md §6: scheduled self-review).
-- `classify/self_review.review_corrections` itself only ever returns
-- transient proposals (it never applies anything, per SPEC.md §6) -- this
-- table is the persistence layer around it so a *scheduled* run's findings
-- ("self-review found N suggestions") survive a daemon restart instead of
-- only existing for the lifetime of one on-demand GET /api/self_review call.
-- A human still approves each one individually via the existing
-- POST /api/prompt_components path; this table is never auto-applied into
-- prompt_components.
CREATE TABLE self_review_proposals (
    id                              INTEGER PRIMARY KEY AUTOINCREMENT,
    prompt_name                     TEXT NOT NULL,
    kind                            TEXT NOT NULL,          -- few_shot | prior
    content                         TEXT NOT NULL,
    reasoning                       TEXT,
    based_on_correction_ids_json    TEXT NOT NULL DEFAULT '[]',
    status                          TEXT NOT NULL DEFAULT 'pending',  -- pending | approved | dismissed
    created_at                      TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))
);
