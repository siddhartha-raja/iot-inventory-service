from __future__ import annotations

from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool


def serialize(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    result = dict(record)
    for field in (
        "lease_expires_at",
        "next_attempt_at",
        "accepted_at",
        "updated_at",
        "dispatched_at",
    ):
        if result.get(field):
            result[field] = result[field].isoformat()
    return result


class PrioritySchedulerStore:
    def __init__(
        self,
        database_url: str,
        queue_capacity: int,
        lease_seconds: float,
    ) -> None:
        if queue_capacity < 1 or lease_seconds <= 0:
            raise ValueError("Queue capacity and lease duration must be positive")
        self.queue_capacity = queue_capacity
        self.lease_seconds = lease_seconds
        self.pool = ConnectionPool(
            conninfo=database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=False,
        )

    def open(self) -> None:
        self.pool.open(wait=True)
        schema = Path(__file__).with_name("schema.sql").read_text()
        with self.pool.connection() as connection:
            connection.execute(schema)

    def close(self) -> None:
        self.pool.close()

    def notify(
        self,
        order_id: str,
        customer_id: str,
        iccid: str,
        workflow: str,
        traffic_class: str,
        priority_rank: int,
        throttle_exempt: bool,
        reason: str,
    ) -> tuple[dict[str, Any], bool]:
        with self.pool.connection() as connection:
            with connection.transaction():
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext('psms-notify'))"
                    )
                    cursor.execute(
                        "SELECT * FROM psms_work WHERE order_id = %s", (order_id,)
                    )
                    existing = cursor.fetchone()
                    if existing:
                        return serialize(existing), True
                    cursor.execute(
                        """
                        SELECT count(*)::int AS pending
                        FROM psms_work
                        WHERE status IN ('PENDING', 'DISPATCHING', 'RETRY_WAIT')
                        """
                    )
                    pending = int(cursor.fetchone()["pending"])
                    status = "BLOCKED" if traffic_class == "BLOCKED" else "PENDING"
                    failure_reason = reason if status == "BLOCKED" else None
                    if status == "PENDING" and pending >= self.queue_capacity:
                        raise QueueFullError(
                            "PSMS durable queue capacity exceeded"
                        )
                    cursor.execute(
                        """
                        INSERT INTO psms_work (
                            order_id, customer_id, iccid, workflow, traffic_class,
                            priority_rank, throttle_exempt, status, failure_reason
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING *
                        """,
                        (
                            order_id,
                            customer_id,
                            iccid,
                            workflow,
                            traffic_class,
                            priority_rank,
                            throttle_exempt,
                            status,
                            failure_reason,
                        ),
                    )
                    return serialize(cursor.fetchone()), False

    def claim(self, owner: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                """
                WITH selected AS (
                    SELECT sequence_number
                    FROM psms_work
                    WHERE (
                            status IN ('PENDING', 'RETRY_WAIT')
                            OR (
                                status = 'DISPATCHING'
                                AND lease_expires_at IS NOT NULL
                                AND lease_expires_at < CURRENT_TIMESTAMP
                            )
                          )
                      AND next_attempt_at <= CURRENT_TIMESTAMP
                      AND (
                            status = 'DISPATCHING'
                            OR lease_expires_at IS NULL
                            OR lease_expires_at < CURRENT_TIMESTAMP
                          )
                    ORDER BY priority_rank, accepted_at, sequence_number
                    LIMIT 1
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE psms_work AS work
                SET status = 'DISPATCHING',
                    attempts = attempts + 1,
                    lease_owner = %s,
                    lease_expires_at = CURRENT_TIMESTAMP
                        + (%s * INTERVAL '1 second'),
                    updated_at = CURRENT_TIMESTAMP
                FROM selected
                WHERE work.sequence_number = selected.sequence_number
                RETURNING work.*
                """,
                (owner, self.lease_seconds),
            )
            return serialize(cursor.fetchone())

    def complete(
        self, order_id: str, owner: str, response: dict[str, Any]
    ) -> bool:
        with self.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE psms_work
                SET status = 'DISPATCHED',
                    target_response = %s,
                    failure_reason = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    dispatched_at = CURRENT_TIMESTAMP,
                    updated_at = CURRENT_TIMESTAMP
                WHERE order_id = %s AND lease_owner = %s AND status = 'DISPATCHING'
                  AND lease_expires_at > CURRENT_TIMESTAMP
                """,
                (Jsonb(response), order_id, owner),
            )
            return cursor.rowcount == 1

    def retry(
        self,
        order_id: str,
        owner: str,
        reason: str,
        delay_seconds: float,
    ) -> bool:
        with self.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE psms_work
                SET status = 'RETRY_WAIT',
                    failure_reason = %s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    next_attempt_at = CURRENT_TIMESTAMP
                        + (%s * INTERVAL '1 second'),
                    updated_at = CURRENT_TIMESTAMP
                WHERE order_id = %s AND lease_owner = %s AND status = 'DISPATCHING'
                  AND lease_expires_at > CURRENT_TIMESTAMP
                """,
                (reason[:1000], delay_seconds, order_id, owner),
            )
            return cursor.rowcount == 1

    def block(self, order_id: str, owner: str, reason: str) -> bool:
        with self.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE psms_work
                SET status = 'BLOCKED',
                    traffic_class = 'BLOCKED',
                    failure_reason = %s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE order_id = %s AND lease_owner = %s AND status = 'DISPATCHING'
                  AND lease_expires_at > CURRENT_TIMESTAMP
                """,
                (reason[:1000], order_id, owner),
            )
            return cursor.rowcount == 1

    def snapshot(self, limit: int = 100) -> dict[str, Any]:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                "SELECT status, count(*)::int AS count FROM psms_work GROUP BY status"
            )
            counts = {row["status"]: row["count"] for row in cursor.fetchall()}
            cursor.execute(
                """
                SELECT *
                FROM psms_work
                ORDER BY sequence_number DESC
                LIMIT %s
                """,
                (limit,),
            )
            recent = [serialize(row) for row in cursor.fetchall()]
            return {
                "counts": counts,
                "pending": counts.get("PENDING", 0)
                + counts.get("RETRY_WAIT", 0)
                + counts.get("DISPATCHING", 0),
                "dispatched": counts.get("DISPATCHED", 0),
                "blocked": counts.get("BLOCKED", 0),
                "recent": recent,
                "capacity": self.queue_capacity,
            }

    def reset(self) -> None:
        with self.pool.connection() as connection:
            connection.execute("TRUNCATE psms_work")


class QueueFullError(RuntimeError):
    pass
