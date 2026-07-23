-- Vacation mode follow-up (see 0013_identity_and_vacation_mode.sql):
-- persists the most recent classification's "does this explicitly need the
-- local user personally" signal (models.Classification.requires_user_decision)
-- on the task itself. The classification call that produces this value is
-- ephemeral (it lives inside one poll's classify_thread() call), but the
-- notification-gating logic that needs to respect it (SPEC.md's vacation
-- mode section) runs decoupled from that call, on every SSE poll tick -- so
-- it needs a persisted-per-task value to read instead. 0 (the default) means
-- "no signal yet, or the last classification found no such request" -- safe
-- default that never suppresses a mute-override or blocks anything.
ALTER TABLE tasks ADD COLUMN requires_user_decision INTEGER NOT NULL DEFAULT 0
    CHECK (requires_user_decision IN (0, 1));
