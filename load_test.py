#!/usr/bin/env python3
from __future__ import annotations

import argparse
import asyncio
import json
import os
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any

import httpx


async def submit_order(
    client: httpx.AsyncClient, engine_url: str, run_id: str, index: int
) -> tuple[str, str | None]:
    try:
        response = await client.post(
            f"{engine_url}/submit",
            json={
                "order_id": f"{run_id}-{index}",
                "customer_id": "C-1001",
                "iccid": "89148000000000000101",
            },
            timeout=10.0,
        )
        if response.status_code == 200:
            return "completed_immediately", None
        if response.status_code == 202:
            return "queued", None
        if response.status_code == 429:
            return "rejected", None
        return "failed", f"HTTP {response.status_code}: {response.text[:200]}"
    except httpx.HTTPError as exc:
        return "transport_error", f"{type(exc).__name__}: {exc}"


async def get_status(client: httpx.AsyncClient, engine_url: str) -> dict[str, Any]:
    response = await client.get(f"{engine_url}/status", timeout=5.0)
    response.raise_for_status()
    return response.json()


async def stress(
    client: httpx.AsyncClient, engine_url: str, target_tps: float, duration: float
) -> dict[str, Any]:
    run_id = uuid.uuid4().hex[:10]
    tasks: list[asyncio.Task[tuple[str, str | None]]] = []
    observations: list[dict[str, Any]] = []
    transitions: list[str] = []
    peak_pending = 0
    started = time.monotonic()
    deadline = started + duration
    interval = 1.0 / target_tps
    next_report = started + 2.0
    index = 0

    while time.monotonic() < deadline:
        expected = started + index * interval
        delay = expected - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        if time.monotonic() >= deadline:
            break
        tasks.append(
            asyncio.create_task(submit_order(client, engine_url, run_id, index))
        )
        index += 1

        if time.monotonic() >= next_report:
            state = await get_status(client, engine_url)
            queue_pending = int(state["queue"]["pending"])
            peak_pending = max(peak_pending, queue_pending)
            circuit_state = state["circuit_state"]
            if not transitions or transitions[-1] != circuit_state:
                transitions.append(circuit_state)
            observation = {
                "elapsed_seconds": round(time.monotonic() - started, 1),
                "generated_requests": index,
                "health_score": state["health_score"],
                "allowed_tps": state["allowed_tps"],
                "circuit_state": circuit_state,
                "queue_pending": queue_pending,
                "queue_processing": state["queue"]["processing"],
                "completed": state["queue"]["completed"],
            }
            observations.append(observation)
            print(json.dumps(observation, sort_keys=True), flush=True)
            next_report += 2.0

    generated_seconds = time.monotonic() - started
    results = await asyncio.gather(*tasks)
    outcomes = Counter(outcome for outcome, _ in results)
    errors = list(dict.fromkeys(error for _, error in results if error))[:10]
    return {
        "run_id": run_id,
        "target_tps": target_tps,
        "duration_seconds": round(generated_seconds, 3),
        "requested": len(tasks),
        "actual_request_tps": round(len(tasks) / max(generated_seconds, 0.001), 2),
        **{
            key: outcomes[key]
            for key in (
                "completed_immediately",
                "queued",
                "rejected",
                "failed",
                "transport_error",
            )
        },
        "errors": errors,
        "circuit_transitions_observed": transitions,
        "peak_pending": peak_pending,
        "samples": observations,
    }


async def wait_for_reflow(
    client: httpx.AsyncClient,
    engine_url: str,
    expected_completed: int,
    timeout: float,
) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    state: dict[str, Any] = {}
    while time.monotonic() < deadline:
        state = await get_status(client, engine_url)
        if (
            state["queue"]["completed"] >= expected_completed
            and state["queue"]["pending"] == 0
            and state["queue"]["processing"] == 0
        ):
            return {"drained": True, "elapsed_seconds": timeout - (deadline - time.monotonic()), **state}
        await asyncio.sleep(0.25)
    return {"drained": False, **state}


async def main(args: argparse.Namespace) -> None:
    engine_url = args.engine_url.rstrip("/")
    limits = httpx.Limits(max_connections=max(100, int(args.target_tps) * 4))
    api_token = os.getenv("RESILIENCE_API_TOKEN")
    headers = (
        {"Authorization": f"Bearer {api_token}"}
        if api_token
        else {}
    )
    async with httpx.AsyncClient(limits=limits, headers=headers) as client:
        reset = await client.post(f"{engine_url}/control/reset", timeout=10.0)
        reset.raise_for_status()
        started_at = datetime.now(timezone.utc).isoformat()
        result = await stress(client, engine_url, args.target_tps, args.duration)
        accepted = result["queued"] + result["completed_immediately"]
        final = await wait_for_reflow(
            client, engine_url, accepted, args.drain_timeout
        )
        print(
            json.dumps(
                {
                    "event": "stress_test_completed",
                    "started_at": started_at,
                    "finished_at": datetime.now(timezone.utc).isoformat(),
                    "stress": result,
                    "reflow": final,
                },
                indent=2,
                sort_keys=True,
            ),
            flush=True,
        )

        if result["transport_error"] or result["failed"]:
            raise SystemExit("Stress test had transport or protocol failures")
        if not final["drained"]:
            raise SystemExit("Queue did not fully reflow within drain timeout")
        observed = set(result["circuit_transitions_observed"])
        if not {"closed", "open", "half-open"}.issubset(observed):
            raise SystemExit(f"Required circuit states were not observed: {sorted(observed)}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Stress the score-driven resilient order flow at a real request rate"
    )
    parser.add_argument("--engine-url", default="http://localhost:8094")
    parser.add_argument("--target-tps", type=float, default=33.0)
    parser.add_argument("--duration", type=float, default=390.0)
    parser.add_argument("--drain-timeout", type=float, default=180.0)
    return parser.parse_args()


if __name__ == "__main__":
    if __package__:
        raise SystemExit("Run load_test.py as a script")
    asyncio.run(main(parse_args()))
