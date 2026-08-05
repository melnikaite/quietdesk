-- Claude participation mode per task (SPEC.md §7.x "Privacy: claude_mode"):
-- not everything should reach the cloud. auto = daemon pushes batch updates
-- and creates a session on its own; on_demand = a session is only created
-- once the user explicitly writes to the task (the global default — also
-- avoids spinning up a session per FYI thread); private = task content
-- NEVER reaches Claude — classification, the mirror, drafts, reactions all
-- still work via the local model + source APIs only.
--
-- default_claude_mode on sources and claude_mode_override on contacts feed
-- the mode a NEW task is created with (SPEC.md: the local model proposes,
-- never decides, privacy); claude_mode_source mirrors priority_source's
-- auto/manual stickiness so a manual choice is never silently overridden.

ALTER TABLE sources ADD COLUMN default_claude_mode TEXT NOT NULL DEFAULT 'on_demand'
    CHECK (default_claude_mode IN ('auto', 'on_demand', 'private'));

ALTER TABLE contacts ADD COLUMN claude_mode_override TEXT
    CHECK (claude_mode_override IS NULL OR claude_mode_override IN ('auto', 'on_demand', 'private'));

ALTER TABLE tasks ADD COLUMN claude_mode TEXT NOT NULL DEFAULT 'on_demand'
    CHECK (claude_mode IN ('auto', 'on_demand', 'private'));
ALTER TABLE tasks ADD COLUMN claude_mode_source TEXT NOT NULL DEFAULT 'auto'
    CHECK (claude_mode_source IN ('auto', 'manual'));
