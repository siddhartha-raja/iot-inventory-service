from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, Header, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError

from common.auth import (
    Principal,
    authenticate_principal,
    authorize_customer,
    require_operator,
)
from common.resilience import ScoreDrivenCircuit
from common.priority import PriorityPolicy
from engine.storage import PostgresOrderStore, RedisWorkQueue


ORDER_URL = os.getenv("ORDER_URL", "http://localhost:8091")
ACTIVATION_URL = os.getenv("ACTIVATION_URL", "http://localhost:8093")
ORDER_HEALTH_URL = os.getenv("ORDER_HEALTH_URL", ORDER_URL)
INVENTORY_HEALTH_URL = os.getenv(
    "INVENTORY_HEALTH_URL", "http://localhost:8092"
)
ACTIVATION_HEALTH_URL = os.getenv(
    "ACTIVATION_HEALTH_URL", ACTIVATION_URL
)
DATABASE_URL = os.getenv(
    "DATABASE_URL", "postgresql://resilience:resilience_pw@localhost:5434/resilience"
)
REDIS_URL = os.getenv("REDIS_URL", "redis://localhost:6380/0")
MAX_TPS = int(os.getenv("MAX_TPS", "30"))
TRIAL_TPS = int(os.getenv("TRIAL_TPS", "3"))
PRIORITY_TPS = max(1, (MAX_TPS + 1) // 2)
RECOVERY_STEP_TPS = max(1, (MAX_TPS + 4) // 5)
if "PRIORITY_TPS" in os.environ and int(os.environ["PRIORITY_TPS"]) != PRIORITY_TPS:
    raise ValueError("PRIORITY_TPS must be 50% of MAX_TPS")
CLOSED_STABILITY_SECONDS = float(
    os.getenv("CLOSED_STABILITY_SECONDS", "120")
)
QUEUE_CAPACITY = int(os.getenv("QUEUE_CAPACITY", "10000"))
PRIORITY_QUEUE_CAPACITY = int(os.getenv("PRIORITY_QUEUE_CAPACITY", "1000"))
WORKER_CONCURRENCY = int(os.getenv("WORKER_CONCURRENCY", "8"))
LEASE_SECONDS = float(os.getenv("WORKER_LEASE_SECONDS", "30"))
SCORE_INTERVAL_SECONDS = float(os.getenv("HEALTH_SCORE_INTERVAL_SECONDS", "20"))
PSMS_URL = os.getenv("PSMS_URL", "http://localhost:8095").rstrip("/")
PRIORITY_BYPASS_TOKEN = os.getenv("PRIORITY_BYPASS_TOKEN")
RETRY_BASE_SECONDS = float(os.getenv("RETRY_BASE_SECONDS", "1"))
RETRY_MAX_SECONDS = float(os.getenv("RETRY_MAX_SECONDS", "30"))
SCORE_SEQUENCE = [
    float(value.strip())
    for value in os.getenv(
        "HEALTH_SCORE_SEQUENCE",
        "0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,"
        "0.82,0.78,0.74,0.68,0.62,0.55,0.50,0.45",
    ).split(",")
    if value.strip()
]

store = PostgresOrderStore(
    DATABASE_URL, QUEUE_CAPACITY, LEASE_SECONDS, PRIORITY_QUEUE_CAPACITY
)
queue = RedisWorkQueue(
    REDIS_URL,
    os.getenv("REDIS_STREAM", "resilience:orders"),
    os.getenv("REDIS_CONSUMER_GROUP", "resilience-workers"),
    int(os.getenv("RECLAIM_IDLE_SECONDS", "45")) * 1000,
)
circuit = ScoreDrivenCircuit(
    max_tps=MAX_TPS,
    trial_tps=TRIAL_TPS,
    scores=SCORE_SEQUENCE,
    half_open_success_threshold=int(os.getenv("HALF_OPEN_SUCCESS_THRESHOLD", "3")),
    half_open_concurrency=int(os.getenv("HALF_OPEN_CONCURRENCY", "1")),
    half_open_lease_seconds=float(
        os.getenv("HALF_OPEN_LEASE_SECONDS", str(LEASE_SECONDS))
    ),
    recovery_step_tps=RECOVERY_STEP_TPS,
    closed_stability_seconds=CLOSED_STABILITY_SECONDS,
)
worker_tasks: list[asyncio.Task] = []
service_tasks: list[asyncio.Task] = []
reset_lock = asyncio.Lock()
reset_condition = asyncio.Condition()
active_operations = 0
counters: Counter[str] = Counter()
last_worker_errors: Counter[str] = Counter()
service_health: dict[str, dict[str, Any]] = {}
http_client: httpx.AsyncClient | None = None
instance_id = f"engine-{uuid.uuid4().hex[:8]}"
priority_policy = PriorityPolicy()
lane_selection_turn = 0


class SubmitRequest(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    customer_id: str = "C-1001"
    iccid: str = "89148000000000000101"
    workflow: str = Field(default="SIM_ACTIVATION", min_length=1, max_length=64)


def retry_delay(attempt: int) -> float:
    exponent = max(0, attempt - 1)
    if exponent >= 30 or RETRY_BASE_SECONDS * (2**min(exponent, 30)) >= RETRY_MAX_SECONDS:
        return RETRY_MAX_SECONDS
    return RETRY_BASE_SECONDS * (2**exponent)


def select_lane(
    standard_available: bool, priority_available: bool
) -> str | None:
    global lane_selection_turn

    if not standard_available and not priority_available:
        return None
    if not standard_available:
        return "PRIORITY"
    if not priority_available:
        return "STANDARD"

    lane = "STANDARD" if lane_selection_turn % 2 == 0 else "PRIORITY"
    lane_selection_turn += 1
    return lane


async def to_thread(function, *args):
    return await asyncio.to_thread(function, *args)


@asynccontextmanager
async def operation_window():
    global active_operations
    async with reset_condition:
        await reset_condition.wait_for(lambda: not reset_lock.locked())
        active_operations += 1
    try:
        yield
    finally:
        async with reset_condition:
            active_operations -= 1
            reset_condition.notify_all()


async def post_order(record: dict[str, Any]) -> dict[str, Any]:
    assert http_client is not None
    headers = {}
    if record.get("_priority_bypass"):
        if not PRIORITY_BYPASS_TOKEN:
            raise RuntimeError(
                "PRIORITY_BYPASS_TOKEN must be configured for priority dispatch"
            )
        headers["X-Internal-Priority-Token"] = PRIORITY_BYPASS_TOKEN
    response = await http_client.post(
        f"{ORDER_URL}/orders",
        headers=headers,
        json={
            "order_id": record["order_id"],
            "customer_id": record["customer_id"],
            "iccid": record["iccid"],
            "workflow": record.get("workflow", "SIM_ACTIVATION"),
        },
    )
    if response.status_code >= 400:
        raise RuntimeError(f"order service returned HTTP {response.status_code}: {response.text}")
    return response.json()


def unavailable_service(name: str) -> dict[str, Any]:
    return {
        "service": name,
        "healthy": False,
        "state": "OPEN",
        "health_score": 0.0,
        "allowed_tps": 0,
        "circuit": {
            "state": "open",
            "health_score": 0.0,
            "allowed_tps": 0,
            "recent_transitions": [],
        },
        "error": "No health response received",
    }


def coordinated_snapshot() -> dict[str, Any]:
    local = circuit.snapshot()
    raw = {
        "order": service_health.get("order") or unavailable_service("order"),
        "inventory": service_health.get("inventory")
        or unavailable_service("inventory"),
        "activation": service_health.get("activation")
        or unavailable_service("activation"),
    }
    effective: dict[str, dict[str, Any]] = {
        "engine": {
            "service": "engine",
            "healthy": local["state"] != "open",
            "state": local["state"].upper().replace("-", "_"),
            "health_score": local["health_score"],
            "allowed_tps": local["allowed_tps"],
            "halted_by": None,
            "circuit": local,
        }
    }

    upstream_order: tuple[int, str | None] = (
        effective["engine"]["allowed_tps"],
        "engine" if effective["engine"]["allowed_tps"] == 0 else None,
    )
    for name, upstream in (
        ("order", upstream_order),
        ("inventory", None),
        ("activation", None),
    ):
        local_service = dict(raw[name])
        local_allowed = int(local_service.get("allowed_tps", 0))
        if name == "inventory":
            order = effective["order"]
            upstream = (
                order["allowed_tps"],
                order["halted_by"] or ("order" if order["allowed_tps"] == 0 else None),
            )
        elif name == "activation":
            inventory = effective["inventory"]
            upstream = (
                inventory["allowed_tps"],
                inventory["halted_by"]
                or ("inventory" if inventory["allowed_tps"] == 0 else None),
            )
        assert upstream is not None
        upstream_allowed, halted_by = upstream
        allowed = min(local_allowed, upstream_allowed)
        local_state = str(local_service.get("circuit", {}).get("state", "open"))
        state = local_state if local_allowed <= upstream_allowed else "constrained"
        if local_allowed == 0:
            halted_by = local_service.get("halted_by") or name
        if allowed == 0:
            state = "open"
            halted_by = halted_by or name
        effective[name] = {
            **local_service,
            "state": state.upper().replace("-", "_"),
            "healthy": allowed > 0,
            "local_health_score": local_service.get("health_score", 0),
            "local_allowed_tps": local_allowed,
            "allowed_tps": allowed,
            "halted_by": halted_by,
            "upstream_allowed_tps": upstream_allowed,
            "circuit": {
                **local_service.get("circuit", {}),
                "state": state,
                "allowed_tps": allowed,
            },
        }

    states = list(effective.values())
    allowed_tps = min(int(item["allowed_tps"]) for item in states)
    health_score = min(float(item["health_score"]) for item in states)
    severity = {"closed": 0, "constrained": 1, "half-open": 2, "open": 3}
    state = max(
        (str(item["circuit"]["state"]) for item in states),
        key=lambda value: severity.get(value, 3),
    )
    aggregate = {
        **local,
        "state": state,
        "health_score": health_score,
        "allowed_tps": allowed_tps,
        "local_circuit": local,
    }
    return {
        **aggregate,
        "service_circuits": effective,
        "dependency_order": ["engine", "order", "inventory", "activation"],
    }


async def refresh_service_health() -> None:
    assert http_client is not None
    targets = {
        "order": ORDER_HEALTH_URL,
        "inventory": INVENTORY_HEALTH_URL,
        "activation": ACTIVATION_HEALTH_URL,
    }

    async def fetch(name: str, base_url: str) -> tuple[str, dict[str, Any]]:
        try:
            response = await http_client.get(f"{base_url}/health", timeout=2.0)
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("health payload must be a JSON object")
            circuit_payload = payload.get("circuit")
            if not isinstance(circuit_payload, dict):
                raise ValueError("health payload is missing circuit data")
            for field in ("healthy", "state", "health_score", "allowed_tps"):
                if field not in payload:
                    raise ValueError(f"health payload is missing {field}")
            float(payload["health_score"])
            int(payload["allowed_tps"])
            return name, payload
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            failure = unavailable_service(name)
            failure["error"] = f"{type(exc).__name__}: {exc}"
            return name, failure

    results = await asyncio.gather(
        *(fetch(name, base_url) for name, base_url in targets.items())
    )
    service_health.update(results)


async def service_health_stream() -> None:
    while True:
        await refresh_service_health()
        await asyncio.sleep(1.0)


async def dispatcher(owner: str) -> None:
    while True:
        try:
            async with operation_window():
                outbox = await to_thread(store.claim_outbox, owner, 50)
                if not outbox:
                    await asyncio.sleep(0.05)
                    continue
                for event in outbox:
                    sequence = int(event["sequence_number"])
                    try:
                        message_id = await to_thread(
                            queue.publish, event["order_id"], event["traffic_class"]
                        )
                        published = await to_thread(
                            store.mark_published, sequence, owner, message_id
                        )
                        if published:
                            counters["published"] += 1
                        else:
                            last_worker_errors["stale_outbox_owner"] += 1
                    except (RedisError, OSError):
                        last_worker_errors["outbox_publish"] += 1
                        await to_thread(
                            store.release_outbox, sequence, owner, 0.25
                        )
                    except Exception as exc:
                        last_worker_errors["outbox_publish"] += 1
                        await to_thread(
                            store.release_outbox, sequence, owner, 0.25
                        )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            last_worker_errors["dispatcher"] += 1
            last_worker_errors["last_dispatcher_error"] += 1
            await asyncio.sleep(0.25)


async def worker(worker_number: int) -> None:
    owner = f"{instance_id}-worker-{worker_number}"
    while True:
        admitted_state: str | None = None
        try:
            async with operation_window():
                marker = f"{owner}:{time.time_ns()}"
                standard_available, priority_available = await asyncio.gather(
                    to_thread(queue.has_messages, "STANDARD"),
                    to_thread(queue.has_messages, "PRIORITY"),
                )
                lane = select_lane(standard_available, priority_available)
                if lane is None:
                    await asyncio.sleep(0.05)
                    continue

                coordinated = coordinated_snapshot()
                priority_bypass_active = (
                    int(coordinated["allowed_tps"]) < MAX_TPS
                )
                if lane == "PRIORITY" and priority_bypass_active:
                    acquired = await to_thread(
                        queue.acquire_rate, PRIORITY_TPS, marker, "PRIORITY"
                    )
                    if not acquired:
                        await asyncio.sleep(0.01)
                        continue
                    admitted_state = circuit.try_admit(priority_lane=True)
                else:
                    admitted_state = circuit.try_admit()
                    allowed_tps = int(coordinated["allowed_tps"])
                    if admitted_state is None or allowed_tps <= 0:
                        if admitted_state:
                            circuit.cancel_admission(admitted_state)
                        await asyncio.sleep(0.05)
                        continue
                    acquired = await to_thread(
                        queue.acquire_rate, allowed_tps, marker, "STANDARD"
                    )
                    if not acquired:
                        circuit.cancel_admission(admitted_state)
                        await asyncio.sleep(0.01)
                        continue

                assert admitted_state is not None
                try:
                    message = await to_thread(queue.read, owner, lane)
                except asyncio.CancelledError:
                    circuit.cancel_admission(admitted_state)
                    raise
                except (RedisError, OSError):
                    circuit.cancel_admission(admitted_state)
                    last_worker_errors["queue_read"] += 1
                    await asyncio.sleep(0.1)
                    continue
                if message is None:
                    circuit.cancel_admission(admitted_state)
                    continue
                counters[f"{lane.lower()}_forwarded"] += 1

                message_id, order_id = message
                settled = False
                completed_attempt = False
                try:
                    claim, record = await to_thread(
                        store.claim_order, order_id, owner
                    )
                    if claim in {"missing", "completed", "terminal"}:
                        await to_thread(queue.acknowledge, message_id, lane)
                        settled = True
                        circuit.cancel_admission(admitted_state)
                        if claim == "completed":
                            counters["duplicate_messages"] += 1
                        continue
                    if claim in {"owned", "deferred"}:
                        circuit.cancel_admission(admitted_state)
                        continue
                    if record is None:
                        await to_thread(queue.acknowledge, message_id, lane)
                        settled = True
                        circuit.cancel_admission(admitted_state)
                        continue

                    record["_attempted_state"] = admitted_state
                    record["_priority_bypass"] = admitted_state == "priority"
                    succeeded = False
                    try:
                        result = await post_order(record)
                        completed = await to_thread(
                            store.complete, order_id, owner, result
                        )
                        if not completed:
                            raise RuntimeError(
                                "Order lease changed before durable completion"
                            )
                        settled = True
                        succeeded = True
                        counters["forwarded_successes"] += 1
                    except asyncio.CancelledError:
                        completed_attempt = True
                        raise
                    except Exception as exc:
                        counters["forwarded_failures"] += 1
                        settled = await to_thread(
                            store.retry,
                            order_id,
                            owner,
                            f"{type(exc).__name__}: {exc}",
                            retry_delay(int(record["attempts"])),
                        )
                    finally:
                        if settled:
                            await to_thread(queue.acknowledge, message_id, lane)
                        if completed_attempt:
                            circuit.cancel_admission(admitted_state)
                        else:
                            circuit.record_result(admitted_state, succeeded)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    last_worker_errors["worker"] += 1
                    circuit.cancel_admission(admitted_state)
                    await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            raise
        except (RedisError, OSError) as exc:
            if admitted_state:
                circuit.cancel_admission(admitted_state)
            last_worker_errors["queue_probe"] += 1
            await asyncio.sleep(0.1)
        except Exception as exc:
            if admitted_state:
                circuit.cancel_admission(admitted_state)
            last_worker_errors["worker"] += 1
            await asyncio.sleep(0.1)


async def health_stream() -> None:
    while True:
        await asyncio.sleep(SCORE_INTERVAL_SECONDS)
        circuit.advance()
        counters["health_samples"] += 1


async def reconcile_stuck() -> None:
    assert http_client is not None
    while True:
        await asyncio.sleep(min(5.0, max(0.5, SCORE_INTERVAL_SECONDS)))
        coordinated = coordinated_snapshot()
        activation = coordinated["service_circuits"]["activation"]
        if activation["allowed_tps"] <= 0:
            continue
        try:
            stuck = await http_client.get(f"{ACTIVATION_URL}/stuck")
            stuck.raise_for_status()
            if int(stuck.json()["count"]) > 0:
                replay = await http_client.post(f"{ACTIVATION_URL}/stuck/replay")
                replay.raise_for_status()
                counters["stuck_reconciliations"] += 1
        except httpx.HTTPError:
            last_worker_errors["stuck_reconcile"] += 1


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http_client, worker_tasks, service_tasks
    await to_thread(store.open)
    await to_thread(queue.open)
    http_client = httpx.AsyncClient(
        timeout=10.0,
        limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
    )
    await refresh_service_health()
    service_tasks = [
        asyncio.create_task(dispatcher(f"{instance_id}-dispatcher")),
        asyncio.create_task(health_stream()),
        asyncio.create_task(service_health_stream()),
        asyncio.create_task(reconcile_stuck()),
    ]
    worker_tasks = [
        asyncio.create_task(worker(number)) for number in range(WORKER_CONCURRENCY)
    ]
    try:
        yield
    finally:
        tasks = worker_tasks + service_tasks
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await http_client.aclose()
        await to_thread(queue.close)
        await to_thread(store.close)


app = FastAPI(title="IoT Durable Resiliency Engine", lifespan=lifespan)


async def queue_snapshot() -> dict[str, Any]:
    postgres = await to_thread(store.snapshot)
    redis = await to_thread(queue.snapshot)
    return {**postgres, **redis, "counters": dict(counters)}


@app.get("/health")
async def health():
    snapshot = coordinated_snapshot()
    try:
        queue_state = await queue_snapshot()
        healthy = snapshot["state"] != "open"
    except Exception as exc:
        return JSONResponse(
            status_code=503,
            content={
                "service": "resilience-engine",
                "healthy": False,
                "error": str(exc),
            },
        )
    return {
        "service": "resilience-engine",
        "healthy": healthy,
        "database": "ready",
        "redis": "ready",
        "circuit": snapshot,
        "services": snapshot["service_circuits"],
        "queue": queue_state,
    }


@app.get("/status", dependencies=[Depends(require_operator)])
async def status():
    snapshot = coordinated_snapshot()
    queue = await queue_snapshot()
    return {
        "instance_id": instance_id,
        "health_score": snapshot["health_score"],
        "allowed_tps": snapshot["allowed_tps"],
        "max_tps": MAX_TPS,
        "trial_tps": TRIAL_TPS,
        "priority_tps": PRIORITY_TPS,
        "priority_bypass_ratio": round(PRIORITY_TPS / MAX_TPS, 3),
        "recovery_step_tps": RECOVERY_STEP_TPS,
        "closed_stability_seconds": CLOSED_STABILITY_SECONDS,
        "score_interval_seconds": SCORE_INTERVAL_SECONDS,
        "circuit_state": snapshot["state"],
        "circuit": snapshot,
        "services": snapshot["service_circuits"],
        "dependency_order": snapshot["dependency_order"],
        "queue": queue,
        "worker_errors": dict(last_worker_errors),
        "priority_policy": priority_policy.snapshot(),
        "priority_lanes": {
            "enabled": True,
            "bypass_circuit": True,
            "reserved_tps": PRIORITY_TPS,
            "bypass_active": (
                int(coordinated_snapshot()["allowed_tps"]) < MAX_TPS
            ),
            "reserved_queue_capacity": PRIORITY_QUEUE_CAPACITY,
        },
    }


@app.post("/submit")
async def submit(
    request: SubmitRequest,
    x_scheduler_source: str | None = Header(default=None),
    principal: Principal = Depends(authenticate_principal),
):
    authorize_customer(principal, request.customer_id)
    classification_customer_id = principal.customer_id or request.customer_id
    policy = priority_policy.classify(classification_customer_id)
    if policy.decision == "DENY":
        counters["blocked_customers"] += 1
        raise HTTPException(
            status_code=403,
            detail={
                "code": "CUSTOMER_BLOCKED",
                "customer_id": request.customer_id,
                "reason": policy.reason,
            },
        )
    record, duplicate = await to_thread(
        store.submit,
        request.order_id,
        request.customer_id,
        request.iccid,
        request.workflow,
        policy.traffic_class,
        policy.priority_rank,
        policy.throttle_exempt,
        (x_scheduler_source or "DIRECT")[:64],
    )
    assert record is not None
    if record["status"] == "REJECTED":
        counters["rejected"] += 1
        return JSONResponse(
            status_code=429,
            content={"order": record, "duplicate": duplicate, "retryable": True},
        )
    if record["status"] == "COMPLETED":
        return JSONResponse(
            status_code=200,
            content={"order": record, "duplicate": duplicate, "retryable": False},
        )
    if not duplicate:
        counters["accepted"] += 1
        if (
            circuit.snapshot()["allowed_tps"] == 0
            and not policy.throttle_exempt
        ):
            counters["throttled"] += 1
    return JSONResponse(
        status_code=202,
        content={"order": record, "duplicate": duplicate, "retryable": True},
    )


@app.get("/orders", dependencies=[Depends(require_operator)])
async def list_orders(limit: int = 500):
    if limit < 1 or limit > 5000:
        raise HTTPException(status_code=400, detail="limit must be between 1 and 5000")
    return await to_thread(store.list_orders, limit)


@app.get("/orders/{order_id}", dependencies=[Depends(require_operator)])
async def get_order(order_id: str):
    record = await to_thread(store.get, order_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Order not found")
    return record


@app.get("/operations/dashboard", dependencies=[Depends(require_operator)])
async def operations_dashboard():
    store_snapshot = await to_thread(store.operations_snapshot, 250)
    counts = store_snapshot["counts"]
    recent = store_snapshot["recent"]
    total = sum(counts.values())
    completed = counts.get("COMPLETED", 0)
    pending = counts.get("THROTTLED", 0) + counts.get("RETRY_WAIT", 0)
    processing = counts.get("PROCESSING", 0)
    status_order = ["THROTTLED", "PROCESSING", "RETRY_WAIT", "COMPLETED", "REJECTED"]
    services = coordinated_snapshot()["service_circuits"]

    def attention_item(order: dict[str, Any]) -> dict[str, Any]:
        status = order["status"]
        risk = {
            "RETRY_WAIT": 90,
            "PROCESSING": 65,
            "THROTTLED": 45,
            "REJECTED": 100,
        }.get(status, 20)
        if order.get("attempts", 0) > 2:
            risk = min(100, risk + 10)
        return {
            "orderId": order["order_id"],
            "customerId": order["customer_id"],
            "iccid": order["iccid"],
            "status": "IN_PROGRESS" if status == "PROCESSING" else status,
            "priority": (
                "PRIORITY"
                if order.get("traffic_class") == "PRIORITY"
                else "EXPEDITED"
                if risk >= 70
                else "STANDARD"
            ),
            "trafficClass": order.get("traffic_class", "STANDARD"),
            "schedulingSource": order.get("scheduling_source", "DIRECT"),
            "riskScore": risk,
            "reason": order.get("failure_reason")
            or (
                "Held until coordinated service capacity is available"
                if status == "THROTTLED"
                else "Processing in durable workflow"
            ),
            "action": "Retry automatically" if status == "RETRY_WAIT" else "Monitor",
        }

    attention = [attention_item(order) for order in recent if order["status"] != "COMPLETED"]
    capacity = QUEUE_CAPACITY
    reserved = pending + processing
    active = completed
    available = max(0, capacity - reserved - active)
    issued_cents = completed * 2999
    paid_cents = round(issued_cents * 0.96)

    inventory = {
        "total": capacity,
        "available": available,
        "reservable": available + reserved,
        "profiles": [
            {
                "profile": "STANDARD",
                "available": available,
                "reserved": reserved,
                "active": active,
                "suspended": counts.get("RETRY_WAIT", 0),
                "band": "READY" if available > 0 else "CONSTRAINED",
            }
        ],
        "plans": [
            {
                "planId": "IOT-ESSENTIAL",
                "requiredProfile": "STANDARD",
                "compatibleAvailable": available,
                "canAcceptOrder": available > 0 and services["inventory"]["allowed_tps"] > 0,
                "explanation": (
                    "Simulation inventory and service capacity are available"
                    if available > 0 and services["inventory"]["allowed_tps"] > 0
                    else "Capacity is retained while the coordinated circuit is constrained"
                ),
            }
        ],
    }
    sims = [
        {
            "iccid": order["iccid"],
            "imsi": "SIMULATED",
            "state": (
                "ACTIVE"
                if order["status"] == "COMPLETED"
                else "RESERVED"
                if order["status"] in {"PROCESSING", "RETRY_WAIT"}
                else "AVAILABLE"
            ),
            "orderId": order["order_id"],
            "updatedAt": order.get("updated_at") or order.get("accepted_at"),
        }
        for order in recent[:100]
    ]
    health_results = {
        name: {
            "service": name,
            "healthy": value["healthy"],
            "state": value["state"],
            "health_score": value["health_score"],
            "allowed_tps": value["allowed_tps"],
            "halted_by": value.get("halted_by"),
            "openOrders": pending + processing,
            "available": available,
            "pending": pending + processing,
            "metrics": value.get("metrics", {}),
            "checkedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        for name, value in services.items()
    }
    billing = {
        "segments": [
            {
                "segment": "SIMULATION",
                "customers": 1 if total else 0,
                "activeSubscriptions": completed,
                "suspendedSubscriptions": counts.get("RETRY_WAIT", 0),
                "billedCents": issued_cents,
                "collectedCents": paid_cents,
                "collectionRate": 0.96 if issued_cents else 0,
            }
        ],
        "balances": [
            {
                "customerId": "C-1001",
                "segment": "SIMULATION",
                "status": "ACTIVE",
                "outstandingCents": issued_cents - paid_cents,
                "creditLimitCents": max(10000000, issued_cents),
                "activeSubscriptions": completed,
                "risk": "NORMAL" if issued_cents == paid_cents else "WATCH",
            }
        ]
        if total
        else [],
        "issuedCents": issued_cents,
        "paidCents": paid_cents,
        "outstandingCents": issued_cents - paid_cents,
        "collectionRate": 0.96 if issued_cents else 0,
    }
    scheduler = {
        "service": "psms",
        "available": False,
        "error": "No scheduler snapshot received",
        "policy": priority_policy.snapshot(),
    }
    if http_client is not None:
        try:
            api_token = os.getenv("RESILIENCE_API_TOKEN")
            response = await http_client.get(
                f"{PSMS_URL}/operations/dashboard",
                timeout=2.0,
                headers=(
                    {"Authorization": f"Bearer {api_token}"}
                    if api_token
                    else {}
                ),
            )
            response.raise_for_status()
            scheduler = {**response.json(), "available": True}
        except (httpx.HTTPError, ValueError) as exc:
            scheduler["error"] = f"{type(exc).__name__}: {exc}"
    return {
        "engine": await status(),
        "engineOrders": recent[:100],
        "orders": {
            "total": total,
            "statusMetrics": [
                {
                    "status": status,
                    "count": counts.get(status, 0),
                    "share": counts.get(status, 0) / total if total else 0,
                }
                for status in status_order
            ],
            "attentionQueue": attention,
            "byPlan": {"IOT-ESSENTIAL": total},
            "completionRate": completed / total if total else 0,
            "generatedAt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        },
        "queue": attention,
        "inventory": inventory,
        "sims": sims,
        "provisioning": {
            "operations": completed + processing,
            "outcomes": [
                {
                    "outcome": "COMPLETED",
                    "count": completed,
                    "share": completed / total if total else 0,
                },
                {
                    "outcome": "RETRY_WAIT",
                    "count": counts.get("RETRY_WAIT", 0),
                    "share": counts.get("RETRY_WAIT", 0) / total if total else 0,
                },
            ],
            "pending": pending + processing,
            "retryable": counts.get("RETRY_WAIT", 0),
            "failedProfiles": counts.get("REJECTED", 0),
            "attention": [],
        },
        "billing": billing,
        "health": health_results,
        "scheduler": scheduler,
    }


@app.post("/control/advance-health", dependencies=[Depends(require_operator)])
async def advance_health():
    return circuit.advance()


@app.post("/control/reset", dependencies=[Depends(require_operator)])
async def reset_simulation():
    try:
        async with reset_lock:
            async with reset_condition:
                await reset_condition.wait_for(lambda: active_operations == 0)
            await to_thread(store.reset)
            await to_thread(queue.reset)
            circuit.reset()
            counters.clear()
            last_worker_errors.clear()
    finally:
        async with reset_condition:
            reset_condition.notify_all()
    return {"reset": True, **circuit.snapshot()}
