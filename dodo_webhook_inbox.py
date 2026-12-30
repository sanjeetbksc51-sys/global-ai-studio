
"""Persistent, idempotent inbox for verified Dodo webhook deliveries.

Call store_and_enqueue only after dodo_webhooks.verify_webhook succeeds.
The inbox row and its background job are committed in one transaction.
"""

import json
import re
import time
from contextlib import contextmanager

import dodo_jobs


MAX_ID_LENGTH = 255
MAX_EVENT_TYPE_LENGTH = 120
JOB_KIND = "dodo_webhook_event"

_cfg = {}


class InboxError(Exception):
    """Raised when the inbox is not configured or receives invalid data."""


def configure(connect, is_postgres):
    """connect() returns a new DB-API connection with dict/name rows."""
    _cfg.update(
        connect=connect,
        pg=bool(is_postgres)
    )


@contextmanager
def transaction():
    if not _cfg:
        raise InboxError("inbox_not_configured")

    con = _cfg["connect"]()

    try:
        cur = con.cursor()

        if not _cfg["pg"]:
            cur.execute("BEGIN IMMEDIATE")

        yield cur
        con.commit()

    except BaseException:
        con.rollback()
        raise

    finally:
        con.close()


def _q(sql):
    return sql.replace("?", "%s") if _cfg["pg"] else sql


def init_schema():
    """Create only the inbox table; require the billing job schema first."""

    if not _cfg:
        raise InboxError("inbox_not_configured")

    pk = (
        "BIGSERIAL PRIMARY KEY"
        if _cfg["pg"]
        else "INTEGER PRIMARY KEY AUTOINCREMENT"
    )

    with transaction() as cur:

        if _cfg["pg"]:
            cur.execute(
                "SELECT to_regclass('dodo_job_health') AS found"
            )
            found = cur.fetchone()["found"]

        else:
            cur.execute(
                "SELECT 1 FROM sqlite_master "
                "WHERE type='table' AND name='dodo_job_health'"
            )
            found = cur.fetchone()

        if not found:
            raise InboxError("dodo_job_schema_missing")

        cur.execute(
            f"""
            CREATE TABLE IF NOT EXISTS dodo_webhook_inbox(
                id {pk},
                delivery_id TEXT NOT NULL UNIQUE,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL CHECK (
                    status IN (
                        'received',
                        'processing',
                        'processed',
                        'failed'
                    )
                ),
                received_at BIGINT NOT NULL,
                processed_at BIGINT,
                last_error TEXT
            )
            """
        )

        cur.execute(
            """
            CREATE INDEX IF NOT EXISTS dodo_webhook_inbox_status
            ON dodo_webhook_inbox(status, received_at)
            """
        )


def store_and_enqueue(delivery_id, event, now=None):
    """Store a verified event and enqueue its job atomically.

    Returns True for a new delivery.
    Returns False when the delivery ID already exists.

    IMPORTANT:
    Verify the Dodo signature before calling this function.
    """

    if not isinstance(delivery_id, str):
        raise InboxError("invalid_delivery_id")

    delivery_id = delivery_id.strip()

    if not delivery_id or len(delivery_id) > MAX_ID_LENGTH:
        raise InboxError("invalid_delivery_id")

    if not isinstance(event, dict):
        raise InboxError("invalid_event")

    event_type = event.get("type")

    if (
        not isinstance(event_type, str)
        or not re.fullmatch(
            r"[a-zA-Z0-9_.-]{1,120}",
            event_type
        )
    ):
        raise InboxError("invalid_event_type")

    if not isinstance(event.get("data"), dict):
        raise InboxError("invalid_event_data")

    try:
        payload_json = json.dumps(
            event,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False
        )

    except (TypeError, ValueError):
        raise InboxError("invalid_event_payload")

    received_at = int(
        time.time() if now is None else now
    )

    with transaction() as cur:

        cur.execute(
            _q(
                """
                INSERT INTO dodo_webhook_inbox
                    (
                        delivery_id,
                        event_type,
                        payload_json,
                        status,
                        received_at
                    )
                VALUES (?, ?, ?, 'received', ?)
                ON CONFLICT (delivery_id) DO NOTHING
                """
            ),
            (
                delivery_id,
                event_type,
                payload_json,
                received_at
            )
        )

        if cur.rowcount == 0:
            return False

        # Event and background job share one transaction.
        dodo_jobs.enqueue(
            cur,
            JOB_KIND,
            "dodo-webhook:" + delivery_id,
            delivery_id,
            now=received_at
        )

    return True


def get_event(cur, delivery_id):
    """Load a stored event using a caller-owned cursor."""

    cur.execute(
        _q(
            """
            SELECT
                delivery_id,
                event_type,
                payload_json,
                status,
                received_at
            FROM dodo_webhook_inbox
            WHERE delivery_id = ?
            """
        ),
        (delivery_id,)
    )

    row = cur.fetchone()

    if row is None:
        return None

    result = dict(row)

    result["event"] = json.loads(
        result.pop("payload_json")
    )

    return result


def update_status(
    cur,
    delivery_id,
    status,
    now=None,
    error_code=None
):
    """Update inbox state inside the worker's transaction."""

    if status not in (
        "processing",
        "processed",
        "failed"
    ):
        raise InboxError("invalid_inbox_status")

    if (
        error_code is not None
        and not re.fullmatch(
            r"[a-z0-9_]{1,40}",
            error_code
        )
    ):
        raise InboxError("invalid_error_code")

    processed_at = (
        int(time.time() if now is None else now)
        if status == "processed"
        else None
    )

    cur.execute(
        _q(
            """
            UPDATE dodo_webhook_inbox
            SET
                status = ?,
                processed_at = COALESCE(?, processed_at),
                last_error = ?
            WHERE delivery_id = ?
            """
        ),
        (
            status,
            processed_at,
            error_code,
            delivery_id
        )
    )

    return cur.rowcount == 1
