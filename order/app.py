from __future__ import annotations

import asyncio
import os
import time
from threading import Lock

import httpx
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel

from common.resilience import (
    PhaseController,
    RollingMetrics,
    ServiceHealthCircuit,
    StateListener,
    ConcurrentCircuitBreaker,
    ConcurrentCircuitBreakerOpen,
)
from common.priority import valid_priority_token


app = FastAPI(title="IoT Resilient Order Service")
profile = PhaseController()
metrics = RollingMetrics()
listener = StateListener()
service_health = ServiceHealthCircuit("order")

INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8092")
ACTIVATION_URL = os.getenv("ACTIVATION_URL", "http://localhost:8093")
downstream_client = httpx.Client(
    timeout=3.0,
    limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
)

inventory_breaker = ConcurrentCircuitBreaker(
    name="order-to-inventory",
    fail_max=int(os.getenv("CIRCUIT_FAIL_MAX", "3")),
    reset_timeout=float(os.getenv("CIRCUIT_RESET_SECONDS", "8")),
    listener=listener,
)
activation_breaker = ConcurrentCircuitBreaker(
    name="order-to-activation",
    fail_max=int(os.getenv("CIRCUIT_FAIL_MAX", "3")),
    reset_timeout=float(os.getenv("CIRCUIT_RESET_SECONDS", "8")),
    listener=listener,
)

orders: dict[str, dict] = {}
orders_lock = Lock()


class CreateOrder(BaseModel):
    order_id: str
    customer_id: str = "C-1001"
    iccid: str = "89148000000000000101"


class StatusUpdate(BaseModel):
    status: str


def post_checked(
    url: str,
    payload: dict,
    timeout: float = 3.0,
    headers: dict[str, str] | None = None,
) -> dict:
    response = downstream_client.post(
        url, json=payload, timeout=timeout, headers=headers
    )
    if response.status_code >= 400:
        raise RuntimeError(f"{url} returned HTTP {response.status_code}: {response.text}")
    return response.json()


@app.on_event("shutdown")
async def close_http_client():
    downstream_client.close()
    await service_health.stop()


@app.on_event("startup")
async def start_service_health():
    service_health.start()


@app.get("/health")
async def health():
    snapshot = metrics.snapshot()
    health = service_health.snapshot()
    dependency = (
        "order-to-inventory"
        if inventory_breaker.current_state == "open"
        else "order-to-activation"
        if activation_breaker.current_state == "open"
        else None
    )
    dependency_probe_tps = min(
        int(health["circuit"]["trial_tps"]), int(health["allowed_tps"])
    )
    allowed_tps = dependency_probe_tps if dependency else health["allowed_tps"]
    circuit_state = (
        "half-open"
        if dependency and allowed_tps > 0
        else "open"
        if allowed_tps == 0
        else health["circuit"]["state"]
    )
    return {
        **health,
        "healthy": health["healthy"] and dependency is None,
        "allowed_tps": allowed_tps,
        "halted_by": dependency,
        "phase": profile.phase,
        "state": (
            "HALF_OPEN"
            if dependency and allowed_tps > 0
            else "OPEN"
            if allowed_tps == 0
            else "READY"
        ),
        "circuit": {
            **health["circuit"],
            "state": circuit_state,
            "allowed_tps": allowed_tps,
        },
        "dependency_breakers": breaker_status(),
        "metrics": snapshot,
    }


@app.get("/metrics")
async def get_metrics():
    return {
        **service_health.snapshot(),
        "metrics": metrics.snapshot(),
        "circuit_breakers": breaker_status(),
    }


@app.post("/control/phase/{phase}")
async def set_phase(phase: str):
    try:
        profile.set_phase(phase)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"service": "order", "phase": profile.phase}


@app.post("/orders")
async def create_order(
    request: CreateOrder,
    x_internal_priority_token: str | None = Header(default=None),
):
    with orders_lock:
        existing = orders.get(request.order_id)
        if existing and existing.get("status") == "COMPLETED":
            return dict(existing)

    started = time.monotonic()
    priority_lane = valid_priority_token(x_internal_priority_token)
    admission = service_health.try_admit(priority_lane)
    if admission is None:
        metrics.record(False, 0.0)
        raise HTTPException(status_code=503, detail="Order service circuit is open")
    try:
        await profile.apply()
        priority_headers = (
            {"X-Internal-Priority-Token": x_internal_priority_token}
            if priority_lane
            else None
        )
        reserved = await inventory_breaker.call(
            post_checked,
            f"{INVENTORY_URL}/reserve",
            {"order_id": request.order_id, "iccid": request.iccid},
            3.0,
            priority_headers,
        )
        activated = await activation_breaker.call(
            post_checked,
            f"{ACTIVATION_URL}/activate",
            {"order_id": request.order_id, "iccid": request.iccid},
            3.0,
            priority_headers,
        )
        with orders_lock:
            orders[request.order_id] = {
                "order_id": request.order_id,
                "customer_id": request.customer_id,
                "iccid": request.iccid,
                "status": "COMPLETED",
                "inventory": reserved,
                "activation": activated,
            }
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(True, elapsed_ms)
        service_health.record_result(admission, True)
        with orders_lock:
            return dict(orders[request.order_id])
    except ConcurrentCircuitBreakerOpen as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        raise HTTPException(status_code=503, detail=f"Circuit open: {exc}")
    except asyncio.CancelledError:
        service_health.cancel(admission)
        raise
    except Exception as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/orders/{order_id}/reserve-confirmed")
async def reserve_confirmed(order_id: str, update: StatusUpdate):
    with orders_lock:
        order = orders.setdefault(
            order_id,
            {"order_id": order_id, "status": "RECEIVED"},
        )
        if order.get("status") != "COMPLETED":
            order["status"] = (
                "RESERVED" if update.status == "RESERVED" else update.status
            )
    return {"order_id": order_id, "status": order["status"]}


@app.post("/orders/{order_id}/complete")
async def complete_order(order_id: str, update: StatusUpdate):
    with orders_lock:
        order = orders.setdefault(
            order_id,
            {"order_id": order_id, "status": "RECEIVED"},
        )
        order["status"] = update.status
    return {"order_id": order_id, "status": order["status"]}


@app.get("/orders")
async def list_orders():
    with orders_lock:
        return list(orders.values())


@app.get("/orders/{order_id}")
async def get_order(order_id: str):
    with orders_lock:
        order = orders.get(order_id)
        if order is None:
            raise HTTPException(status_code=404, detail="Order not found")
        return dict(order)


def breaker_status() -> dict:
    return {
        "order-to-inventory": inventory_breaker.current_state,
        "order-to-activation": activation_breaker.current_state,
        "recent_transitions": list(listener.changes),
    }
