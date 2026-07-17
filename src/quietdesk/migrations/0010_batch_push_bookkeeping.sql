-- Batch-update debounce bookkeeping (SPEC.md §7: batch updates are
-- "Debounced (default 5 minutes), except an immediate push when
-- reclassification raises urgency to maximum"). The daemon poll loop
-- (main.py's poll_and_ingest_source) needs to know when it last pushed a
-- batch update into a task's Claude session, compared against the touched
-- thread's `last_message_at`, to decide whether there's genuinely new
-- signal AND enough time has elapsed to push again -- NULL means "never
-- pushed yet", which always pushes immediately (nothing to debounce
-- against).
ALTER TABLE tasks ADD COLUMN last_batch_pushed_at TEXT;
