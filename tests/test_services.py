from __future__ import annotations

import importlib

from fastapi.testclient import TestClient

from activation.app import app as activation_app
from inventory.app import app as inventory_app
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


def test_order_replay_returns_completed_result_without_downstream_calls(monkeypatch):
    order_module = importlib.import_module("order.app")
    completed = {
        "order_id": "replay-1",
        "customer_id": "C-1001",
        "iccid": "89148000000000000101",
        "status": "COMPLETED",
    }
    order_module.orders.clear()
    order_module.orders["replay-1"] = dict(completed)
    monkeypatch.setattr(
        order_module,
        "post_checked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("downstream call on completed replay")
        ),
    )

    client = TestClient(order_app)
    response = client.post(
        "/orders",
        json={
            "order_id": "replay-1",
            "customer_id": "C-1001",
            "iccid": "89148000000000000101",
        },
    )

    assert response.status_code == 200
    assert response.json() == completed


def test_repeated_reservation_does_not_downgrade_completed_order():
    order_module = importlib.import_module("order.app")
    order_module.orders.clear()
    order_module.orders["monotonic-1"] = {
        "order_id": "monotonic-1",
        "status": "COMPLETED",
    }

    client = TestClient(order_app)
    response = client.post(
        "/orders/monotonic-1/reserve-confirmed",
        json={"status": "RESERVED"},
    )

    assert response.status_code == 200
    assert response.json()["status"] == "COMPLETED"


def test_activation_replay_returns_completed_result_without_adding_stuck(
    monkeypatch,
):
    activation_module = importlib.import_module("activation.app")
    completed = {
        "order_id": "activation-replay-1",
        "iccid": "89148000000000000101",
        "status": "ACTIVATED",
    }
    activation_module.completed.clear()
    activation_module.stuck.clear()
    activation_module.completed["activation-replay-1"] = dict(completed)
    monkeypatch.setattr(
        activation_module,
        "post_checked",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("downstream call on completed replay")
        ),
    )

    client = TestClient(activation_app)
    response = client.post(
        "/activate",
        json={
            "order_id": "activation-replay-1",
            "iccid": "89148000000000000101",
        },
    )

    assert response.status_code == 200
    assert response.json() == completed
    assert activation_module.stuck == {}


def test_inventory_rejects_conflicting_iccid(monkeypatch):
    inventory_module = importlib.import_module("inventory.app")
    inventory_module.reservations.clear()
    inventory_module.reservations["iccid-conflict"] = {
        "order_id": "iccid-conflict",
        "iccid": "iccid-a",
        "state": "RESERVED",
    }

    async def no_delay():
        return None

    monkeypatch.setattr(inventory_module.profile, "apply", no_delay)
    client = TestClient(inventory_app)

    reserve = client.post(
        "/reserve",
        json={"order_id": "iccid-conflict", "iccid": "iccid-b"},
    )
    commit = client.post(
        "/commit",
        json={"order_id": "iccid-conflict", "iccid": "iccid-b"},
    )

    assert reserve.status_code == 409
    assert commit.status_code == 409
    assert inventory_module.reservations["iccid-conflict"]["iccid"] == "iccid-a"
    assert inventory_module.reservations["iccid-conflict"]["state"] == "RESERVED"
