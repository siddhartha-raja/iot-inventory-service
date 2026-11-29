#!/usr/bin/env python3
from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from collections import Counter
from typing import Any

import httpx

CUSTOMER_CYCLE = [
    "C-1001",
    "C-1002",
    "att",
    "C-1003",
    "nokia",
    "C-1004",
    "ntt",
    "C-1005",
    "ericsson",
    "alarm-tech",
    "tektom",
    "C-1006",
    "C-1007",
    "C-1008",
    "C-1009",
    "C-1010",
    "C-1011",
    "C-1012",
    "blocked-demo",
    "C-1013",
]


async def submit_order(
    client: httpx.AsyncClient,
    engine_url: str,
    order_id: str,
    outcomes: Counter[str],
    customer_id: str,
) -> None:
    try:
        response = await client.post(
            f"{engine_url}/work/notify",
            json={
                "order_id": order_id,
                "customer_id": customer_id,
                "iccid": "89148000000000000101",
            },
            timeout=10.0,
        )
        if response.status_code in {200, 202, 403, 429}:
            outcomes[
                {
                    200: "duplicate_or_dispatched",
                    202: "scheduled",
                    403: "blocked",
                    429: "rejected",
                }[response.status_code]
            ] += 1
            return
        outcomes["protocol_errors"] += 1
        print(
            json.dumps(
                {
                    "event": "submit_error",
                    "status": response.status_code,
                    "body": response.text[:200],
                },
                sort_keys=True,
            ),
            flush=True,
        )
    except httpx.HTTPError as exc:
        outcomes["transport_errors"] += 1
        print(
            json.dumps(
                {
                    "event": "submit_error",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                sort_keys=True,
            ),
            flush=True,
        )


async def report(
    client: httpx.AsyncClient,
    engine_url: str,
    outcomes: Counter[str],
    started: float,
) -> dict[str, Any] | None:
    try:
        response = await client.get(f"{engine_url}/status", timeout=5.0)
        response.raise_for_status()
        status: dict[str, Any] = response.json()
        queue = status.get("queue", {})
        print(
            json.dumps(
                {
                    "event": "traffic_report",
                    "elapsed_seconds": round(time.monotonic() - started, 1),
                    "health_score": status.get("health_score"),
                    "allowed_tps": status.get("allowed_tps"),
                    "circuit_state": status.get("circuit_state"),
                    "queue_pending": queue.get("pending"),
                    "queue_processing": queue.get("processing"),
                    "completed": queue.get("completed"),
                    "outcomes": dict(outcomes),
                },
                sort_keys=True,
            ),
            flush=True,
        )
        return status
    except httpx.HTTPError as exc:
        print(
            json.dumps(
                {
                    "event": "status_error",
                    "error": f"{type(exc).__name__}: {exc}",
                },
                sort_keys=True,
            ),
            flush=True,
        )
    return None


async def run() -> None:
    engine_url = os.getenv("ENGINE_URL", "http://localhost:8094").rstrip("/")
    submit_url = os.getenv("PSMS_URL", "http://localhost:8095").rstrip("/")
    target_tps = float(os.getenv("TARGET_TPS", "33"))
    report_interval = float(os.getenv("REPORT_INTERVAL_SECONDS", "5"))
    if target_tps <= 0:
        raise ValueError("TARGET_TPS must be greater than zero")
    if report_interval <= 0:
        raise ValueError("REPORT_INTERVAL_SECONDS must be greater than zero")

    run_id = uuid.uuid4().hex[:10]
    outcomes: Counter[str] = Counter()
    pending_tasks: set[asyncio.Task[None]] = set()
    limits = httpx.Limits(
        max_connections=max(100, int(target_tps) * 4),
        max_keepalive_connections=max(50, int(target_tps) * 2),
    )
    interval = 1.0 / target_tps
    index = 0
    started = time.monotonic()
    next_submission = started
    next_report = started + report_interval
    queue_pause_depth = int(os.getenv("QUEUE_PAUSE_DEPTH", "1000"))
    queue_resume_depth = int(os.getenv("QUEUE_RESUME_DEPTH", "250"))
    submission_paused = False

    api_token = os.getenv("RESILIENCE_API_TOKEN")
    headers = (
        {"Authorization": f"Bearer {api_token}"}
        if api_token
        else {}
    )
    async with httpx.AsyncClient(limits=limits, headers=headers) as client:
        while True:
            now = time.monotonic()
            if submission_paused:
                next_submission = max(next_submission, now + interval)
            if now >= next_submission and not submission_paused:
                task = asyncio.create_task(
                    submit_order(
                        client,
                        submit_url,
                        f"sim-{run_id}-{index}",
                        outcomes,
                        CUSTOMER_CYCLE[index % len(CUSTOMER_CYCLE)],
                    )
                )
                pending_tasks.add(task)
                task.add_done_callback(pending_tasks.discard)
                index += 1
                next_submission += interval

            if now >= next_report:
                status = await report(client, engine_url, outcomes, started)
                if status:
                    queue_depth = int(status.get("queue", {}).get("pending", 0))
                    if queue_depth >= queue_pause_depth:
                        submission_paused = True
                    elif queue_depth <= queue_resume_depth:
                        submission_paused = False
                next_report = now + report_interval

            await asyncio.sleep(min(0.05, max(0.001, next_submission - time.monotonic())))


if __name__ == "__main__":
    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        pass
