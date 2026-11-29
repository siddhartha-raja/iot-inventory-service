from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pybreaker
import pytest

from common.resilience import ConcurrentCircuitBreaker, ScoreDrivenCircuit
from common.priority import PriorityPolicy, valid_priority_token
from engine.storage import PostgresOrderStore, RedisWorkQueue


def circuit() -> ScoreDrivenCircuit:
    return ScoreDrivenCircuit(
        max_tps=30,
        trial_tps=3,
        scores=[0.95, 0.82, 0.74, 0.59, 0.72, 0.88, 0.95],
        half_open_success_threshold=3,
        half_open_concurrency=1,
    )


def test_circuit_uses_exact_health_boundaries():
    controller = circuit()
    assert controller.snapshot()["allowed_tps"] == 30

    assert controller.observe(0.85)["allowed_tps"] == 30
    degraded = controller.observe(0.84)
    assert degraded["state"] == "closed"
    assert degraded["allowed_tps"] == 27

    assert controller.observe(0.60)["allowed_tps"] == 24
    open_state = controller.observe(0.599)
    assert open_state["state"] == "open"
    assert open_state["allowed_tps"] == 0


def test_degraded_score_reduces_by_ten_percent_of_max_per_step():
    controller = circuit()
    assert controller.observe(0.82)["allowed_tps"] == 27
    assert controller.observe(0.78)["allowed_tps"] == 24
    assert controller.observe(0.66)["allowed_tps"] == 21
    assert controller.observe(0.62)["allowed_tps"] == 18


def test_open_recovers_through_bounded_half_open_probes():
    controller = circuit()
    controller.observe(0.50)
    assert controller.try_admit() is None

    assert controller.observe(0.88)["state"] == "half-open"
    assert controller.snapshot()["allowed_tps"] == 3
    assert controller.try_admit() == "half-open"
    assert controller.try_admit() is None

    controller.record_result("half-open", True)
    assert controller.snapshot()["state"] == "half-open"
    assert controller.try_admit() == "half-open"
    controller.record_result("half-open", True)
    assert controller.snapshot()["state"] == "half-open"
    assert controller.try_admit() == "half-open"
    controller.record_result("half-open", True)
    assert controller.snapshot()["state"] == "closed"
    assert controller.snapshot()["allowed_tps"] == 6
    assert controller.snapshot()["recovering"] is True
    assert controller.priority_bypass_active() is True


def test_recovery_ramps_by_twenty_percent_and_requires_stable_closed_period():
    now = 0.0
    controller = ScoreDrivenCircuit(
        max_tps=30,
        trial_tps=3,
        scores=[0.95],
        half_open_success_threshold=3,
        closed_stability_seconds=120,
        clock=lambda: now,
    )
    controller.observe(0.50)
    controller.observe(0.95)
    for _ in range(3):
        assert controller.try_admit() == "half-open"
        controller.record_result("half-open", True)

    assert controller.snapshot()["allowed_tps"] == 6
    expected = [12, 18, 24, 24, 24]
    for allowed_tps in expected:
        now += 20
        assert controller.advance()["allowed_tps"] == allowed_tps

    assert controller.observe(0.80)["allowed_tps"] == 24
    assert controller.observe(0.95)["allowed_tps"] == 24
    now += 20
    snapshot = controller.advance()
    assert snapshot["allowed_tps"] == 24
    assert snapshot["recovering"] is True
    now += 99
    snapshot = controller.advance()
    assert snapshot["allowed_tps"] == 24
    now += 1
    snapshot = controller.advance()
    assert snapshot["allowed_tps"] == 30
    assert snapshot["recovering"] is False
    assert snapshot["priority_bypass_active"] is False


def test_half_open_admission_lease_expires_after_worker_crash():
    now = 0.0
    controller = ScoreDrivenCircuit(
        max_tps=30,
        trial_tps=3,
        scores=[0.50, 0.95],
        half_open_success_threshold=3,
        half_open_concurrency=1,
        half_open_lease_seconds=30,
        clock=lambda: now,
    )
    controller.advance()
    admission = controller.try_admit()
    assert admission == "half-open"
    assert controller.try_admit() is None

    now += 31
    replacement = controller.try_admit()
    assert replacement == "half-open"
    controller.record_result(admission, False)
    assert controller.snapshot()["state"] == "half-open"
    assert controller.snapshot()["half_open_inflight"] == 1


