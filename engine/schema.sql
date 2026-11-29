CREATE TABLE IF NOT EXISTS resilience_orders (
    sequence_number BIGSERIAL,
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL,
    iccid TEXT NOT NULL,
    workflow TEXT NOT NULL DEFAULT 'SIM_ACTIVATION',
    traffic_class TEXT NOT NULL DEFAULT 'STANDARD'
        CHECK (traffic_class IN ('STANDARD', 'PRIORITY')),
    priority_rank INTEGER NOT NULL DEFAULT 10,
    throttle_exempt BOOLEAN NOT NULL DEFAULT FALSE,
    scheduling_source TEXT NOT NULL DEFAULT 'DIRECT',
    status TEXT NOT NULL CHECK (
        status IN ('THROTTLED', 'PROCESSING', 'COMPLETED', 'RETRY_WAIT', 'REJECTED')
    ),
    attempts INTEGER NOT NULL DEFAULT 0,
    failure_reason TEXT,
    result JSONB,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at TIMESTAMPTZ
);

ALTER TABLE resilience_orders
    ADD COLUMN IF NOT EXISTS workflow TEXT NOT NULL DEFAULT 'SIM_ACTIVATION';
ALTER TABLE resilience_orders
    ADD COLUMN IF NOT EXISTS traffic_class TEXT NOT NULL DEFAULT 'STANDARD'
        CHECK (traffic_class IN ('STANDARD', 'PRIORITY'));
ALTER TABLE resilience_orders
    ADD COLUMN IF NOT EXISTS priority_rank INTEGER NOT NULL DEFAULT 10;
ALTER TABLE resilience_orders
    ADD COLUMN IF NOT EXISTS throttle_exempt BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE resilience_orders
    ADD COLUMN IF NOT EXISTS scheduling_source TEXT NOT NULL DEFAULT 'DIRECT';

CREATE INDEX IF NOT EXISTS resilience_orders_status_sequence_idx
    ON resilience_orders (status, traffic_class, priority_rank, sequence_number);
CREATE INDEX IF NOT EXISTS resilience_orders_lease_idx
    ON resilience_orders (lease_expires_at)
    WHERE status = 'PROCESSING';

CREATE TABLE IF NOT EXISTS resilience_outbox (
    sequence_number BIGSERIAL PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE REFERENCES resilience_orders(order_id) ON DELETE CASCADE,
    published_at TIMESTAMPTZ,
    publish_attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    redis_message_id TEXT,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    created_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS resilience_outbox_publish_idx
    ON resilience_outbox (published_at, next_attempt_at, lease_expires_at);
