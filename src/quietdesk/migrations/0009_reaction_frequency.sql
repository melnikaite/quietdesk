-- Reaction usage frequency (SPEC.md §8: "a few personal frequent reactions"
-- in the reaction picker). Incremented by web/app.py's
-- POST /api/messages/{id}/reactions whenever the user actually adds a
-- reaction through this UI -- a separate, deliberately tiny table rather
-- than deriving frequency from `reactions` (which also holds reactions
-- ingested from a collector poll, not just ones the local user chose).
CREATE TABLE reaction_uses (
    emoji         TEXT PRIMARY KEY,
    use_count     INTEGER NOT NULL DEFAULT 0,
    last_used_at  TEXT
);