def test_failed_probe_reopens_without_releasing_backpressure():
    controller = circuit()
    controller.observe(0.50)
    controller.observe(0.90)
    assert controller.try_admit() == "half-open"
    controller.record_result("half-open", False)
    assert controller.snapshot()["state"] == "open"
    assert controller.snapshot()["allowed_tps"] == 0


def test_score_sequence_loops_forever_in_order():
    controller = ScoreDrivenCircuit(30, 3, [0.95, 0.50], 3)
    assert controller.advance()["state"] == "open"
    assert controller.advance()["state"] == "half-open"
    assert controller.advance()["state"] == "open"
    assert controller.advance()["state"] == "half-open"


def test_dependency_circuit_still_opens_and_recovers():
    breaker = pybreaker.CircuitBreaker(fail_max=2, reset_timeout=0.01)

    def fail():
        raise RuntimeError("bad")

    def succeed():
        return "ok"

    for _ in range(2):
        try:
            breaker.call(fail)
        except (RuntimeError, pybreaker.CircuitBreakerError):
            pass
    assert breaker.current_state == "open"

    asyncio.run(asyncio.sleep(0.02))
    assert breaker.call(succeed) == "ok"


def test_coordinated_capacity_follows_dependency_order(monkeypatch):
    import engine.app as engine

    aggregate = ScoreDrivenCircuit(30, 3, [0.95], 3)
    order = ScoreDrivenCircuit(30, 3, [0.58], 3)
    inventory = ScoreDrivenCircuit(30, 3, [0.95], 3)
    activation = ScoreDrivenCircuit(30, 3, [0.50], 3)

    def service(name, controller):
        snapshot = controller.snapshot()
        return {
            "service": name,
            "healthy": snapshot["state"] != "open",
            "health_score": snapshot["health_score"],
            "allowed_tps": snapshot["allowed_tps"],
            "circuit": snapshot,
            "metrics": {},
        }

    monkeypatch.setattr(engine, "circuit", aggregate)
    monkeypatch.setattr(
        engine,
        "service_health",
        {
            "order": service("order", order),
            "inventory": service("inventory", inventory),
            "activation": service("activation", activation),
        },
    )

    snapshot = engine.coordinated_snapshot()
    assert snapshot["allowed_tps"] == 0
    assert snapshot["service_circuits"]["order"]["halted_by"] == "order"
    assert snapshot["service_circuits"]["inventory"]["halted_by"] == "order"
    assert snapshot["service_circuits"]["activation"]["halted_by"] == "activation"


def test_default_score_scenario_has_ten_five_three_cycle(monkeypatch):
    monkeypatch.delenv("HEALTH_SCORE_SEQUENCE", raising=False)
    monkeypatch.delenv("HEALTH_SCORE_INTERVAL_SECONDS", raising=False)
    from common.resilience import ServiceHealthCircuit

    service = ServiceHealthCircuit("test")
    scores = service.circuit.scores

    assert service.interval == 20
    assert len(scores) == 18
    assert sum(score >= 0.85 for score in scores) == 10
    assert sum(0.60 <= score < 0.85 for score in scores) == 5
    assert sum(score < 0.60 for score in scores) == 3


def test_priority_lane_bypasses_open_circuit_without_extra_capacity():
    controller = ScoreDrivenCircuit(30, 3, [0.95, 0.50], 3)
    controller.advance()

    assert controller.try_admit() is None
    assert controller.try_admit(priority_lane=True) == "priority"
    assert controller.snapshot()["state"] == "open"

    controller.record_result("priority", False)
    assert controller.snapshot()["state"] == "open"


def test_priority_bypass_and_recovery_steps_track_max_tps(monkeypatch):
    monkeypatch.delenv("PRIORITY_TPS", raising=False)
    import engine.app as engine

    assert engine.MAX_TPS == 30
    assert engine.PRIORITY_TPS == 15
    assert engine.RECOVERY_STEP_TPS == 6


def test_priority_policy_classifies_allow_block_and_standard_customers():
    policy = PriorityPolicy()

    assert policy.classify("NOKIA").traffic_class == "PRIORITY"
    assert policy.classify("att").priority_rank == 0
    assert policy.classify("blocked-demo").decision == "DENY"
    assert policy.classify("C-1001").decision == "DEFAULT"


def test_worker_lane_selection_alternates_without_starvation(monkeypatch):
    import engine.app as engine

    monkeypatch.setattr(engine, "lane_selection_turn", 0)

    selected = [
        engine.select_lane(standard_available=True, priority_available=True)
        for _ in range(4)
    ]
    assert selected == ["STANDARD", "PRIORITY", "STANDARD", "PRIORITY"]
    assert engine.select_lane(False, True) == "PRIORITY"
    assert engine.select_lane(True, False) == "STANDARD"
    assert engine.select_lane(False, False) is None


