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


app = FastAPI(title="IoT Resilient Activation Service")
profile = PhaseController()
metrics = RollingMetrics()
listener = StateListener()
service_health = ServiceHealthCircuit("activation")
INVENTORY_URL = os.getenv("INVENTORY_URL", "http://localhost:8092")
ORDER_URL = os.getenv("ORDER_URL", "http://localhost:8091")
downstream_client = httpx.Client(
    timeout=3.0,
    limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
)

inventory_breaker = ConcurrentCircuitBreaker(
    name="activation-to-inventory",
    fail_max=int(os.getenv("CIRCUIT_FAIL_MAX", "3")),
    reset_timeout=float(os.getenv("CIRCUIT_RESET_SECONDS", "8")),
    listener=listener,
)
order_breaker = ConcurrentCircuitBreaker(
    name="activation-to-order",
    fail_max=int(os.getenv("CIRCUIT_FAIL_MAX", "3")),
    reset_timeout=float(os.getenv("CIRCUIT_RESET_SECONDS", "8")),
    listener=listener,
)

stuck: dict[str, dict] = {}
completed: dict[str, dict] = {}
lock = Lock()


class ActivationRequest(BaseModel):
    order_id: str
    iccid: str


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
    with lock:
        stuck_count = len(stuck)
    dependency = (
        "activation-to-inventory"
        if inventory_breaker.current_state == "open"
        else "activation-to-order"
        if order_breaker.current_state == "open"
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
        "healthy": health["healthy"]
        and dependency is None
        and stuck_count == 0,
        "allowed_tps": allowed_tps,
        "halted_by": dependency,
        "phase": profile.phase,
        "state": (
            "HALF_OPEN"
            if dependency and allowed_tps > 0
            else "OPEN"
            if allowed_tps == 0
            else "RECONCILE"
            if stuck_count
            else "READY"
        ),
        "circuit": {
            **health["circuit"],
            "state": circuit_state,
            "allowed_tps": allowed_tps,
        },
        "stuck": stuck_count,
        "metrics": snapshot,
    }


@app.get("/metrics")
async def get_metrics():
    snapshot = metrics.snapshot()
    with lock:
        stuck_count = len(stuck)
    return {
        **service_health.snapshot(),
        "metrics": snapshot,
        "stuck": stuck_count,
        "circuit_breakers": {
            "activation-to-inventory": inventory_breaker.current_state,
            "activation-to-order": order_breaker.current_state,
            "recent_transitions": list(listener.changes),
        },
    }


@app.post("/control/phase/{phase}")
async def set_phase(phase: str):
    try:
        profile.set_phase(phase)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"service": "activation", "phase": profile.phase}


@app.post("/activate")
async def activate(
    request: ActivationRequest,
    x_internal_priority_token: str | None = Header(default=None),
):
    with lock:
        existing = completed.get(request.order_id)
        if existing:
            if existing["iccid"] != request.iccid:
                raise HTTPException(
                    status_code=409,
                    detail="Order is already activated for a different ICCID",
                )
            return dict(existing)

    started = time.monotonic()
    priority_lane = valid_priority_token(x_internal_priority_token)
    admission = service_health.try_admit(priority_lane)
    if admission is None:
        with lock:
            existing = completed.get(request.order_id)
            if not existing:
                stuck[request.order_id] = {
                    "order_id": request.order_id,
                    "iccid": request.iccid,
                    "status": "PENDING",
                    "reason": "Activation service circuit is open",
                }
        if existing:
            return dict(existing)
        metrics.record(False, 0.0)
        raise HTTPException(status_code=503, detail="Activation service circuit is open")
    try:
        await profile.apply()
        await inventory_breaker.call(
            post_checked,
            f"{INVENTORY_URL}/commit",
            {"order_id": request.order_id, "iccid": request.iccid},
            3.0,
            (
                {"X-Internal-Priority-Token": x_internal_priority_token}
                if priority_lane
                else None
            ),
        )
        await order_breaker.call(
            post_checked,
            f"{ORDER_URL}/orders/{request.order_id}/complete",
            {"status": "COMPLETED"},
            3.0,
            (
                {"X-Internal-Priority-Token": x_internal_priority_token}
                if priority_lane
                else None
            ),
        )
        result = {
            "order_id": request.order_id,
            "iccid": request.iccid,
            "status": "ACTIVATED",
        }
        with lock:
            completed[request.order_id] = result
            stuck.pop(request.order_id, None)
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(True, elapsed_ms)
        service_health.record_result(admission, True)
        return result
    except ConcurrentCircuitBreakerOpen as exc:
        with lock:
            existing = completed.get(request.order_id)
            if not existing:
                stuck[request.order_id] = {
                    "order_id": request.order_id,
                    "iccid": request.iccid,
                    "status": "PENDING",
                    "reason": f"Circuit open: {exc}",
                }
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        if existing:
            return dict(existing)
        raise HTTPException(status_code=503, detail=f"Circuit open: {exc}")
    except asyncio.CancelledError:
        service_health.cancel(admission)
        raise
    except Exception as exc:
        with lock:
            existing = completed.get(request.order_id)
            if not existing:
                stuck[request.order_id] = {
                    "order_id": request.order_id,
                    "iccid": request.iccid,
                    "status": "PENDING",
                    "reason": str(exc),
                }
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        if existing:
            return dict(existing)
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/stuck")
async def get_stuck():
    with lock:
        return {"count": len(stuck), "orders": list(stuck.values())}


@app.get("/activations")
async def list_activations():
    with lock:
        return list(completed.values())


@app.get("/activations/{order_id}")
async def get_activation(order_id: str):
    with lock:
        activation = completed.get(order_id)
        if activation is None:
            raise HTTPException(status_code=404, detail="Activation not found")
        return dict(activation)


@app.post("/stuck/replay")
async def replay_stuck():
    profile.set_phase("recovery")
    replayed = []
    failed = []
    with lock:
        pending = list(stuck.values())

    for item in pending:
        try:
            await profile.apply()
            await inventory_breaker.call(
                post_checked,
                f"{INVENTORY_URL}/commit",
                {"order_id": item["order_id"], "iccid": item["iccid"]},
            )
            await order_breaker.call(
                post_checked,
                f"{ORDER_URL}/orders/{item['order_id']}/complete",
                {"status": "COMPLETED"},
            )
            result = {
                "order_id": item["order_id"],
                "iccid": item["iccid"],
                "status": "ACTIVATED",
            }
            with lock:
                stuck.pop(item["order_id"], None)
                completed[item["order_id"]] = result
            replayed.append(item["order_id"])
            metrics.record(True, 40.0)
        except Exception as exc:
            failed.append({"order_id": item["order_id"], "reason": str(exc)})
            metrics.record(False, 40.0)

    return {"replayed": replayed, "failed": failed}
