from __future__ import annotations

import asyncio
import os
import random
import time
import threading
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Callable

import pybreaker


@dataclass(frozen=True)
class PhaseProfile:
    delay_seconds: float
    error_rate: float


PHASE_PROFILES = {
    "good": PhaseProfile(0.020, 0.005),
    "bad": PhaseProfile(0.070, 0.010),
    "critical": PhaseProfile(0.800, 1.000),
    "recovery": PhaseProfile(0.040, 0.010),
}


class PhaseController:
    def __init__(self, initial: str = "good") -> None:
        self._phase = initial
        self._lock = threading.Lock()

    @property
    def phase(self) -> str:
        with self._lock:
            return self._phase

    def set_phase(self, phase: str) -> None:
        if phase not in PHASE_PROFILES:
            raise ValueError(f"Unknown traffic phase: {phase}")
        with self._lock:
            self._phase = phase

    async def apply(self) -> None:
        with self._lock:
            profile = PHASE_PROFILES[self._phase]
        if profile.delay_seconds:
            await asyncio.sleep(profile.delay_seconds)
        if random.random() < profile.error_rate:
            raise RuntimeError(f"Injected {self.phase} traffic failure")


class HalfOpenAdmission(str):
    def __new__(cls, token: str):
        admission = super().__new__(cls, "half-open")
        admission.token = token
        return admission


