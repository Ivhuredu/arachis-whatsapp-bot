-- ProSkill Facebook workshop lead capture
-- Apply manually after reviewing the feature branch. Does not alter existing registration tables.
CREATE TABLE IF NOT EXISTS facebook_workshop_ad_campaigns (
    id SERIAL PRIMARY KEY,
    facebook_ad_id TEXT NOT NULL UNIQUE,
    event_id INTEGER NOT NULL REFERENCES training_events(id) ON DELETE CASCADE,
    campaign_name TEXT,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS facebook_workshop_leads (
    id BIGSERIAL PRIMARY KEY,
    phone TEXT NOT NULL,
    event_id INTEGER NOT NULL REFERENCES training_events(id) ON DELETE RESTRICT,
    facebook_ad_id TEXT,
    full_name TEXT,
    location TEXT,
    status TEXT NOT NULL DEFAULT 'awaiting_name',
    booking_number TEXT UNIQUE,
    payment_proof TEXT,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_facebook_workshop_leads_phone_status
    ON facebook_workshop_leads(phone, status, updated_at DESC);
CREATE INDEX IF NOT EXISTS idx_facebook_workshop_leads_event
    ON facebook_workshop_leads(event_id, created_at DESC);

ALTER TABLE facebook_workshop_leads
    ADD COLUMN IF NOT EXISTS reminder_stage INTEGER NOT NULL DEFAULT 0;
ALTER TABLE facebook_workshop_leads
    ADD COLUMN IF NOT EXISTS last_reminder_at TIMESTAMP;
