from __future__ import annotations

import asyncio
import os
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from typing import Any

import httpx
from fastapi import Depends, FastAPI, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from common.auth import (
    Principal,
    authenticate_principal,
    authorize_customer,
    require_operator,
)
from common.priority import PriorityPolicy
from psms.storage import PrioritySchedulerStore, QueueFullError


DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://resilience:resilience_pw@localhost:5434/resilience",
)
BPM_TRIGGER_URL = os.getenv(
    "BPM_TRIGGER_URL", "http://localhost:8094/submit"
).rstrip("/")
QUEUE_CAPACITY = int(os.getenv("PSMS_QUEUE_CAPACITY", "10000"))
LEASE_SECONDS = float(os.getenv("PSMS_LEASE_SECONDS", "30"))
WORKERS = int(os.getenv("PSMS_WORKERS", "2"))
ENGINE_API_TOKEN = os.getenv("RESILIENCE_API_TOKEN")
RETRY_BASE_SECONDS = float(os.getenv("PSMS_RETRY_BASE_SECONDS", "1"))
RETRY_MAX_SECONDS = float(os.getenv("PSMS_RETRY_MAX_SECONDS", "30"))
POLL_SECONDS = float(os.getenv("PSMS_POLL_SECONDS", "0.1"))

if QUEUE_CAPACITY < 1 or LEASE_SECONDS <= 0 or WORKERS < 1:
    raise ValueError("PSMS capacity, lease duration and workers must be positive")
if RETRY_BASE_SECONDS <= 0 or RETRY_MAX_SECONDS < RETRY_BASE_SECONDS:
    raise ValueError("PSMS retry configuration is invalid")

store = PrioritySchedulerStore(DATABASE_URL, QUEUE_CAPACITY, LEASE_SECONDS)
policy = PriorityPolicy()
http_client: httpx.AsyncClient | None = None
tasks: list[asyncio.Task] = []
counters: Counter[str] = Counter()
instance_id = f"psms-{uuid.uuid4().hex[:8]}"


class WorkNotification(BaseModel):
    order_id: str = Field(min_length=1, max_length=128)
    customer_id: str = Field(min_length=1, max_length=128)
    iccid: str = Field(min_length=1, max_length=32)
    workflow: str = Field(default="SIM_ACTIVATION", min_length=1, max_length=64)


async def to_thread(function, *args):
    return await asyncio.to_thread(function, *args)


def retry_delay(attempt: int) -> float:
    exponent = max(0, attempt - 1)
    if exponent >= 30 or RETRY_BASE_SECONDS * (2**min(exponent, 30)) >= RETRY_MAX_SECONDS:
        return RETRY_MAX_SECONDS
    return RETRY_BASE_SECONDS * (2**exponent)


async def dispatch(owner: str) -> None:
    assert http_client is not None
    while True:
        try:
            record = await to_thread(store.claim, owner)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            counters["claim_failures"] += 1
            counters["last_claim_error"] += 1
            await asyncio.sleep(POLL_SECONDS)
            continue
        if record is None:
            await asyncio.sleep(POLL_SECONDS)
            continue
        try:
            response = await http_client.post(
                BPM_TRIGGER_URL,
                json={
                    "order_id": record["order_id"],
                    "customer_id": record["customer_id"],
                    "iccid": record["iccid"],
                    "workflow": record["workflow"],
                },
                headers={
                    "X-Scheduler-Source": "PSMS",
                    **(
                        {"Authorization": f"Bearer {ENGINE_API_TOKEN}"}
                        if ENGINE_API_TOKEN
                        else {}
                    ),
                },
            )
            if response.status_code in {200, 202}:
                completed = await to_thread(
                    store.complete, record["order_id"], owner, response.json()
                )
                if completed:
                    counters[f"{record['traffic_class'].lower()}_dispatched"] += 1
                else:
                    counters["stale_dispatch_leases"] += 1
            elif response.status_code == 403:
                reason = response.text[:1000]
                blocked = await to_thread(
                    store.block, record["order_id"], owner, reason
                )
                if blocked:
                    counters["blocked_dispatch"] += 1
                else:
                    counters["stale_dispatch_leases"] += 1
            else:
                reason = (
                    f"Trigger returned HTTP {response.status_code}: "
                    f"{response.text[:800]}"
                )
                retried = await to_thread(
                    store.retry,
                    record["order_id"],
                    owner,
                    reason,
                    retry_delay(int(record["attempts"])),
                )
                if retried:
                    counters["dispatch_retries"] += 1
                else:
                    counters["stale_dispatch_leases"] += 1
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            counters["dispatch_failures"] += 1
            try:
                retried = await to_thread(
                    store.retry,
                    record["order_id"],
                    owner,
                    f"{type(exc).__name__}: {exc}",
                    retry_delay(int(record["attempts"])),
                )
                if not retried:
                    counters["stale_dispatch_leases"] += 1
            except Exception:
                counters["retry_failures"] += 1
            await asyncio.sleep(min(POLL_SECONDS, RETRY_BASE_SECONDS))