class RollingMetrics:
    def __init__(self, window_seconds: float = 30.0) -> None:
        self.window_seconds = window_seconds
        self._samples: deque[tuple[float, bool, float]] = deque()
        self._lock = threading.Lock()

    def record(self, success: bool, latency_ms: float) -> None:
        now = time.monotonic()
        with self._lock:
            self._samples.append((now, success, latency_ms))
            self._prune_locked(now)

    def _prune_locked(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._samples and self._samples[0][0] < cutoff:
            self._samples.popleft()

    def snapshot(self) -> dict:
        now = time.monotonic()
        with self._lock:
            self._prune_locked(now)
            samples = list(self._samples)

        total = len(samples)
        failures = sum(1 for _, success, _ in samples if not success)
        latencies = sorted(latency for _, _, latency in samples)
        p95 = latencies[max(0, int(len(latencies) * 0.95) - 1)] if latencies else 0.0
        average = sum(latencies) / total if total else 0.0
        return {
            "total": total,
            "successes": total - failures,
            "failures": failures,
            "error_rate": failures / total if total else 0.0,
            "average_latency_ms": round(average, 1),
            "p95_latency_ms": round(p95, 1),
            "throughput_tps": round(total / max(1.0, min(self.window_seconds, now - samples[0][0])) if samples else 0.0, 2),
        }

    def reset(self) -> None:
        with self._lock:
            self._samples.clear()


class ScoreDrivenCircuit:
    HEALTHY_THRESHOLD = 0.85
    OPEN_THRESHOLD = 0.60

    def __init__(
        self,
        max_tps: int,
        trial_tps: int,
        scores: list[float],
        half_open_success_threshold: int,
        half_open_concurrency: int = 1,
        half_open_lease_seconds: float = 30.0,
        recovery_step_tps: int | None = None,
        closed_stability_seconds: float = 120.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_tps < 1 or trial_tps < 1 or trial_tps > max_tps:
            raise ValueError("TPS limits must be positive and trial TPS cannot exceed max TPS")
        if (
            half_open_success_threshold < 1
            or half_open_concurrency < 1
            or half_open_lease_seconds <= 0
            or closed_stability_seconds < 0
        ):
            raise ValueError("Half-open limits must be positive")
        if not scores or any(score < 0 or score > 1 for score in scores):
            raise ValueError("Scores must contain values between 0 and 1")
        recovery_step_tps = recovery_step_tps or max(
            1, (max_tps + 4) // 5
        )
        if recovery_step_tps < 1 or recovery_step_tps > max_tps:
            raise ValueError("Recovery step TPS must be within the configured capacity")

        self.max_tps = max_tps
        self.trial_tps = trial_tps
        self.scores = tuple(scores)
        self.half_open_success_threshold = half_open_success_threshold
        self.half_open_concurrency = half_open_concurrency
        self.half_open_lease_seconds = half_open_lease_seconds
        self.recovery_step_tps = recovery_step_tps
        self.closed_stability_seconds = closed_stability_seconds
        self._clock = clock
        self._index = 0
        self._health_score = self.scores[0]
        self._state = "closed"
        self._degraded_steps = 0
        self._half_open_successes = 0
        self._half_open_leases: dict[str, float] = {}
        self._recovering = False
        self._recovery_steps = 0
        self._healthy_closed_since: float | None = None
        self._transitions: deque[str] = deque(maxlen=50)
        self._lock = threading.Lock()
        self._apply_score_locked(self._health_score)

    def _transition_locked(self, state: str) -> None:
        if state == self._state:
            return
        previous = self._state
        self._transitions.append(f"{self._state}->{state}")
        self._state = state
        self._half_open_leases.clear()
        if state in {"half-open", "closed"}:
            self._half_open_successes = 0
        if state == "open":
            self._recovering = False
            self._recovery_steps = 0
            self._healthy_closed_since = None
        elif state == "closed":
            self._recovering = previous == "half-open"
            self._recovery_steps = 0
            self._healthy_closed_since = (
                self._clock() if self._health_score >= self.HEALTHY_THRESHOLD else None
            )

    def _apply_score_locked(
        self, score: float, *, advance_recovery: bool = False
    ) -> None:
        now = self._clock()
        if score < self.OPEN_THRESHOLD:
            self._degraded_steps = 0
            self._transition_locked("open")
            self._half_open_successes = 0
            return
        if self._state == "open":
            self._degraded_steps = 0
            self._transition_locked("half-open")
            return
        if self._state == "half-open":
            return
        if score >= self.HEALTHY_THRESHOLD:
            self._degraded_steps = 0
            self._transition_locked("closed")
            if self._healthy_closed_since is None:
                self._healthy_closed_since = now
            if self._recovering and advance_recovery:
                self._recovery_steps += 1
            self._complete_stable_recovery_locked(now)
            return
        self._healthy_closed_since = None
        self._degraded_steps += 1
        self._transition_locked("closed")

    def _complete_stable_recovery_locked(self, now: float) -> None:
        if (
            self._recovering
            and self._healthy_closed_since is not None
            and now - self._healthy_closed_since >= self.closed_stability_seconds
        ):
            self._recovering = False
            self._recovery_steps = 0

    def _prune_half_open_leases_locked(self) -> None:
        now = self._clock()
        expired = [
            token
            for token, expires_at in self._half_open_leases.items()
            if expires_at <= now
        ]
        for token in expired:
            self._half_open_leases.pop(token, None)

    def advance(self) -> dict:
        with self._lock:
            self._index = (self._index + 1) % len(self.scores)
            self._health_score = self.scores[self._index]
            self._apply_score_locked(
                self._health_score, advance_recovery=True
            )
            return self._snapshot_locked()

    def observe(self, score: float) -> dict:
        if score < 0 or score > 1:
            raise ValueError("Health score must be between 0 and 1")
        with self._lock:
            self._health_score = score
            self._apply_score_locked(score)
            return self._snapshot_locked()

    def try_admit(self, priority_lane: bool = False) -> str | None:
        if priority_lane:
            return "priority"
        with self._lock:
            self._prune_half_open_leases_locked()
            if self._state == "open":
                return None
            if self._state == "half-open":
                if len(self._half_open_leases) >= self.half_open_concurrency:
                    return None
                token = uuid.uuid4().hex
                self._half_open_leases[token] = (
                    self._clock() + self.half_open_lease_seconds
                )
                return HalfOpenAdmission(token)
            return self._state

    def cancel_admission(self, state: str) -> None:
        if state == "priority":
            return
        if state != "half-open":
            return
        with self._lock:
            self._prune_half_open_leases_locked()
            token = getattr(state, "token", None)
            if token is not None:
                self._half_open_leases.pop(token, None)
            elif self._half_open_leases:
                self._half_open_leases.pop(next(iter(self._half_open_leases)))

    def record_result(self, attempted_state: str, succeeded: bool) -> None:
        if attempted_state == "priority":
            return
        with self._lock:
            if attempted_state != "half-open":
                return
            self._prune_half_open_leases_locked()
            token = getattr(attempted_state, "token", None)
            if token is None:
                token = (
                    next(iter(self._half_open_leases))
                    if self._half_open_leases
                    else None
                )
            if token is None or token not in self._half_open_leases:
                return
            self._half_open_leases.pop(token)
            if not succeeded and self._state == "half-open":
                self._transition_locked("open")
                self._degraded_steps = 0
                return
            if succeeded and self._state == "half-open":
                self._half_open_successes += 1
                if (
                    self._health_score >= self.HEALTHY_THRESHOLD
                    and self._half_open_successes >= self.half_open_success_threshold
                ):
                    self._transition_locked("closed")

    def allowed_tps_locked(self) -> int:
        self._complete_stable_recovery_locked(self._clock())
        if self._state == "open":
            return 0
        if self._state == "half-open":
            return self.trial_tps
        ramped_recovery_tps = self.recovery_step_tps * (
            self._recovery_steps + 1
        )
        recovery_cap_tps = min(
            max(self.recovery_step_tps, self.max_tps - self.recovery_step_tps),
            ramped_recovery_tps,
            self.max_tps,
        )
        if self._health_score >= self.HEALTHY_THRESHOLD:
            if self._recovering:
                return recovery_cap_tps
            return self.max_tps
        reduction = self._degraded_steps * max(1, self.max_tps // 10)
        degraded_tps = max(self.trial_tps, self.max_tps - reduction)
        return min(degraded_tps, recovery_cap_tps) if self._recovering else degraded_tps

    def priority_bypass_active(self) -> bool:
        with self._lock:
            self._complete_stable_recovery_locked(self._clock())
            return (
                self._state != "closed"
                or self._recovering
                or self._health_score < self.HEALTHY_THRESHOLD
            )

    def reset(self) -> dict:
        with self._lock:
            self._index = 0
            self._health_score = self.scores[0]
            self._degraded_steps = 0
            self._half_open_successes = 0
            self._half_open_leases.clear()
            self._recovering = False
            self._recovery_steps = 0
            self._healthy_closed_since = None
            self._transition_locked("closed")
            self._transitions.clear()
            self._apply_score_locked(self._health_score)
            if self._state != "open":
                self._recovering = False
                self._recovery_steps = 0
            return self._snapshot_locked()

    def snapshot(self) -> dict:
        with self._lock:
            return self._snapshot_locked()

    def _snapshot_locked(self) -> dict:
        self._prune_half_open_leases_locked()
        self._complete_stable_recovery_locked(self._clock())
        return {
            "state": self._state,
            "health_score": round(self._health_score, 3),
            "allowed_tps": self.allowed_tps_locked(),
            "max_tps": self.max_tps,
            "trial_tps": self.trial_tps,
            "degraded_steps": self._degraded_steps,
            "recovering": self._recovering,
            "recovery_steps": self._recovery_steps,
            "recovery_step_tps": self.recovery_step_tps,
            "closed_stability_seconds": self.closed_stability_seconds,
            "healthy_closed_seconds": round(
                max(0.0, self._clock() - self._healthy_closed_since), 3
            )
            if self._healthy_closed_since is not None
            else 0.0,
            "score_index": self._index,
            "score_sequence_length": len(self.scores),
            "half_open_successes": self._half_open_successes,
            "half_open_success_threshold": self.half_open_success_threshold,
            "half_open_inflight": len(self._half_open_leases),
            "half_open_lease_seconds": self.half_open_lease_seconds,
            "recent_transitions": list(self._transitions),
            "priority_bypass_active": (
                self._state != "closed"
                or self._recovering
                or self._health_score < self.HEALTHY_THRESHOLD
            ),
        }


class ServiceHealthCircuit:
    def __init__(
        self,
        service: str,
        *,
        max_tps: int = 30,
        trial_tps: int = 3,
        default_scores: str = (
            "0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,0.95,"
            "0.82,0.78,0.74,0.68,0.62,0.55,0.50,0.45"
        ),
    ) -> None:
        scores = [
            float(value.strip())
            for value in os.getenv("HEALTH_SCORE_SEQUENCE", default_scores).split(",")
            if value.strip()
        ]
        self.service = service
        self.interval = float(os.getenv("HEALTH_SCORE_INTERVAL_SECONDS", "20"))
        self.circuit = ScoreDrivenCircuit(
            max_tps=max_tps,
            trial_tps=trial_tps,
            scores=scores,
            half_open_success_threshold=int(
                os.getenv("HALF_OPEN_SUCCESS_THRESHOLD", "3")
            ),
            half_open_concurrency=int(os.getenv("HALF_OPEN_CONCURRENCY", "1")),
            half_open_lease_seconds=float(
                os.getenv("HALF_OPEN_LEASE_SECONDS", "30")
            ),
            recovery_step_tps=int(
                os.getenv(
                    "RECOVERY_STEP_TPS",
                    str(max(1, (max_tps + 4) // 5)),
                )
            ),
            closed_stability_seconds=float(
                os.getenv("CLOSED_STABILITY_SECONDS", "120")
            ),
        )
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._advance())

    async def stop(self) -> None:
        if self._task is None:
            return
        self._task.cancel()
        await asyncio.gather(self._task, return_exceptions=True)
        self._task = None

    async def _advance(self) -> None:
        while True:
            await asyncio.sleep(self.interval)
            self.circuit.advance()

    def try_admit(self, priority_lane: bool = False) -> str | None:
        return self.circuit.try_admit(priority_lane)

    def record_result(self, state: str | None, succeeded: bool) -> None:
        if state is not None:
            self.circuit.record_result(state, succeeded)

    def cancel(self, state: str | None) -> None:
        if state is not None:
            self.circuit.cancel_admission(state)

    def snapshot(self) -> dict:
        circuit = self.circuit.snapshot()
        return {
            "service": self.service,
            "healthy": circuit["state"] != "open",
            "state": circuit["state"].upper().replace("-", "_"),
            "health_score": circuit["health_score"],
            "allowed_tps": circuit["allowed_tps"],
            "circuit": circuit,
        }


class StateListener(pybreaker.CircuitBreakerListener):
    def __init__(self) -> None:
        self.changes: deque[str] = deque(maxlen=20)

    def state_change(self, cb, old_state, new_state) -> None:
        self.changes.append(f"{old_state.name}->{new_state.name}")


class ConcurrentCircuitBreakerOpen(RuntimeError):
    pass


class ConcurrentCircuitBreaker:
    def __init__(
        self,
        name: str,
        fail_max: int,
        reset_timeout: float,
        listener: StateListener | None = None,
    ) -> None:
        if fail_max < 1 or reset_timeout < 0:
            raise ValueError("Circuit breaker limits must be positive")
        self.name = name
        self.fail_max = fail_max
        self.reset_timeout = reset_timeout
        self.listener = listener
        self._state = "closed"
        self._failures = 0
        self._opened_at = 0.0
        self._half_open_probe = False
        self._lock = threading.Lock()

    @property
    def current_state(self) -> str:
        with self._lock:
            return self._state

    async def call(self, function, *args) -> object:
        probe = self._begin_call()
        try:
            result = await asyncio.to_thread(function, *args)
        except asyncio.CancelledError:
            self._cancel_call(probe)
            raise
        except Exception:
            self._record_result(probe, False)
            raise
        self._record_result(probe, True)
        return result

    def _begin_call(self) -> bool:
        with self._lock:
            now = time.monotonic()
            if self._state == "open":
                if now - self._opened_at < self.reset_timeout:
                    raise ConcurrentCircuitBreakerOpen(
                        f"{self.name} circuit breaker is open"
                    )
                self._transition_locked("half-open")
            if self._state == "half-open":
                if self._half_open_probe:
                    raise ConcurrentCircuitBreakerOpen(
                        f"{self.name} half-open probe is already in flight"
                    )
                self._half_open_probe = True
                return True
            return False

    def _record_result(self, probe: bool, succeeded: bool) -> None:
        with self._lock:
            if probe:
                self._half_open_probe = False
                if succeeded:
                    self._failures = 0
                    self._transition_locked("closed")
                else:
                    self._opened_at = time.monotonic()
                    self._transition_locked("open")
                return
            if succeeded:
                self._failures = 0
                return
            self._failures += 1
            if self._failures >= self.fail_max:
                self._opened_at = time.monotonic()
                self._transition_locked("open")

    def _cancel_call(self, probe: bool) -> None:
        if not probe:
            return
        with self._lock:
            self._half_open_probe = False

    def open(self) -> None:
        with self._lock:
            self._opened_at = time.monotonic()
            self._half_open_probe = False
            self._transition_locked("open")

    def close(self) -> None:
        with self._lock:
            self._failures = 0
            self._half_open_probe = False
            self._transition_locked("closed")

    def _transition_locked(self, state: str) -> None:
        if state == self._state:
            return
        previous = self._state
        self._state = state
        if self.listener is not None:
            self.listener.changes.append(f"{previous}->{state}")
