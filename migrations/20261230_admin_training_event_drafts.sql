-- Temporary drafts for the WhatsApp admin training-event creation wizard.
CREATE TABLE IF NOT EXISTS admin_training_event_drafts (
    phone TEXT PRIMARY KEY,
    payload JSONB NOT NULL,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
