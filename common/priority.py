from __future__ import annotations

import os
import hmac
from dataclasses import dataclass


DEFAULT_ALLOWLIST = {
    "alarm": ("Alarm Tech", "P0"),
    "alarm-tech": ("Alarm Tech", "P0"),
    "alarm.com": ("Alarm.com", "P0"),
    "tectom": ("Tectom", "P1"),
    "tektom": ("Tektom", "P1"),
    "nokia": ("Nokia", "P0"),
    "ericsson": ("Ericsson", "P0"),
    "erricson": ("Ericsson", "P0"),
    "att": ("AT&T", "P0"),
    "at&t": ("AT&T", "P0"),
    "ntt": ("NTT", "P1"),
}
DEFAULT_BLOCKLIST = {"blocked-demo", "fraud-hold", "suspended-test"}


@dataclass(frozen=True)
class CustomerPolicy:
    customer_id: str
    display_name: str
    traffic_class: str
    priority_rank: int
    throttle_exempt: bool
    decision: str
    reason: str


def _configured_values(name: str, defaults: set[str]) -> set[str]:
    configured = os.getenv(name)
    if configured is None:
        return set(defaults)
    return {item.strip().casefold() for item in configured.split(",") if item.strip()}


class PriorityPolicy:
    def __init__(self) -> None:
        self.allowlist = {
            customer_id.casefold(): (display_name, priority)
            for customer_id, (display_name, priority) in DEFAULT_ALLOWLIST.items()
        }
        configured_allowlist = os.getenv("PRIORITY_CUSTOMER_ALLOWLIST")
        if configured_allowlist:
            for item in configured_allowlist.split(","):
                customer_id = item.strip().casefold()
                if customer_id:
                    self.allowlist.setdefault(customer_id, (item.strip(), "P1"))
        self.blocklist = _configured_values(
            "PRIORITY_CUSTOMER_BLOCKLIST", DEFAULT_BLOCKLIST
        )

    def classify(self, customer_id: str) -> CustomerPolicy:
        normalized = customer_id.strip().casefold()
        if normalized in self.blocklist:
            return CustomerPolicy(
                customer_id=customer_id,
                display_name=customer_id,
                traffic_class="BLOCKED",
                priority_rank=999,
                throttle_exempt=False,
                decision="DENY",
                reason="Customer is on the priority traffic blocklist",
            )
        allowed = self.allowlist.get(normalized)
        if allowed:
            display_name, level = allowed
            return CustomerPolicy(
                customer_id=customer_id,
                display_name=display_name,
                traffic_class="PRIORITY",
                priority_rank=0 if level == "P0" else 1,
                throttle_exempt=True,
                decision="ALLOW",
                reason=f"Priority customer {level}; protected throttle lane",
            )
        return CustomerPolicy(
            customer_id=customer_id,
            display_name=customer_id,
            traffic_class="STANDARD",
            priority_rank=10,
            throttle_exempt=False,
            decision="DEFAULT",
            reason="Standard admission and circuit limits apply",
        )

    def snapshot(self) -> dict:
        return {
            "allow": [
                {
                    "customerId": customer_id,
                    "displayName": display_name,
                    "priority": level,
                }
                for customer_id, (display_name, level) in sorted(
                    self.allowlist.items(), key=lambda item: (item[1][1], item[1][0])
                )
            ],
            "block": sorted(self.blocklist),
        }


def valid_priority_token(value: str | None) -> bool:
    expected = os.getenv("PRIORITY_BYPASS_TOKEN", "resilience-lab-internal")
    return bool(value and hmac.compare_digest(value, expected))
