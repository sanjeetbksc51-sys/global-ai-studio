"""Phase 5.1 Part 2: atomic quota reservation. Needs membership_block.py."""
import datetime as _dt
import logging
import uuid

import membership_block as mb

RESERVATION_TTL = 300  # seconds; must be LONGER than your Gemini timeout

_count_in_tx = None


class QuotaExceeded(Exception):
    pass


class ReservationExpired(Exception):
    pass


def configure_quota(connect, is_postgres, count_usage_in_tx):
    """count_usage_in_tx(cur, user_id, month_start, next_month) -> int
    Counts saved generations using the GIVEN cursor. It must not commit."""
    global _count_in_tx
    _count_in_tx = count_usage_in_tx
    mb.configure_membership(connect, is_postgres, _count_usage)


def _count_usage(user_id, start, end):
    with mb._membership_tx() as cur:
        return _count_in_tx(cur, user_id, start, end)


def init_quota_schema():
    """Creates only new tables. Existing data is not touched."""
    mb.init_membership_schema()
    with mb._membership_tx() as cur:
        # copy the user_id type that Part 1 took from users.id
        if mb._membership_cfg["pg"]:
            cur.execute(
                "SELECT format_type(atttypid, atttypmod) AS type FROM pg_attribute "
                "WHERE attrelid = to_regclass('subscriptions') AND attname = 'user_id'")
            id_type = mb._row(cur)["type"]
            big = "BIGINT"
        else:
            cur.execute("PRAGMA table_info(subscriptions)")
            id_type = next(r[2] for r in cur.fetchall() if r[1] == "user_id")
            big = "INTEGER"
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS quota_reservations (
                id TEXT PRIMARY KEY,
                user_id {id_type} NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                expires_at {big} NOT NULL
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_quota_reservations_user "
                    "ON quota_reservations (user_id, expires_at)")


def _lock_user(cur, user_id):
    """Short lock. PostgreSQL: this user's row. SQLite: database write lock."""
    if mb._membership_cfg["pg"]:
        # Must be the first statement of the transaction. Each later statement
        # then sees what the previous lock holder committed.
        cur.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        cur.execute("SELECT id FROM users WHERE id = %s FOR UPDATE", (user_id,))
    else:
        cur.execute("BEGIN IMMEDIATE")
        cur.execute("SELECT id FROM users WHERE id = ?", (user_id,))
    if cur.fetchone() is None:
        raise ValueError("user not found")


def _clock(cur, now):
    """One clock for all instances: PostgreSQL's. Read it AFTER the lock.
    now is only passed by tests."""
    if now is not None or not mb._membership_cfg["pg"]:
        return mb._now(now)
    cur.execute("SELECT EXTRACT(EPOCH FROM clock_timestamp()) AS t")
    return _dt.datetime.fromtimestamp(float(mb._row(cur)["t"]), _dt.timezone.utc)


def _membership(cur, user_id):
    cur.execute(mb._q("SELECT * FROM subscriptions WHERE user_id = ?"), (user_id,))
    return mb._row(cur)


def _limit(cur, user_id, now):
    pro = mb.is_pro(_membership(cur, user_id), now)
    return mb.plan_limit("pro" if pro else "free")


def summary(cur, user_id, month_start, next_month, now=None):
    """Plan and usage for display, using the caller's cursor."""
    record = _membership(cur, user_id)
    current = mb._now(now)
    pro = mb.is_pro(record, current)
    limit = mb.plan_limit("pro" if pro else "free")
    used = int(_count_in_tx(cur, user_id, month_start, next_month))
    status = record["status"] if record else "none"
    if record and not pro and status in ("active", "cancelled") \
            and record["expires_at"] <= mb._epoch(current):
        status = "expired"
    return {"plan": "pro" if pro else "free", "used": used, "limit": limit,
            "remaining": max(0, limit - used), "status": status,
            "expires_at": record["expires_at"] if pro else None}


def _taken(cur, user_id, now):
    """Saved generations this UTC month + unexpired reservations."""
    now = now.astimezone(_dt.timezone.utc)
    start = _dt.datetime(now.year, now.month, 1, tzinfo=_dt.timezone.utc)
    end = (start + _dt.timedelta(days=32)).replace(day=1)
    saved = int(_count_in_tx(cur, user_id, start, end))
    cur.execute(mb._q("SELECT COUNT(*) AS n FROM quota_reservations "
                      "WHERE user_id = ? AND expires_at > ?"),
                (user_id, mb._epoch(now)))
    return saved + int(mb._row(cur)["n"])


def reserve(user_id, now=None):
    mb._check_user_id(user_id)
    with mb._membership_tx() as cur:
        _lock_user(cur, user_id)
        current = _clock(cur, now)
        cur.execute(mb._q("DELETE FROM quota_reservations "
                          "WHERE user_id = ? AND expires_at <= ?"),
                    (user_id, mb._epoch(current)))
        if _taken(cur, user_id, current) >= _limit(cur, user_id, current):
            raise QuotaExceeded("monthly limit reached")
        rid = uuid.uuid4().hex
        cur.execute(mb._q("INSERT INTO quota_reservations (id, user_id, expires_at) "
                          "VALUES (?, ?, ?)"),
                    (rid, user_id, mb._epoch(current) + RESERVATION_TTL))
    return rid


def release(user_id, rid):
    with mb._membership_tx() as cur:
        cur.execute(mb._q("DELETE FROM quota_reservations WHERE id = ? AND user_id = ?"),
                    (rid, user_id))


def complete(user_id, rid, result, save_generation, now=None):
    """Saves the generation and removes the reservation in ONE transaction."""
    with mb._membership_tx() as cur:
        _lock_user(cur, user_id)
        current = _clock(cur, now)
        cur.execute(mb._q("SELECT expires_at FROM quota_reservations "
                          "WHERE id = ? AND user_id = ?"), (rid, user_id))
        row = mb._row(cur)
        if row is None:
            raise ReservationExpired("reservation not found")
        if (row["expires_at"] <= mb._epoch(current)
                and _taken(cur, user_id, current) >= _limit(cur, user_id, current)):
            raise ReservationExpired("reservation expired and limit is full")
        save_generation(cur, user_id, result)
        cur.execute(mb._q("DELETE FROM quota_reservations WHERE id = ?"), (rid,))


def run_with_quota(user_id, generate, save_generation):
    """generate() calls Gemini and must RAISE on any failure or empty answer.
    save_generation(cur, user_id, result) inserts history; it must not commit."""
    rid = reserve(user_id)  # transaction is closed when this returns
    try:
        result = generate()  # no database lock here
        complete(user_id, rid, result, save_generation)
    except BaseException:
        try:
            release(user_id, rid)
        except Exception:
            logging.exception("release failed; reservation will expire")
        raise
    return result
