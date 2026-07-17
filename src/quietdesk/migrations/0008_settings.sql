-- Small persisted key/value store for user-editable overrides that don't
-- warrant a dedicated column (SPEC.md §8 Settings > Notifications): e.g.
-- notifications.urgency_threshold, which otherwise only lives in
-- AppConfig/config.example.yaml (process-restart-only). Values are
-- JSON-encoded so a caller can store any scalar/dict under one key without
-- a schema migration per setting -- see service.get_setting/set_setting.
CREATE TABLE settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