class SubmitCursor:
    def __init__(self, state):
        self.state = state
        self.result = []

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, query, params=()):
        statement = " ".join(query.split())
        self.state["queries"].append(statement)
        if statement.startswith("SELECT pg_advisory_xact_lock"):
            self.result = [{"locked": 1}]
        elif statement.startswith("SELECT * FROM resilience_orders"):
            self.result = [dict(self.state["order"])]
        elif statement.startswith("SELECT count(*) AS queued"):
            self.result = [{"queued": self.state["queued"]}]
        elif statement.startswith("UPDATE resilience_orders"):
            self.state["order"]["status"] = "THROTTLED"
            self.state["order"]["failure_reason"] = None
            self.result = [dict(self.state["order"])]
        elif statement.startswith("INSERT INTO resilience_outbox"):
            self.state["outbox"].append(params[0])
            self.result = []
        else:
            raise AssertionError(f"Unexpected query: {statement}")
        return self

    def fetchone(self):
        return self.result[0] if self.result else None


class SubmitConnection:
    def __init__(self, state):
        self.state = state

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def transaction(self):
        return self

    def cursor(self, **_kwargs):
        return SubmitCursor(self.state)


class SubmitPool:
    def __init__(self, state):
        self.state = state

    def connection(self):
        return SubmitConnection(self.state)


def test_rejected_duplicate_is_requeued_with_an_outbox_event():
    rejected = {
        "sequence_number": 1,
        "order_id": "retry-1",
        "customer_id": "C-1001",
        "iccid": "89148000000000000101",
        "workflow": "SIM_ACTIVATION",
        "traffic_class": "STANDARD",
        "priority_rank": 10,
        "throttle_exempt": False,
        "scheduling_source": "DIRECT",
        "status": "REJECTED",
        "failure_reason": "full",
    }
    state = {"order": rejected, "queued": 0, "outbox": [], "queries": []}
    store = PostgresOrderStore(
        "postgresql://unused",
        queue_capacity=10,
        lease_seconds=30,
        priority_queue_capacity=2,
    )
    store.pool = SubmitPool(state)

    record, duplicate = store.submit(
        rejected["order_id"],
        rejected["customer_id"],
        rejected["iccid"],
    )

    assert duplicate is True
    assert record["status"] == "THROTTLED"
    assert record["failure_reason"] is None
    assert state["outbox"] == ["retry-1"]
    assert any(
        "FOR UPDATE" in query and "resilience_orders" in query
        for query in state["queries"]
    )
def test_priority_token_requires_configured_secret(monkeypatch):
    monkeypatch.delenv("PRIORITY_BYPASS_TOKEN", raising=False)

    assert not valid_priority_token("resilience-lab-internal")


def test_queue_capacity_requires_reserved_standard_lane():
    with pytest.raises(ValueError, match="smaller than QUEUE_CAPACITY"):
        PostgresOrderStore(
            "postgresql://unused",
            queue_capacity=10,
            lease_seconds=30,
            priority_queue_capacity=10,
        )


def test_retry_delay_saturates_without_large_exponentiation(monkeypatch):
    import engine.app as engine
    import psms.app as psms

    monkeypatch.setattr(engine, "RETRY_MAX_SECONDS", 30.0)
    monkeypatch.setattr(engine, "RETRY_BASE_SECONDS", 1.0)
    monkeypatch.setattr(psms, "RETRY_MAX_SECONDS", 30.0)
    monkeypatch.setattr(psms, "RETRY_BASE_SECONDS", 1.0)

    assert engine.retry_delay(1) == 1.0
    assert engine.retry_delay(100000) == 30.0
    assert psms.retry_delay(1) == 1.0
    assert psms.retry_delay(100000) == 30.0


def test_concurrent_breaker_does_not_serialize_closed_calls():
    breaker = ConcurrentCircuitBreaker(
        name="parallel",
        fail_max=3,
        reset_timeout=1.0,
    )
    active = 0
    peak = 0
    lock = threading.Lock()

    def downstream():
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1
        return "ok"

    async def invoke():
        return await asyncio.gather(
            breaker.call(downstream),
            breaker.call(downstream),
            breaker.call(downstream),
        )

    assert asyncio.run(invoke()) == ["ok", "ok", "ok"]
    assert peak > 1


