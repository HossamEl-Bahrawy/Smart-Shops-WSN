-- control_commands_migration.sql
-- SQLite migration for the Smart Shops WSN control-plane feature.
-- ADDITIVE: creates new tables only; does NOT touch existing readings /
-- node_status tables.
--
-- Apply with:
--   sqlite3 wsn.db < control_commands_migration.sql
--
-- Or, if using a migration framework, adapt the statements below.

CREATE TABLE IF NOT EXISTS control_commands (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT NOT NULL UNIQUE,
    shop_id INTEGER NOT NULL,
    command_type TEXT NOT NULL,                       -- currently always 'SET_FAN_LEVEL'
    fan_level INTEGER NOT NULL,                       -- 0..2
    protocol_version INTEGER NOT NULL DEFAULT 1,
    issued_at INTEGER NOT NULL,                       -- Unix seconds when Dashboard created the command
    status TEXT NOT NULL DEFAULT 'PENDING',           -- PENDING/DISPATCHED/ACCEPTED/EXECUTED/FAILED/TIMEOUT
    created_at INTEGER NOT NULL,                      -- Unix seconds at Flask side when row was inserted
    gateway_id TEXT,                                  -- which gateway is assigned this command (NULL until DISPATCHED)
    dispatched_at INTEGER,                            -- Unix seconds when gateway marked DISPATCHED
    completed_at INTEGER,                             -- Unix seconds when result arrived (EXECUTED/FAILED/TIMEOUT)
    applied_fan_level INTEGER,                        -- nullable; populated from CMD_RESULT
    error TEXT                                        -- nullable; populated from CMD_RESULT
);

CREATE INDEX IF NOT EXISTS idx_cc_status ON control_commands(status);
CREATE INDEX IF NOT EXISTS idx_cc_gateway ON control_commands(gateway_id, status);

CREATE TABLE IF NOT EXISTS control_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    command_id TEXT NOT NULL,
    shop_id INTEGER NOT NULL,
    status TEXT NOT NULL,                              -- 'EXECUTED', 'FAILED', 'TIMEOUT'
    applied_fan_level INTEGER,                         -- nullable
    error TEXT NOT NULL DEFAULT '',
    executed_at INTEGER NOT NULL,
    received_at INTEGER NOT NULL,
    UNIQUE(command_id)                                  -- one result per command (idempotency)
);

CREATE TABLE IF NOT EXISTS shop_fan_state (
    shop_id INTEGER PRIMARY KEY,
    last_confirmed_fan_level INTEGER,                 -- nullable if never confirmed
    last_confirmed_at INTEGER,
    last_requested_fan_level INTEGER,
    last_requested_at INTEGER,
    last_command_id TEXT
);

-- Seed placeholder rows for the three shops
INSERT OR IGNORE INTO shop_fan_state(shop_id) VALUES (1);
INSERT OR IGNORE INTO shop_fan_state(shop_id) VALUES (2);
INSERT OR IGNORE INTO shop_fan_state(shop_id) VALUES (3);
