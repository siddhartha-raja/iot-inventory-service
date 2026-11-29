from __future__ import annotations

import math
import threading
import time
from pathlib import Path
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool
from redis import Redis
from redis.exceptions import ResponseError


def serialize_record(record: dict[str, Any] | None) -> dict[str, Any] | None:
    if record is None:
        return None
    value = dict(record)
    for field in ("accepted_at", "updated_at", "completed_at", "lease_expires_at"):
        if value.get(field) is not None:
            value[field] = value[field].isoformat()
    value.pop("sequence_number", None)
    return value


class PostgresOrderStore:
    def __init__(
        self,
        database_url: str,
        queue_capacity: int,
        lease_seconds: float,
        priority_queue_capacity: int = 1000,
    ) -> None:
        if (
            queue_capacity < 1
            or lease_seconds <= 0
            or priority_queue_capacity < 1
            or priority_queue_capacity >= queue_capacity
        ):
            raise ValueError(
                "Queue capacity and lease duration must be positive, and "
                "PRIORITY_QUEUE_CAPACITY must be smaller than QUEUE_CAPACITY"
            )
        self.queue_capacity = queue_capacity
        self.priority_queue_capacity = priority_queue_capacity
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

    def submit(
        self,
        order_id: str,
        customer_id: str,
        iccid: str,
        workflow: str = "SIM_ACTIVATION",
        traffic_class: str = "STANDARD",
        priority_rank: int = 10,
        throttle_exempt: bool = False,
        scheduling_source: str = "DIRECT",
    ) -> tuple[dict[str, Any], bool]:
        with self.pool.connection() as connection:
            with connection.transaction():
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        "SELECT pg_advisory_xact_lock(hashtext('resilience-submit'))"
                    )
                    cursor.execute(
                        """
                        SELECT *
                        FROM resilience_orders
                        WHERE order_id = %s
                        FOR UPDATE
                        """,
                        (order_id,),
                    )
                    existing = cursor.fetchone()
                    if existing and existing["status"] != "REJECTED":
                        return serialize_record(existing), True

                    effective_traffic_class = (
                        existing["traffic_class"] if existing else traffic_class
                    )
                    cursor.execute(
                        """
                        SELECT count(*) AS queued
                        FROM resilience_orders
                        WHERE status IN ('THROTTLED', 'RETRY_WAIT', 'PROCESSING')
                          AND traffic_class = %s
                        """,
                        (effective_traffic_class,),
                    )
                    queued = int(cursor.fetchone()["queued"])
                    lane_capacity = (
                        self.priority_queue_capacity
                        if effective_traffic_class == "PRIORITY"
                        else self.queue_capacity - self.priority_queue_capacity
                    )
                    status = "THROTTLED" if queued < lane_capacity else "REJECTED"
                    duplicate = existing is not None
                    if duplicate and status == "REJECTED":
                        return serialize_record(existing), True

                    reason = (
                        None
                        if status == "THROTTLED"
                        else "Durable queue capacity exceeded; retry with the same order ID"
                    )
                    if duplicate:
                        cursor.execute(
                            """
                            UPDATE resilience_orders
                            SET status = 'THROTTLED',
                                failure_reason = NULL,
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                updated_at = CURRENT_TIMESTAMP
                            WHERE order_id = %s
                              AND status = 'REJECTED'
                            RETURNING *
                            """,
                            (order_id,),
                        )
                    else:
                        cursor.execute(
                            """
                            INSERT INTO resilience_orders (
                                order_id, customer_id, iccid, workflow, status,
                                failure_reason, traffic_class, priority_rank,
                                throttle_exempt, scheduling_source
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            RETURNING *
                            """,
                            (
                                order_id,
                                customer_id,
                                iccid,
                                workflow,
                                status,
                                reason,
                                traffic_class,
                                priority_rank,
                                throttle_exempt,
                                scheduling_source,
                            ),
                        )
                    record = cursor.fetchone()
                    if status == "THROTTLED":
                        cursor.execute(
                            """
                            INSERT INTO resilience_outbox (order_id)
                            VALUES (%s)
                            ON CONFLICT (order_id) DO UPDATE
                            SET published_at = NULL,
                                redis_message_id = NULL,
                                lease_owner = NULL,
                                lease_expires_at = NULL,
                                next_attempt_at = CURRENT_TIMESTAMP,
                                publish_attempts = 0,
                                updated_at = CURRENT_TIMESTAMP
                            """,
                            (order_id,),
                        )
                    return serialize_record(record), duplicate

    def get(self, order_id: str) -> dict[str, Any] | None:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                "SELECT * FROM resilience_orders WHERE order_id = %s", (order_id,)
            )
            return serialize_record(cursor.fetchone())

    def list_orders(self, limit: int = 500) -> list[dict[str, Any]]:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                """
                SELECT * FROM resilience_orders
                ORDER BY sequence_number DESC
                LIMIT %s
                """,
                (limit,),
            )
            return [serialize_record(row) for row in cursor.fetchall()]

    def operations_snapshot(self, recent_limit: int = 250) -> dict[str, Any]:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                """
                SELECT status, count(*)::int AS count
                FROM resilience_orders
                GROUP BY status
                """
            )
            counts = {row["status"]: int(row["count"]) for row in cursor.fetchall()}
            cursor.execute(
                """
                SELECT *
                FROM resilience_orders
                ORDER BY sequence_number DESC
                LIMIT %s
                """,
                (recent_limit,),
            )
            recent = [serialize_record(row) for row in cursor.fetchall()]
            return {"counts": counts, "recent": recent}

    def claim_outbox(self, owner: str, limit: int = 50) -> list[dict[str, Any]]:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                """
                WITH selected AS (
                    SELECT sequence_number
                    FROM resilience_outbox
                    WHERE published_at IS NULL
                      AND next_attempt_at <= CURRENT_TIMESTAMP
                      AND (lease_expires_at IS NULL OR lease_expires_at < CURRENT_TIMESTAMP)
                    ORDER BY sequence_number
                    LIMIT %s
                    FOR UPDATE SKIP LOCKED
                )
                UPDATE resilience_outbox AS outbox
                SET lease_owner = %s,
                    lease_expires_at = CURRENT_TIMESTAMP
                        + (%s * INTERVAL '1 second'),
                    publish_attempts = publish_attempts + 1,
                    updated_at = CURRENT_TIMESTAMP
                FROM selected
                WHERE outbox.sequence_number = selected.sequence_number
                RETURNING outbox.sequence_number, outbox.order_id, outbox.publish_attempts
                """,
                (limit, owner, self.lease_seconds),
            )
            events = cursor.fetchall()
            if events:
                cursor.execute(
                    """
                    SELECT order_id, traffic_class
                    FROM resilience_orders
                    WHERE order_id = ANY(%s)
                    """,
                    ([event["order_id"] for event in events],),
                )
                lanes = {
                    row["order_id"]: row["traffic_class"] for row in cursor.fetchall()
                }
                for event in events:
                    event["traffic_class"] = lanes[event["order_id"]]
            return events

    def mark_published(
        self, sequence_number: int, owner: str, message_id: str
    ) -> bool:
        with self.pool.connection() as connection:
            cursor = connection.execute(
                """
                UPDATE resilience_outbox
                SET published_at = CURRENT_TIMESTAMP,
                    redis_message_id = %s,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP
                WHERE sequence_number = %s
                  AND lease_owner = %s
                  AND lease_expires_at > CURRENT_TIMESTAMP
                  AND published_at IS NULL
                """,
                (message_id, sequence_number, owner),
            )
            return cursor.rowcount == 1

    def release_outbox(
        self, sequence_number: int, owner: str, retry_seconds: float = 0.25
    ) -> bool:
        with self.pool.connection() as connection:
            cursor = connection.execute(
                """
                UPDATE resilience_outbox
                SET lease_owner = NULL,
                    lease_expires_at = NULL,
                    next_attempt_at = CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                    updated_at = CURRENT_TIMESTAMP
                WHERE sequence_number = %s
                  AND lease_owner = %s
                  AND lease_expires_at > CURRENT_TIMESTAMP
                  AND published_at IS NULL
                """,
                (retry_seconds, sequence_number, owner),
            )
            return cursor.rowcount == 1

    def claim_order(
        self, order_id: str, owner: str
    ) -> tuple[str, dict[str, Any] | None]:
        with self.pool.connection() as connection:
            with connection.transaction():
                with connection.cursor(row_factory=dict_row) as cursor:
                    cursor.execute(
                        "SELECT * FROM resilience_orders WHERE order_id = %s FOR UPDATE",
                        (order_id,),
                    )
                    row = cursor.fetchone()
                    if row is None:
                        return "missing", None
                    cursor.execute("SELECT clock_timestamp() AS now")
                    now = cursor.fetchone()["now"]
                    if row["status"] == "COMPLETED":
                        return "completed", serialize_record(row)
                    if row["status"] == "PROCESSING" and row["lease_expires_at"]:
                        if row["lease_expires_at"] > now:
                            return "owned", serialize_record(row)
                    if row["status"] not in {"THROTTLED", "RETRY_WAIT", "PROCESSING"}:
                        return "terminal", serialize_record(row)
                    if row["status"] == "RETRY_WAIT":
                        cursor.execute(
                            """
                            SELECT next_attempt_at
                            FROM resilience_outbox
                            WHERE order_id = %s
                            """,
                            (order_id,),
                        )
                        outbox = cursor.fetchone()
                        if (
                            outbox is None
                            or outbox["next_attempt_at"] > now
                        ):
                            return "deferred", serialize_record(row)
                    cursor.execute(
                        """
                        UPDATE resilience_orders
                        SET status = 'PROCESSING',
                            attempts = attempts + 1,
                            lease_owner = %s,
                            lease_expires_at = %s
                                + (%s * INTERVAL '1 second'),
                            failure_reason = NULL,
                            updated_at = %s
                        WHERE order_id = %s
                        RETURNING *
                        """,
                        (owner, now, self.lease_seconds, now, order_id),
                    )
                    return "claimed", serialize_record(cursor.fetchone())

    def complete(self, order_id: str, owner: str, result: dict[str, Any]) -> bool:
        with self.pool.connection() as connection, connection.cursor() as cursor:
            cursor.execute(
                """
                UPDATE resilience_orders
                SET status = 'COMPLETED',
                    result = %s,
                    failure_reason = NULL,
                    lease_owner = NULL,
                    lease_expires_at = NULL,
                    updated_at = CURRENT_TIMESTAMP,
                    completed_at = CURRENT_TIMESTAMP
                WHERE order_id = %s AND lease_owner = %s AND status = 'PROCESSING'
                  AND lease_expires_at > CURRENT_TIMESTAMP
                """,
                (Jsonb(result), order_id, owner),
            )
            return cursor.rowcount == 1

    def retry(
        self, order_id: str, owner: str, reason: str, delay_seconds: float
    ) -> bool:
        with self.pool.connection() as connection:
            with connection.transaction():
                with connection.cursor() as cursor:
                    cursor.execute(
                        """
                        UPDATE resilience_orders
                        SET status = 'RETRY_WAIT',
                            failure_reason = %s,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE order_id = %s AND lease_owner = %s AND status = 'PROCESSING'
                          AND lease_expires_at > CURRENT_TIMESTAMP
                        """,
                        (reason[:1000], order_id, owner),
                    )
                    if cursor.rowcount != 1:
                        return False
                    cursor.execute(
                        """
                        INSERT INTO resilience_outbox (
                            order_id, next_attempt_at, published_at
                        ) VALUES (
                            %s,
                            CURRENT_TIMESTAMP + (%s * INTERVAL '1 second'),
                            NULL
                        )
                        ON CONFLICT (order_id) DO UPDATE
                        SET published_at = NULL,
                            redis_message_id = NULL,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            next_attempt_at = EXCLUDED.next_attempt_at,
                            publish_attempts = 0,
                            updated_at = CURRENT_TIMESTAMP
                        """,
                        (order_id, delay_seconds),
                    )
                    return True

    def snapshot(self) -> dict[str, int]:
        with self.pool.connection() as connection, connection.cursor(
            row_factory=dict_row
        ) as cursor:
            cursor.execute(
                """
                SELECT status, count(*)::int AS count
                FROM resilience_orders
                GROUP BY status
                """
            )
            counts = {row["status"].lower(): row["count"] for row in cursor.fetchall()}
            cursor.execute(
                """
                SELECT count(*)::int AS unpublished
                FROM resilience_outbox
                WHERE published_at IS NULL
                """
            )
            return {
                "pending": counts.get("throttled", 0) + counts.get("retry_wait", 0),
                "processing": counts.get("processing", 0),
                "completed": counts.get("completed", 0),
                "rejected": counts.get("rejected", 0),
                "unpublished": cursor.fetchone()["unpublished"],
                "capacity": self.queue_capacity,
                "standard_capacity": (
                    self.queue_capacity - self.priority_queue_capacity
                ),
                "priority_capacity": self.priority_queue_capacity,
            }

    def reset(self) -> None:
        with self.pool.connection() as connection:
            connection.execute("TRUNCATE resilience_outbox, resilience_orders")


