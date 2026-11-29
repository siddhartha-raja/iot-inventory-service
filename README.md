# Durable Order-Flow Resiliency Lab

This lab runs three FastAPI downstream services, a durable resiliency engine, and
the Priority Order Scheduling Processor (PSMS):

- **order-service**: reserve inventory, activate, and complete an order.
- **inventory-service**: reserve and commit SIM inventory.
- **activation-service**: activate the SIM and retain failed activations for replay.
- **resiliency-engine**: durably admits, throttles, owns, retries, and reflows orders.
- **PSMS**: durably classifies, prioritizes, schedules, and triggers eligible work.

## Reliability model

The engine does not infer health from request metrics and has no
Prometheus/OpenTelemetry dependency. It loops forever over 18 configured health
scores: 10 healthy samples, 5 degraded samples, and 3 critical samples. Each
sample lasts 20 seconds, so a complete scenario takes six minutes before looping:

| Health score | Circuit | Allowed TPS |
| --- | --- | --- |
| `>= 0.85` | `CLOSED` | 30 |
| `0.60 <= score < 0.85` | `CLOSED` degraded | 30 minus 3 TPS per consecutive sample, floored at 3 |
| `< 0.60` | `OPEN` | 0 |

The engine, order, inventory, and activation services each own an independent
score-driven circuit. The engine polls those four service snapshots and propagates
effective capacity through the dependency chain
`engine -> order -> inventory -> activation`. A local or outbound-dependency
circuit that is open stops the queue immediately; downstream cards report the
upstream service that halted them.

After `OPEN`, any score `>= 0.60` enters `HALF_OPEN`. Half-open traffic is
limited to 3 TPS and one in-flight probe. Probe leases expire if a worker
crashes, preventing a permanently wedged half-open circuit. Three successful
probes while health is at least `0.85` restore `CLOSED`, but recovery starts at
6 TPS and increases by 6 TPS (20% of the 30 TPS maximum) per healthy sample.
Full normal flow resumes only after the circuit has remained continuously
healthy and closed for 120 seconds. A failed probe or critical score reopens
the circuit and resets recovery.

## Priority traffic and PSMS

