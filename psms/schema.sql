CREATE TABLE IF NOT EXISTS psms_work (
    sequence_number BIGSERIAL PRIMARY KEY,
    order_id TEXT NOT NULL UNIQUE,
    customer_id TEXT NOT NULL,
    iccid TEXT NOT NULL,
    workflow TEXT NOT NULL DEFAULT 'SIM_ACTIVATION',
    traffic_class TEXT NOT NULL
        CHECK (traffic_class IN ('STANDARD', 'PRIORITY', 'BLOCKED')),
    priority_rank INTEGER NOT NULL,
    throttle_exempt BOOLEAN NOT NULL DEFAULT FALSE,
    status TEXT NOT NULL
        CHECK (status IN ('PENDING', 'DISPATCHING', 'DISPATCHED', 'BLOCKED', 'RETRY_WAIT')),
    attempts INTEGER NOT NULL DEFAULT 0,
    failure_reason TEXT,
    target_response JSONB,
    lease_owner TEXT,
    lease_expires_at TIMESTAMPTZ,
    next_attempt_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    accepted_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP,
    dispatched_at TIMESTAMPTZ
);

CREATE INDEX IF NOT EXISTS psms_work_dispatch_idx
    ON psms_work (status, traffic_class, priority_rank, next_attempt_at, sequence_number);
CREATE INDEX IF NOT EXISTS psms_work_lease_idx
    ON psms_work (lease_expires_at)
    WHERE status = 'DISPATCHING';