class RedisWorkQueue:
    RATE_LIMIT_SCRIPT = """
    redis.call('ZREMRANGEBYSCORE', KEYS[1], 0, ARGV[1])
    local current = redis.call('ZCARD', KEYS[1])
    if current < tonumber(ARGV[2]) then
        redis.call('ZADD', KEYS[1], ARGV[3], ARGV[4])
        redis.call('PEXPIRE', KEYS[1], 1200)
        return 1
    end
    return 0
    """

    def __init__(
        self, redis_url: str, stream: str, group: str, reclaim_idle_ms: int
    ) -> None:
        self.client = Redis.from_url(
            redis_url,
            decode_responses=True,
            socket_connect_timeout=2,
            socket_timeout=5,
        )
        self.stream = stream
        self.group = group
        self.reclaim_idle_ms = reclaim_idle_ms
        self.reclaim_cursors: dict[tuple[str, str], str] = {}
        self.reclaim_cursor_lock = threading.Lock()

    def open(self) -> None:
        self.client.ping()
        for stream in (self.stream, self.lane_stream("PRIORITY")):
            try:
                self.client.xgroup_create(stream, self.group, id="0", mkstream=True)
            except ResponseError as exc:
                if "BUSYGROUP" not in str(exc):
                    raise

    def close(self) -> None:
        self.client.close()

    def lane_stream(self, lane: str) -> str:
        return f"{self.stream}:priority" if lane == "PRIORITY" else self.stream

    def publish(self, order_id: str, lane: str = "STANDARD") -> str:
        return str(self.client.xadd(self.lane_stream(lane), {"order_id": order_id}))

    def read(
        self, owner: str, lane: str = "STANDARD"
    ) -> tuple[str, str] | None:
        stream = self.lane_stream(lane)
        cursor_key = (owner, lane)
        with self.reclaim_cursor_lock:
            start_id = self.reclaim_cursors.get(cursor_key, "0-0")
        result = self.client.xautoclaim(
            stream,
            self.group,
            owner,
            min_idle_time=self.reclaim_idle_ms,
            start_id=start_id,
            count=1,
        )
        next_id = str(result[0])
        with self.reclaim_cursor_lock:
            if next_id == "0-0":
                self.reclaim_cursors.pop(cursor_key, None)
            else:
                self.reclaim_cursors[cursor_key] = next_id
        if result[1]:
            message_id, fields = result[1][0]
            return str(message_id), str(fields["order_id"])
        messages = self.client.xreadgroup(
            self.group, owner, {stream: ">"}, count=1, block=100
        )
        if messages:
            message_id, fields = messages[0][1][0]
            return str(message_id), str(fields["order_id"])
        return None

    def acknowledge(self, message_id: str, lane: str = "STANDARD") -> None:
        stream = self.lane_stream(lane)
        with self.client.pipeline(transaction=True) as transaction:
            transaction.xack(stream, self.group, message_id)
            transaction.xdel(stream, message_id)
            transaction.execute()

    def acquire_rate(self, tps: int, marker: str, lane: str = "STANDARD") -> bool:
        if tps <= 0:
            return False
        now_ms = time.time_ns() // 1_000_000
        return bool(
            self.client.eval(
                self.RATE_LIMIT_SCRIPT,
                1,
                f"resilience:rate-window:{lane.lower()}",
                now_ms - 1000,
                math.floor(tps),
                now_ms,
                marker,
            )
        )

    def snapshot(self) -> dict[str, int]:
        standard_pending = self.client.xpending(self.stream, self.group)
        priority_stream = self.lane_stream("PRIORITY")
        priority_pending = self.client.xpending(priority_stream, self.group)
        return {
            "stream_length": int(
                self.client.xlen(self.stream) + self.client.xlen(priority_stream)
            ),
            "redis_pending": int(
                standard_pending["pending"] + priority_pending["pending"]
            ),
            "priority_stream_length": int(self.client.xlen(priority_stream)),
        }

    def has_messages(self, lane: str = "STANDARD") -> bool:
        return bool(self.client.xlen(self.lane_stream(lane)))

    def reset(self) -> None:
        priority_stream = self.lane_stream("PRIORITY")
        self.client.delete(
            self.stream,
            priority_stream,
            "resilience:rate-window:standard",
            "resilience:rate-window:priority",
        )
        for stream in (self.stream, priority_stream):
            self.client.xgroup_create(stream, self.group, id="0", mkstream=True)
        with self.reclaim_cursor_lock:
            self.reclaim_cursors.clear()
