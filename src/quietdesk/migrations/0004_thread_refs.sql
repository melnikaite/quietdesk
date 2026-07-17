-- Cross-channel correlation (SPEC.md §4.9): the same topic often arrives
-- through more than one source (an email review request + a Slack message
-- linking the same PR; a Slack thread + a DM linking back into it). This
-- table records references extracted from message text so related tasks
-- can be *suggested* — never auto-merged, matching the MVP grouping
-- decision (1 thread = 1 task) — via the existing manual `merge_tasks`.
--
-- `ref_type = 'self_thread_link'` is the one high-confidence case: a
-- message contains a Slack/Telegram deep link that resolves to a thread
-- already ingested from the SAME workspace/account. `ref_value` there is
-- literally that other thread's id, not a shared external string, so
-- matching logic for it differs from the external-ref cases (github_pr,
-- gitlab_mr, jira_ticket, zoom_meeting, google_meet) — see
-- quietdesk.tasks.refs / quietdesk.service.list_related_tasks.
CREATE TABLE thread_refs (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id    TEXT NOT NULL REFERENCES threads(id),
    ref_type     TEXT NOT NULL,
    ref_value    TEXT NOT NULL,
    created_at   TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ', 'now')),
    UNIQUE (thread_id, ref_type, ref_value)
);
CREATE INDEX idx_thread_refs_lookup ON thread_refs(ref_type, ref_value);