PSMS accepts work notifications at `POST /work/notify`. It classifies customers
using the configured allowlist and blocklist, durably claims pending work with
priority ordering, and sends a BPM-ready trigger to
`BPM_TRIGGER_URL` (the resiliency engine's `/submit` endpoint in this lab).

Allowlisted customers include Alarm Tech, Tektom, Nokia, Ericsson, AT&T, and
NTT. Blocked demo identities include `blocked-demo`, `fraud-hold`, and
`suspended-test`. Override the policy with `PRIORITY_CUSTOMER_ALLOWLIST` and
`PRIORITY_CUSTOMER_BLOCKLIST`.

Allowlisted work uses a separate Redis Stream and a separately rate-limited
priority lane. The lane bypasses score-driven throttling in the engine and each
downstream simulator, including OPEN states. It remains bounded by
half of `MAX_TPS` (15 TPS in the default 30 TPS configuration) and has its own
`PRIORITY_QUEUE_CAPACITY`; bypass is authenticated between services with
`PRIORITY_BYPASS_TOKEN`, which is required and has no source-code or Compose
default. Each deployment must supply a high-entropy value. Once every
service circuit has remained closed and healthy for 120 seconds, priority work
returns to the normal shared capacity gate instead of continuing to bypass it.

Standard traffic continues to follow the normal coordinated circuit. Blocklisted
traffic is rejected before it reaches the engine. The engine remains the
authoritative policy boundary, so a client cannot obtain the protected lane by
submitting an arbitrary priority flag.

## Durable queue and locking

- PostgreSQL is authoritative for order state, retries, and the transactional outbox.
- An `order_id` is a unique idempotency key. Duplicate submissions return the persisted order.
- Submission checks bounded queue capacity under a PostgreSQL advisory lock.
- Redis Streams provides FIFO work distribution through a consumer group.
- Each PostgreSQL row has an owner and expiring lease, preventing concurrent completion.
- Expired PSMS dispatch leases are reclaimable, so a worker crash cannot strand
  work permanently in `DISPATCHING`.
- Outbox ownership updates are fenced by the current lease owner; stale
  dispatchers cannot mark a reclaimed event as published.
- Consumer messages unacknowledged past the reclaim timeout are reassigned.
- A Redis message is acknowledged only after completion or retry has committed
  durably; cancellation and storage failures leave it available for reclaim.
- Queue publication and retries use an outbox. Redis or process loss can produce duplicates, not loss; duplicates are safe.
- Redis AOF acknowledges each stream write only after an `fsync`; PostgreSQL
  records the outbox as published only after that acknowledgement.
- Retrying a previously rejected `order_id` atomically re-queues it and recreates
  its outbox event when capacity becomes available.
- Execution is therefore **at-least-once delivery with idempotent completion**, not exactly once.

## Run

Create a host environment and deployment-specific credentials:

```bash
cd services/resilience-engine-lab
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
export RESILIENCE_API_TOKEN="$(openssl rand -hex 32)"
export PRIORITY_BYPASS_TOKEN="$(openssl rand -hex 32)"
docker compose up --build -d
curl -s -H "Authorization: Bearer $RESILIENCE_API_TOKEN" http://localhost:8094/status
curl -s -H "Authorization: Bearer $RESILIENCE_API_TOKEN" http://localhost:8095/operations/dashboard
```

PostgreSQL is exposed only on localhost port `5434`; Redis is exposed only on localhost port `6380`.
The engine protects status, submission, order-read, dashboard, and control
routes with `RESILIENCE_API_TOKEN`. The token is supplied as a bearer token and
must not be committed to the repository.
The PSMS submission, dashboard, and reset routes use the same bearer-token
boundary so they cannot forward unaudited priority work into the engine.

## Stress test

```bash
.venv/bin/python load_test.py
```

The default runner sends 33 requests/second for 390 seconds against a 30 TPS
engine, long enough to observe closed, open, and half-open states in the
six-minute scenario. It continuously observes the circuit and waits for every
accepted order to complete. It fails on transport/protocol errors, premature
drain, missing required circuit states, or queue reflow timeout.

To make the scenario and drain timeout explicit:

```bash
.venv/bin/python load_test.py --target-tps 33 --duration 390 --drain-timeout 180
```

The result reports:

- generated and actual request TPS;
- accepted, rejected, failed, and transport-error counts;
- `closed`, `open`, and `half-open` states observed;
- peak retained queue depth;
- final completion and queue-drain status.

The root lab Compose stack also runs `resilience-load-generator`. It sends 33
orders/second during active windows so the operations dashboard shows live queue
pressure, completions, and circuit transitions. It pauses near the queue ceiling
and resumes after reflow, avoiding permanent 100% rejection from an accumulated
run.

The operations dashboard reads `/api/engine/operations/dashboard` as one
coordinated snapshot. Order totals, attention items, inventory, simulated billing,
and service health are all projections of that durable workload rather than
unrelated data from the Java lab databases.

## Inspect and control

```bash
curl -s http://localhost:8094/status
curl -s http://localhost:8094/orders
curl -s http://localhost:8094/orders/<order-id>
curl -s -X POST http://localhost:8095/work/notify \
  -H 'Content-Type: application/json' \
  -d '{"order_id":"priority-1001","customer_id":"nokia","iccid":"89148000000000000101","workflow":"SIM_ACTIVATION"}'
curl -s -X POST http://localhost:8094/control/advance-health
curl -s http://localhost:8093/stuck
```

`POST /submit` returns:

- `202` for a durably queued/retrying order;
- `200` when the same idempotent order has already completed;
- `429` when the durable queue capacity is full.

`POST /control/reset` requires the operator bearer token. It is a destructive
lab-only reset and clears both PostgreSQL order state and Redis queue state
after all in-flight dispatcher and worker operations have drained.

## Verification

```bash
.venv/bin/python -m pytest -q tests
docker compose config --quiet
.venv/bin/python load_test.py
```