@asynccontextmanager
async def lifespan(_: FastAPI):
    global http_client, tasks
    await to_thread(store.open)
    http_client = httpx.AsyncClient(
        timeout=10.0,
        limits=httpx.Limits(max_connections=50, max_keepalive_connections=25),
    )
    tasks = [
        asyncio.create_task(dispatch(f"{instance_id}-worker-{number}"))
        for number in range(WORKERS)
    ]
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await http_client.aclose()
        await to_thread(store.close)


app = FastAPI(title="Priority Order Scheduling Processor", lifespan=lifespan)


@app.get("/health")
async def health():
    snapshot = await to_thread(store.snapshot, 10)
    return {
        "service": "priority-order-scheduling-processor",
        "acronym": "PSMS",
        "healthy": True,
        "target": BPM_TRIGGER_URL,
        "workers": WORKERS,
        "pending": snapshot["pending"],
    }


@app.post("/work/notify")
async def notify(
    notification: WorkNotification,
    principal: Principal = Depends(authenticate_principal),
):
    authorize_customer(principal, notification.customer_id)
    classified = policy.classify(
        principal.customer_id or notification.customer_id
    )
    try:
        record, duplicate = await to_thread(
            store.notify,
            notification.order_id,
            notification.customer_id,
            notification.iccid,
            notification.workflow,
            classified.traffic_class,
            classified.priority_rank,
            classified.throttle_exempt,
            classified.reason,
        )
    except QueueFullError as exc:
        raise HTTPException(
            status_code=429,
            detail={"code": "PSMS_QUEUE_FULL", "message": str(exc)},
        )
    if classified.decision == "DENY":
        counters["blocked"] += 1
        return JSONResponse(
            status_code=403,
            content={
                "work": record,
                "duplicate": duplicate,
                "decision": classified.decision,
                "reason": classified.reason,
            },
        )
    counters[f"{classified.traffic_class.lower()}_accepted"] += 1
    return JSONResponse(
        status_code=200 if duplicate else 202,
        content={
            "work": record,
            "duplicate": duplicate,
            "decision": classified.decision,
            "traffic_class": classified.traffic_class,
            "priority_rank": classified.priority_rank,
            "workflow": notification.workflow,
        },
    )


@app.get("/operations/dashboard", dependencies=[Depends(require_operator)])
async def operations_dashboard():
    snapshot = await to_thread(store.snapshot, 100)
    return {
        "service": "priority-order-scheduling-processor",
        "instanceId": instance_id,
        "target": BPM_TRIGGER_URL,
        "triggerMode": "BPM_READY_ENGINE_ADAPTER",
        **snapshot,
        "policy": policy.snapshot(),
        "counters": dict(counters),
        "selectionOrder": [
            "P0 allowlist",
            "P1 allowlist",
            "standard FIFO",
            "blocklist rejected",
        ],
    }


@app.post("/control/reset", dependencies=[Depends(require_operator)])
async def reset():
    await to_thread(store.reset)
    counters.clear()
    return {"reset": True}
