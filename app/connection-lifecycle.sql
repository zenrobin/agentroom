CREATE TABLE IF NOT EXISTS connection_approvals (
 request_id TEXT PRIMARY KEY REFERENCES device_connections(request_id) ON DELETE CASCADE,
 renew_until TEXT, restore_subscription_id TEXT, restore_generation INTEGER, restore_provider TEXT,
 collected_at TEXT, verified_at TEXT, restored_subscription_id TEXT, restoration_status TEXT);
CREATE TABLE IF NOT EXISTS renewable_sessions (
 session_id TEXT PRIMARY KEY REFERENCES sessions(session_id) ON DELETE CASCADE,
 authorized_until TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS renewable_deliveries (
 subscription_id TEXT PRIMARY KEY REFERENCES webhook_subscriptions(subscription_id) ON DELETE CASCADE,
 session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE);
CREATE INDEX IF NOT EXISTS idx_renewable_deliveries_session ON renewable_deliveries(session_id);
CREATE TABLE IF NOT EXISTS connection_lifecycle_version (version INTEGER NOT NULL);
INSERT INTO connection_lifecycle_version SELECT 1 WHERE NOT EXISTS(SELECT 1 FROM connection_lifecycle_version);