def test_redis_reclaim_scan_retains_cursor_per_reader_and_lane():
    queue = RedisWorkQueue("redis://unused", "orders", "workers", 1000)

    class FakeRedis:
        def __init__(self):
            self.starts = []

        def xautoclaim(self, _stream, _group, _owner, **kwargs):
            self.starts.append(kwargs["start_id"])
            return ("12-0", [], [])

        def xreadgroup(self, *_args, **_kwargs):
            return []

    fake = FakeRedis()
    queue.client = fake

    assert queue.read("worker-a", "STANDARD") is None
    assert queue.read("worker-a", "STANDARD") is None
    assert queue.read("worker-b", "PRIORITY") is None
    assert fake.starts == ["0-0", "12-0", "0-0"]


def test_redis_acknowledgement_and_deletion_are_atomic():
    queue = RedisWorkQueue("redis://unused", "orders", "workers", 1000)

    class FakePipeline:
        def __init__(self):
            self.calls = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def xack(self, stream, group, message_id):
            self.calls.append(("xack", stream, group, message_id))
            return self

        def xdel(self, stream, message_id):
            self.calls.append(("xdel", stream, message_id))
            return self

        def execute(self):
            self.calls.append(("execute",))
            return [1, 1]

    class FakeRedis:
        def __init__(self):
            self.transaction = None

        def pipeline(self, transaction):
            self.transaction = transaction
            self.pipe = FakePipeline()
            return self.pipe

    fake = FakeRedis()
    queue.client = fake

    queue.acknowledge("5-0", "PRIORITY")

    assert fake.transaction is True
    assert fake.pipe.calls == [
        ("xack", "orders:priority", "workers", "5-0"),
        ("xdel", "orders:priority", "5-0"),
        ("execute",),
    ]


@pytest.mark.parametrize("seconds_until_due, expected_claim", [(30, "deferred"), (-1, "claimed")])
def test_claim_order_enforces_durable_retry_due_time(seconds_until_due, expected_claim):
    now = datetime.now(timezone.utc)
    row = {
        "sequence_number": 1,
        "order_id": "retry-due-1",
        "status": "RETRY_WAIT",
        "lease_expires_at": None,
        "accepted_at": now,
        "updated_at": now,
        "completed_at": None,
    }

    class ClaimCursor:
        def __init__(self):
            self.result = []

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, query, _params=()):
            statement = " ".join(query.split())
            if statement.startswith("SELECT * FROM resilience_orders"):
                self.result = [dict(row)]
            elif statement.startswith("SELECT clock_timestamp()"):
                self.result = [{"now": now}]
            elif statement.startswith("SELECT next_attempt_at"):
                self.result = [
                    {"next_attempt_at": now + timedelta(seconds=seconds_until_due)}
                ]
            elif statement.startswith("UPDATE resilience_orders"):
                claimed = dict(row)
                claimed["status"] = "PROCESSING"
                claimed["attempts"] = 1
                self.result = [claimed]
            else:
                raise AssertionError(f"Unexpected query: {statement}")
            return self

        def fetchone(self):
            return self.result[0] if self.result else None

    class ClaimConnection:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def transaction(self):
            return self

        def cursor(self, **_kwargs):
            return ClaimCursor()

    class ClaimPool:
        def connection(self):
            return ClaimConnection()

    store = PostgresOrderStore(
        "postgresql://unused",
        queue_capacity=10,
        lease_seconds=30,
        priority_queue_capacity=2,
    )
    store.pool = ClaimPool()

    claim, _record = store.claim_order("retry-due-1", "worker-1")

    assert claim == expected_claim


def test_dashboard_sim_uses_stored_iccid(monkeypatch):
    import engine.app as engine

    monkeypatch.setattr(
        engine.store,
        "operations_snapshot",
        lambda _limit: {
            "counts": {"COMPLETED": 1},
            "recent": [
                {
                    "order_id": "sim-1",
                    "customer_id": "C-1001",
                    "iccid": "stored-iccid-1",
                    "status": "COMPLETED",
                    "traffic_class": "STANDARD",
                    "attempts": 0,
                }
            ],
        },
    )

    async def queue_snapshot():
        return {"pending": 0, "processing": 0, "completed": 1}

    monkeypatch.setattr(engine, "queue_snapshot", queue_snapshot)
    monkeypatch.setattr(engine, "http_client", None)

    dashboard = asyncio.run(engine.operations_dashboard())

    assert dashboard["sims"][0]["iccid"] == "stored-iccid-1"
    assert dashboard["sims"][0]["imsi"] == "SIMULATED"
