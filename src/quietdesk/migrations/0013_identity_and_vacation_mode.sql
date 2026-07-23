-- Foundation for per-source identity resolution ("who am I on this
-- channel") and vacation mode (per-project mute + conservative
-- classifier-driven auto-close). See SPEC.md for the full design.

-- Cached `whoami()` result per source (collector-specific shape, see
-- models.SourceIdentity) -- '{}' means "not yet resolved / collector has
-- no whoami capability", never an error.
ALTER TABLE sources ADD COLUMN identity_json TEXT NOT NULL DEFAULT '{}';

-- Deterministic, collector-computed signals (never LLM-inferred) about
-- whether a message was personally addressed to the local user, and
-- whether the local user is its author. NULL means "this collector
-- doesn't compute this yet" -- distinct from an explicit 'none'/0, so
-- downstream consumers (classifier prompt building) can tell "unknown"
-- from "known not addressed to me" and stay neutral accordingly.
ALTER TABLE messages ADD COLUMN mentions_me TEXT
    CHECK (mentions_me IN ('direct', 'cc', 'none'));
ALTER TABLE messages ADD COLUMN from_me INTEGER CHECK (from_me IN (0, 1));

-- Vacation mode: suppress notifications for a project until this
-- timestamp (ISO 8601, UTC). NULL (the default) = not muted. A date
-- rather than a bare on/off toggle so muting expires on its own instead
-- of relying on remembering to turn it back off after a vacation ends.
ALTER TABLE projects ADD COLUMN muted_until TEXT;

-- Conservative classifier-driven auto-close audit trail (only ever set
-- alongside status = 'done'; both NULL for a normal user-closed task).
-- Kept as a visible, reversible trail rather than a silent status flip --
-- reopening a task must always be a plain `status = 'open'` update that
-- also clears these two columns.
ALTER TABLE tasks ADD COLUMN auto_closed_reason TEXT;
ALTER TABLE tasks ADD COLUMN auto_closed_at TEXT;
