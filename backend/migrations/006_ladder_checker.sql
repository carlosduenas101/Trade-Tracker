-- 006 — PRIME-5 ladder checker (backend/ladder_history.py)
--
-- The backend creates these tables automatically on startup (init_db →
-- Base.metadata.create_all), so running this file by hand is optional.
-- It documents the schema and can be applied to Neon before deploying.

CREATE TABLE IF NOT EXISTS ladder_plans (
    id          SERIAL PRIMARY KEY,
    user_id     INTEGER NOT NULL UNIQUE REFERENCES users(id),
    plan_json   TEXT NOT NULL DEFAULT '{}',
    updated_at  TIMESTAMP NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS ix_ladder_plans_user_id ON ladder_plans (user_id);

CREATE TABLE IF NOT EXISTS ladder_events (
    id            SERIAL PRIMARY KEY,
    user_id       INTEGER NOT NULL REFERENCES users(id),
    account       VARCHAR(40) NOT NULL,
    symbol        VARCHAR(30) NOT NULL,
    side          VARCHAR(5)  NOT NULL,             -- long | short
    entry_no      INTEGER NOT NULL,                 -- 1..5 (the stage, on a seed row)
    margin_added  DOUBLE PRECISION NOT NULL,
    fill_price    DOUBLE PRECISION,
    avg_after     DOUBLE PRECISION NOT NULL,
    liq_after     DOUBLE PRECISION,
    margin_total  DOUBLE PRECISION NOT NULL,
    created_at    TIMESTAMP NOT NULL DEFAULT NOW(),
    kind          VARCHAR(12) NOT NULL DEFAULT 'entry',  -- seed|legacy|entry|partial|margin_added
    e1_margin     DOUBLE PRECISION,                      -- on the start row only
    blended       BOOLEAN NOT NULL DEFAULT FALSE         -- fill_price covers 2+ entries
);
CREATE INDEX IF NOT EXISTS ix_ladder_events_user_id ON ladder_events (user_id);
ALTER TABLE ladder_events ADD COLUMN IF NOT EXISTS kind VARCHAR(12) NOT NULL DEFAULT 'entry';
ALTER TABLE ladder_events ADD COLUMN IF NOT EXISTS e1_margin DOUBLE PRECISION;
ALTER TABLE ladder_events ADD COLUMN IF NOT EXISTS blended BOOLEAN NOT NULL DEFAULT FALSE;

-- Which orders a feed can see (hub_feeds already exists)
ALTER TABLE hub_feeds ADD COLUMN IF NOT EXISTS entries_readable BOOLEAN;
ALTER TABLE hub_feeds ADD COLUMN IF NOT EXISTS tpsl_readable BOOLEAN;
