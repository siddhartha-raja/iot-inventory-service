from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import engine.app as engine
import psms.app as psms


PROTECTED_ROUTES = [
    ("GET", "/status", {}),
    ("POST", "/submit", {
        "json": {
            "order_id": "auth-1",
            "customer_id": "C-1001",
            "iccid": "89148000000000000101",
        }
    }),
    ("GET", "/orders", {}),
    ("GET", "/orders/auth-1", {}),
    ("GET", "/operations/dashboard", {}),
    ("POST", "/control/advance-health", {}),
    ("POST", "/control/reset", {}),
]

PROTECTED_PSMS_ROUTES = [
    ("POST", "/work/notify", {
        "json": {
            "order_id": "psms-auth-1",
            "customer_id": "nokia",
            "iccid": "89148000000000000101",
        }
    }),
    ("GET", "/operations/dashboard", {}),
    ("POST", "/control/reset", {}),
]


@pytest.mark.parametrize(("method", "path", "request_kwargs"), PROTECTED_ROUTES)
def test_protected_engine_routes_reject_missing_bearer_token(
    monkeypatch, method, path, request_kwargs
):
    monkeypatch.setenv("RESILIENCE_API_TOKEN", "operator-test-token")
    client = TestClient(engine.app)

    response = client.request(method, path, **request_kwargs)

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"


def test_protected_engine_route_rejects_invalid_bearer_token(monkeypatch):
    monkeypatch.setenv("RESILIENCE_API_TOKEN", "operator-test-token")
    client = TestClient(engine.app)

    response = client.get(
        "/status", headers={"Authorization": "Bearer wrong-token"}
    )

    assert response.status_code == 401


@pytest.mark.parametrize(
    ("method", "path", "request_kwargs"), PROTECTED_PSMS_ROUTES
)
def test_protected_psms_routes_reject_missing_bearer_token(
    monkeypatch, method, path, request_kwargs
):
    monkeypatch.setenv("RESILIENCE_API_TOKEN", "operator-test-token")
    client = TestClient(psms.app)

    response = client.request(method, path, **request_kwargs)

    assert response.status_code == 401


def test_operator_token_can_read_orders(monkeypatch):
    monkeypatch.setenv("RESILIENCE_API_TOKEN", "operator-test-token")
    monkeypatch.setattr(
        engine.store,
        "list_orders",
        lambda limit: [{"order_id": "protected-1", "iccid": "89148"}],
    )
    client = TestClient(engine.app)

    response = client.get(
        "/orders", headers={"Authorization": "Bearer operator-test-token"}
    )

    assert response.status_code == 200
    assert response.json() == [{"order_id": "protected-1", "iccid": "89148"}]


def test_customer_token_cannot_submit_for_another_customer(monkeypatch):
    monkeypatch.delenv("RESILIENCE_API_TOKEN", raising=False)
    monkeypatch.setenv("RESILIENCE_SUBMIT_TOKEN", "customer-test-token")
    monkeypatch.setenv("RESILIENCE_SUBMIT_CUSTOMER_ID", "nokia")
    monkeypatch.setattr(
        engine.store,
        "submit",
        lambda *_args, **_kwargs: pytest.fail("unauthorized submission reached storage"),
    )
    client = TestClient(engine.app)

    response = client.post(
        "/submit",
        headers={"Authorization": "Bearer customer-test-token"},
        json={
            "order_id": "customer-mismatch",
            "customer_id": "ericsson",
            "iccid": "89148000000000000101",
        },
    )

    assert response.status_code == 403


def test_customer_token_cannot_submit_through_psms_for_another_customer(
    monkeypatch,
):
    monkeypatch.delenv("RESILIENCE_API_TOKEN", raising=False)
    monkeypatch.setenv("RESILIENCE_SUBMIT_TOKEN", "customer-test-token")
    monkeypatch.setenv("RESILIENCE_SUBMIT_CUSTOMER_ID", "nokia")
    monkeypatch.setattr(
        psms.store,
        "notify",
        lambda *_args, **_kwargs: pytest.fail(
            "unauthorized PSMS submission reached storage"
        ),
    )
    client = TestClient(psms.app)

    response = client.post(
        "/work/notify",
        headers={"Authorization": "Bearer customer-test-token"},
        json={
            "order_id": "psms-customer-mismatch",
            "customer_id": "ericsson",
            "iccid": "89148000000000000101",
        },
    )

    assert response.status_code == 403


def test_customer_token_uses_authenticated_customer_for_priority(monkeypatch):
    monkeypatch.delenv("RESILIENCE_API_TOKEN", raising=False)
    monkeypatch.setenv("RESILIENCE_SUBMIT_TOKEN", "customer-test-token")
    monkeypatch.setenv("RESILIENCE_SUBMIT_CUSTOMER_ID", "nokia")
    captured = {}

    def submit(*args):
        captured["args"] = args
        return {
            "order_id": args[0],
            "customer_id": args[1],
            "status": "THROTTLED",
            "traffic_class": args[4],
        }, False

    monkeypatch.setattr(engine.store, "submit", submit)
    client = TestClient(engine.app)

    response = client.post(
        "/submit",
        headers={"Authorization": "Bearer customer-test-token"},
        json={
            "order_id": "customer-authorized",
            "customer_id": "NOKIA",
            "iccid": "89148000000000000101",
        },
    )

    assert response.status_code == 202
    assert captured["args"][4] == "PRIORITY"
    assert response.json()["order"]["traffic_class"] == "PRIORITY"


def test_operator_token_authorizes_reset(monkeypatch):
    monkeypatch.setenv("RESILIENCE_API_TOKEN", "operator-test-token")
    reset_calls = []
    monkeypatch.setattr(engine.store, "reset", lambda: reset_calls.append("store"))
    monkeypatch.setattr(engine.queue, "reset", lambda: reset_calls.append("queue"))
    client = TestClient(engine.app)

    response = client.post(
        "/control/reset",
        headers={"Authorization": "Bearer operator-test-token"},
    )

    assert response.status_code == 200
    assert reset_calls == ["store", "queue"]
