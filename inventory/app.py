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


app = FastAPI(title="IoT Resilient Inventory Service")
profile = PhaseController()
metrics = RollingMetrics()
listener = StateListener()
service_health = ServiceHealthCircuit("inventory")
ORDER_URL = os.getenv("ORDER_URL", "http://localhost:8091")
downstream_client = httpx.Client(
    timeout=3.0,
    limits=httpx.Limits(max_connections=100, max_keepalive_connections=50),
)

order_breaker = ConcurrentCircuitBreaker(
    name="inventory-to-order",
    fail_max=int(os.getenv("CIRCUIT_FAIL_MAX", "3")),
    reset_timeout=float(os.getenv("CIRCUIT_RESET_SECONDS", "8")),
    listener=listener,
)

reservations: dict[str, dict] = {}
reservations_lock = Lock()


class ReservationRequest(BaseModel):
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
    dependency = "inventory-to-order" if order_breaker.current_state == "open" else None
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
        "metrics": snapshot,
    }


@app.get("/metrics")
async def get_metrics():
    snapshot = metrics.snapshot()
    return {
        **service_health.snapshot(),
        "metrics": snapshot,
        "circuit_breakers": {
            "inventory-to-order": order_breaker.current_state,
            "recent_transitions": list(listener.changes),
        },
    }


@app.post("/control/phase/{phase}")
async def set_phase(phase: str):
    try:
        profile.set_phase(phase)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"service": "inventory", "phase": profile.phase}


@app.post("/reserve")
async def reserve(
    request: ReservationRequest,
    x_internal_priority_token: str | None = Header(default=None),
):
    started = time.monotonic()
    priority_lane = valid_priority_token(x_internal_priority_token)
    admission = service_health.try_admit(priority_lane)
    if admission is None:
        metrics.record(False, 0.0)
        raise HTTPException(status_code=503, detail="Inventory service circuit is open")
    try:
        await profile.apply()
        with reservations_lock:
            existing = reservations.get(request.order_id)
            if existing:
                if existing["iccid"] != request.iccid:
                    raise HTTPException(
                        status_code=409,
                        detail="Order is already reserved for a different ICCID",
                    )
                result = dict(existing)
            else:
                result = {
                    "order_id": request.order_id,
                    "iccid": request.iccid,
                    "state": "RESERVED",
                }
                reservations[request.order_id] = result

        await order_breaker.call(
            post_checked,
            f"{ORDER_URL}/orders/{request.order_id}/reserve-confirmed",
            {"status": "RESERVED"},
            3.0,
            (
                {"X-Internal-Priority-Token": x_internal_priority_token}
                if priority_lane
                else None
            ),
        )
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(True, elapsed_ms)
        service_health.record_result(admission, True)
        return result
    except ConcurrentCircuitBreakerOpen as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        raise HTTPException(status_code=503, detail=f"Circuit open: {exc}")
    except HTTPException:
        service_health.cancel(admission)
        raise
    except asyncio.CancelledError:
        service_health.cancel(admission)
        raise
    except Exception as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        raise HTTPException(status_code=503, detail=str(exc))


@app.post("/commit")
async def commit(
    request: ReservationRequest,
    x_internal_priority_token: str | None = Header(default=None),
):
    started = time.monotonic()
    admission = service_health.try_admit(valid_priority_token(x_internal_priority_token))
    if admission is None:
        metrics.record(False, 0.0)
        raise HTTPException(status_code=503, detail="Inventory service circuit is open")
    try:
        await profile.apply()
        with reservations_lock:
            reservation = reservations.get(request.order_id)
            if reservation and reservation["iccid"] != request.iccid:
                raise HTTPException(
                    status_code=409,
                    detail="Order is already reserved for a different ICCID",
                )
            if reservation is None:
                reservation = {
                    "order_id": request.order_id,
                    "iccid": request.iccid,
                    "state": "COMMITTED",
                }
                reservations[request.order_id] = reservation
            elif reservation["state"] != "COMMITTED":
                reservation["state"] = "COMMITTED"
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(True, elapsed_ms)
        service_health.record_result(admission, True)
        return {"order_id": request.order_id, "state": "COMMITTED"}
    except asyncio.CancelledError:
        service_health.cancel(admission)
        raise
    except HTTPException:
        service_health.cancel(admission)
        raise
    except Exception as exc:
        elapsed_ms = (time.monotonic() - started) * 1000
        metrics.record(False, elapsed_ms)
        service_health.record_result(admission, False)
        raise HTTPException(status_code=503, detail=str(exc))


@app.get("/reservations")
async def list_reservations():
    with reservations_lock:
        return list(reservations.values())


@app.get("/reservations/{order_id}")
async def get_reservation(order_id: str):
    with reservations_lock:
        reservation = reservations.get(order_id)
        if reservation is None:
            raise HTTPException(status_code=404, detail="Reservation not found")
        return dict(reservation)
