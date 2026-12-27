# ===== MEMBERSHIP CORE (Phase 5.1, Part 1) - paste into server.py =====
import os
import re
from contextlib import contextmanager
import datetime as _dt

def plan_limit(plan):
    if plan == "pro":
        return int(os.environ.get("PRO_MONTHLY_LIMIT", "100"))
    return int(os.environ.get("FREE_MONTHLY_LIMIT", "10"))


def is_pro(record, now):
    """The one rule that decides Pro. record may be None."""
    return bool(record and record["plan"] == "pro"
                and record["status"] in ("active", "cancelled")
                and record["starts_at"] <= _epoch(now) < record["expires_at"])

_membership_cfg = {}


def configure_membership(connect, is_postgres, count_usage):
    """connect(): returns a NEW DB-API connection (we commit and close it).
    is_postgres: True or False.
    count_usage(user_id, month_start, next_month): your existing monthly count.
    Both dates are timezone-aware UTC datetimes."""
    _membership_cfg.update(connect=connect, pg=bool(is_postgres), count=count_usage)


@contextmanager
def _membership_tx():
    conn = _membership_cfg["connect"]()
    try:
        cur = conn.cursor()
        if not _membership_cfg["pg"]:
            cur.execute("PRAGMA foreign_keys = ON")
        yield cur
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _q(sql):
    return sql.replace("?", "%s") if _membership_cfg["pg"] else sql


def _row(cur):
    row = cur.fetchone()
    if row is None:
        return None
    if hasattr(row, "keys"):  # dict-style rows and sqlite3.Row
        return {k: row[k] for k in row.keys()}
    return dict(zip([c[0] for c in cur.description], row))


def _check_user_id(user_id):
    ok_int = isinstance(user_id, int) and not isinstance(user_id, bool) and user_id > 0
    ok_str = isinstance(user_id, str) and user_id.strip() != ""
    if not (ok_int or ok_str or type(user_id).__name__ == "UUID"):
        raise ValueError("invalid user_id")


def _epoch(value):
    if not isinstance(value, _dt.datetime) or value.utcoffset() is None:
        raise ValueError("dates must be timezone-aware datetimes")
    return int(value.timestamp())


def _now(now=None):
    return now or _dt.datetime.now(_dt.timezone.utc)


def init_membership_schema():
    """Creates the new table only. Call AFTER the users table exists."""
    pg = _membership_cfg["pg"]
    with _membership_tx() as cur:
        if pg:
            cur.execute(
                "SELECT format_type(atttypid, atttypmod) AS type FROM pg_attribute "
                "WHERE attrelid = to_regclass('users') AND attname = 'id' "
                "AND NOT attisdropped")
            found = _row(cur)
            id_type = found["type"] if found else ""
        else:
            cur.execute("PRAGMA table_info(users)")
            names = [c[0] for c in cur.description]
            cols = [dict(zip(names, tuple(r))) for r in cur.fetchall()]
            id_type = next((c["type"] for c in cols if c["name"] == "id"), "")
        if not re.fullmatch(r"(?i)(integer|int|bigint|uuid|text|(character varying|varchar)(\(\d+\))?)", id_type):
            raise RuntimeError("users.id missing or unsupported type: %r" % id_type)
        pk = "BIGSERIAL PRIMARY KEY" if pg else "INTEGER PRIMARY KEY AUTOINCREMENT"
        big = "BIGINT" if pg else "INTEGER"
        cur.execute(f"""
            CREATE TABLE IF NOT EXISTS subscriptions (
                id {pk},
                user_id {id_type} NOT NULL UNIQUE REFERENCES users(id) ON DELETE CASCADE,
                plan TEXT NOT NULL CHECK (plan IN ('free', 'pro')),
                status TEXT NOT NULL
                    CHECK (status IN ('active', 'cancelled', 'expired', 'revoked')),
                starts_at {big} NOT NULL,
                expires_at {big} NOT NULL,
                created_at {big} NOT NULL,
                updated_at {big} NOT NULL,
                CHECK (expires_at > starts_at)
            )""")
        cur.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_expires_at "
                    "ON subscriptions (expires_at)")


def get_membership(user_id):
    """Stored record as a dict, or None (= Free). Times are UTC epoch seconds."""
    _check_user_id(user_id)
    with _membership_tx() as cur:
        cur.execute(_q("SELECT * FROM subscriptions WHERE user_id = ?"), (user_id,))
        return _row(cur)


def get_user_plan(user_id, now=None):
    return "pro" if is_pro(get_membership(user_id), _now(now)) else "free"


def get_user_quota(user_id, now=None):
    """For display. NOT an atomic reservation (that is Part 2)."""
    current = _now(now)
    _epoch(current)
    current = current.astimezone(_dt.timezone.utc)
    start = _dt.datetime(current.year, current.month, 1, tzinfo=_dt.timezone.utc)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    end = _dt.datetime(year, month, 1, tzinfo=_dt.timezone.utc)
    plan = get_user_plan(user_id, current)
    limit = plan_limit(plan)
    used = int(_membership_cfg["count"](user_id, start, end))
    return {"plan": plan, "limit": limit, "used": used,
            "remaining": max(0, limit - used), "resets_at": end.isoformat()}


def activate_pro_membership(user_id, starts_at, expires_at):
    """TRUSTED SERVER CODE ONLY. Never connect this to any HTTP route."""
    _check_user_id(user_id)
    start, end, now = _epoch(starts_at), _epoch(expires_at), _epoch(_now())
    if end <= start or end <= now:
        raise ValueError("expires_at must be after starts_at and in the future")
    if start > now and get_user_plan(user_id) == "pro":
        raise ValueError("a future start would interrupt the current Pro period")
    with _membership_tx() as cur:
        cur.execute(_q("SELECT 1 AS found FROM users WHERE id = ?"), (user_id,))
        if _row(cur) is None:
            raise ValueError("user not found")
        cur.execute(_q("""
            INSERT INTO subscriptions
                (user_id, plan, status, starts_at, expires_at, created_at, updated_at)
            VALUES (?, 'pro', 'active', ?, ?, ?, ?)
            ON CONFLICT (user_id) DO UPDATE SET
                plan = excluded.plan, status = excluded.status,
                starts_at = excluded.starts_at, expires_at = excluded.expires_at,
                updated_at = excluded.updated_at
        """), (user_id, start, end, now, now))


def _set_status(user_id, status, allowed_from):
    _check_user_id(user_id)
    marks = ", ".join("?" for _ in allowed_from)
    with _membership_tx() as cur:
        cur.execute(_q("UPDATE subscriptions SET status = ?, updated_at = ? "
                       f"WHERE user_id = ? AND status IN ({marks})"),
                    (status, _epoch(_now()), user_id, *allowed_from))
        return cur.rowcount == 1


def cancel_membership(user_id):
    """Stays Pro until expires_at."""
    return _set_status(user_id, "cancelled", ("active",))


def expire_membership(user_id):
    """Free immediately."""
    return _set_status(user_id, "expired", ("active", "cancelled"))


def revoke_membership(user_id):
    """Free immediately (refund or abuse)."""
    return _set_status(user_id, "revoked", ("active", "cancelled", "expired"))

# ===== END MEMBERSHIP CORE =====
