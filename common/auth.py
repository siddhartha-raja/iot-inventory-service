from __future__ import annotations

import hmac
import os
from dataclasses import dataclass

from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer


bearer_scheme = HTTPBearer(auto_error=False)


@dataclass(frozen=True)
class Principal:
    subject: str
    role: str
    customer_id: str | None = None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


def authenticate_principal(
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
) -> Principal:
    operator_token = os.getenv("RESILIENCE_API_TOKEN")
    submit_token = os.getenv("RESILIENCE_SUBMIT_TOKEN")
    if not operator_token and not submit_token:
        raise HTTPException(
            status_code=503,
            detail="Authentication is not configured",
        )
    if credentials is None or credentials.scheme.casefold() != "bearer":
        raise _unauthorized("A valid bearer token is required")

    presented = credentials.credentials
    if operator_token and hmac.compare_digest(presented, operator_token):
        return Principal(subject="lab-operator", role="operator")
    if submit_token and hmac.compare_digest(presented, submit_token):
        customer_id = os.getenv("RESILIENCE_SUBMIT_CUSTOMER_ID", "").strip()
        if not customer_id:
            raise HTTPException(
                status_code=503,
                detail="Submitter authentication is not configured with a customer ID",
            )
        return Principal(
            subject=f"customer:{customer_id}",
            role="customer",
            customer_id=customer_id,
        )
    raise _unauthorized("Invalid bearer token")


def require_operator(
    principal: Principal = Depends(authenticate_principal),
) -> Principal:
    if principal.role != "operator":
        raise HTTPException(status_code=403, detail="Operator access is required")
    return principal


def authorize_customer(principal: Principal, customer_id: str) -> None:
    if principal.role == "operator":
        return
    if not principal.customer_id or (
        principal.customer_id.strip().casefold() != customer_id.strip().casefold()
    ):
        raise HTTPException(
            status_code=403,
            detail="Caller is not authorized for this customer",
        )
