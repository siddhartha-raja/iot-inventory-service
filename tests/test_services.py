from __future__ import annotations

import importlib

from fastapi.testclient import TestClient

from activation.app import app as activation_app
from order.app import app as order_app


def test_activation_stuck_replay_flow(monkeypatch):
    activation_module = importlib.import_module("activation.app")
    monkeypatch.setattr(
        activation_module,
        "post_checked",
        lambda url, payload, timeout=3.0: {"status": "ok"},
    )

    with TestClient(activation_app) as client:
        response = client.post("/control/phase/critical")
        assert response.status_code == 200

        blocked = client.post(
            "/activate",
            json={"order_id": "stuck-100", "iccid": "89148000000000000101"},
        )
        assert blocked.status_code == 503
        assert client.get("/stuck").json()["count"] == 1

        replay = client.post("/stuck/replay")
        assert replay.status_code == 200
        assert replay.json()["replayed"] == ["stuck-100"]
        assert client.get("/stuck").json()["count"] == 0


def test_open_dependency_reports_bounded_recovery_probe_capacity():
    order_module = importlib.import_module("order.app")
    with TestClient(order_app) as client:
        order_module.inventory_breaker.open()
        health = client.get("/health").json()
        assert health["allowed_tps"] == 3
        assert health["circuit"]["state"] == "half-open"
        assert health["halted_by"] == "order-to-inventory"
        order_module.inventory_breaker.close()
