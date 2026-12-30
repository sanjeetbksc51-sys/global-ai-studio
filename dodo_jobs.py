"""Persistent job worker for Dodo billing. Disabled unless explicitly enabled.

Jobs live in the database. A scheduler calls POST /internal/jobs/run, which
runs one bounded batch. Delivery is at-least-once: handlers must be idempotent.

A handler is  handler(job) -> None | apply(cur).  It does its network work
outside any transaction and raises on any failure. If it returns a function,
that function's database changes commit together with "job done", and only
while this worker still holds the lease.
"""
import hmac
import json
import logging
import os
import re
import time
import urllib.request
import uuid
from contextlib import contextmanager

SCHEMA_VERSION = 2
LEASE_SECONDS = 300        # longer than any handler's network timeouts
BATCH_LIMIT = 10
TIME_BUDGET = 20           # seconds; no new job starts after this
RETRY_DELAYS = (0, 300, 1800)   # after failures 1, 2, 3
RETRY_DAILY = 86400             # after every later failure
ALERT_AFTER = 3
ALERT_LEASE = 60
MIN_SECRET = 32

HANDLERS = {}  # kind -> handler. Empty until the billing handlers are added.

_cfg = {}


class JobError(Exception):
    """Raise with a short code such as 'provider_timeout'. No personal data."""

    def __init__(self, code):
        super().__init__(code)
        self.code = code


class SchemaMismatch(Exception):
    """The dodo_* tables are not the version this code understands."""


class _LeaseLost(Exception):
    pass


def enabled():
    """Test Mode only for now. Anything else keeps the worker off."""
    return (os.environ.get("DODO_WORKER_ENABLED", "") == "true"
            and os.environ.get("DODO_PAYMENTS_ENVIRONMENT", "") == "test_mode"
            and len(os.environ.get("CRON_SECRET", "")) >= MIN_SECRET)


def authorized(header):
    secret = os.environ.get("CRON_SECRET", "")
    if len(secret) < MIN_SECRET:
        return False
    return hmac.compare_digest((header or "").encode("utf-8"),
                               f"Bearer {secret}".encode("utf-8"))


def configure(connect, is_postgres):
    """connect() returns a NEW DB-API connection with name-addressable rows."""
    _cfg.update(connect=connect, pg=bool(is_postgres))


@contextmanager
def transaction(check=True):
    """check=True refuses to touch tables of an unsupported schema version."""
    con = _cfg["connect"]()
    try:
        cur = con.cursor()
        if not _cfg["pg"]:
            cur.execute("BEGIN IMMEDIATE")
        if check:
            _require_version(cur)
        yield cur
        con.commit()
    except BaseException:
        con.rollback()
        raise
    finally:
        con.close()


def _q(sql):
    return sql.replace("?", "%s") if _cfg["pg"] else sql


def _table_exists(cur, name):
    if _cfg["pg"]:
        cur.execute("SELECT to_regclass(%s) AS found", (name,))
        return cur.fetchone()["found"] is not None
    cur.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                (name,))
    return cur.fetchone() is not None


def _require_version(cur):
    # Look for the table first: querying a missing one raises a raw database
    # error (and aborts the transaction on PostgreSQL).
    if not _table_exists(cur, "dodo_job_health"):
        raise SchemaMismatch("dodo_job_health table is missing")
    cur.execute("SELECT schema_version FROM dodo_job_health WHERE id = 1")
    row = cur.fetchone()
    if row is None:
        raise SchemaMismatch("schema version record is missing")
    if row["schema_version"] != SCHEMA_VERSION:
        raise SchemaMismatch("unsupported dodo_jobs schema version")
    if not _table_exists(cur, "dodo_jobs"):
        raise SchemaMismatch("dodo_jobs table is missing")


def init_schema():
    """Additive and safe to run again. Creates only dodo_* objects."""
    pk = ("BIGSERIAL PRIMARY KEY" if _cfg["pg"]
          else "INTEGER PRIMARY KEY AUTOINCREMENT")
    statements = (
        f"""CREATE TABLE IF NOT EXISTS dodo_jobs(
            id {pk},
            kind TEXT NOT NULL,
            dedupe_key TEXT NOT NULL,
            ref TEXT NOT NULL,
            status TEXT NOT NULL CHECK (status IN ('pending','running','done')),
            run_at BIGINT NOT NULL,
            failures INTEGER NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0,
            rerun INTEGER NOT NULL DEFAULT 0,
            lease_token TEXT,
            lease_until BIGINT,
            last_error TEXT,
            alert_state TEXT CHECK (alert_state IN ('due','sending','sent')),
            alert_token TEXT,
            alert_lease_until BIGINT,
            created_at BIGINT NOT NULL,
            updated_at BIGINT NOT NULL)""",
        # One unfinished job per key.
        """CREATE UNIQUE INDEX IF NOT EXISTS dodo_jobs_open
            ON dodo_jobs(dedupe_key) WHERE status <> 'done'""",
        """CREATE INDEX IF NOT EXISTS dodo_jobs_due
            ON dodo_jobs(status, run_at)""",
        """CREATE TABLE IF NOT EXISTS dodo_job_health(
            id INTEGER PRIMARY KEY CHECK (id = 1),
            schema_version INTEGER NOT NULL,
            last_started BIGINT,
            last_finished BIGINT)""",
    )
    with transaction(check=False) as cur:
        if _cfg["pg"]:
            # Two instances starting together must not race on CREATE.
            cur.execute("SELECT pg_advisory_xact_lock(724002601)")
        # Look before creating: existing tables of another or unknown
        # version are left exactly as they are.
        if _table_exists(cur, "dodo_job_health"):
            _require_version(cur)
        elif _table_exists(cur, "dodo_jobs"):
            raise SchemaMismatch("dodo_jobs has no version record")
        for statement in statements:
            cur.execute(statement)
        cur.execute(_q("INSERT INTO dodo_job_health(id, schema_version) "
                       "VALUES (1, ?) ON CONFLICT (id) DO NOTHING"),
                    (SCHEMA_VERSION,))


def enqueue(cur, kind, dedupe_key, ref, now=None):
    """Uses the caller's cursor, so an event and its job commit together.
    ref is an opaque provider ID, never personal or payment data."""
    now = int(time.time() if now is None else now)
    _require_version(cur)
    # A repeat that arrives while the job is running asks for one more run,
    # because the running handler may already have read older provider state.
    cur.execute(_q("""
        INSERT INTO dodo_jobs
            (kind, dedupe_key, ref, status, run_at, created_at, updated_at)
        VALUES (?, ?, ?, 'pending', ?, ?, ?)
        ON CONFLICT (dedupe_key) WHERE status <> 'done' DO UPDATE SET
            rerun = CASE WHEN dodo_jobs.status = 'running' THEN 1
                         ELSE dodo_jobs.rerun END"""),
        (kind, dedupe_key, ref, now, now, now))


def _record_failure(cur, row, code, now):
    """row must already be locked by the caller's transaction."""
    failures = row["failures"] + 1
    delay = (RETRY_DELAYS[failures - 1]
             if failures <= len(RETRY_DELAYS) else RETRY_DAILY)
    alert = "due" if failures == ALERT_AFTER else None
    cur.execute(_q("""
        UPDATE dodo_jobs SET status = 'pending', failures = ?, run_at = ?,
            last_error = ?, lease_token = NULL, lease_until = NULL, rerun = 0,
            alert_state = COALESCE(alert_state, ?), updated_at = ?
        WHERE id = ?"""),
        (failures, now + delay, code, alert, now, row["id"]))


def _owned(cur, job, clock):
    """Lock the job and return (row, now) only while this lease is valid.
    The time is read after the lock, so waiting for it cannot hide expiry."""
    lock = " FOR UPDATE" if _cfg["pg"] else ""
    cur.execute(_q("SELECT id, failures, rerun, lease_until FROM dodo_jobs "
                   "WHERE id = ? AND status = 'running' "
                   "AND lease_token = ?" + lock),
                (job["id"], job["lease_token"]))
    row = cur.fetchone()
    now = clock()
    if row is None or row["lease_until"] <= now:
        raise _LeaseLost()
    return row, now


def recover_expired(now):
    """A worker that died mid-job counts as one failure."""
    lock = " FOR UPDATE SKIP LOCKED" if _cfg["pg"] else ""
    with transaction() as cur:
        cur.execute(_q("SELECT id, failures FROM dodo_jobs "
                       "WHERE status = 'running' AND lease_until <= ?" + lock),
                    (now,))
        rows = cur.fetchall()
        for row in rows:
            _record_failure(cur, row, "lease_expired", now)
    return len(rows)


def claim(kinds, now):
    """Atomically lease the oldest due job, or return None."""
    if not kinds:
        return None
    marks = ",".join("?" for _ in kinds)
    lock = " FOR UPDATE SKIP LOCKED" if _cfg["pg"] else ""
    with transaction() as cur:
        cur.execute(_q(
            f"SELECT * FROM dodo_jobs WHERE status = 'pending' AND run_at <= ? "
            f"AND kind IN ({marks}) ORDER BY run_at, id LIMIT 1{lock}"),
            (now, *kinds))
        row = cur.fetchone()
        if row is None:
            return None
        job = {k: row[k] for k in row.keys()}
        job["lease_token"] = uuid.uuid4().hex
        cur.execute(_q(
            "UPDATE dodo_jobs SET status = 'running', attempts = attempts + 1, "
            "rerun = 0, lease_token = ?, lease_until = ?, updated_at = ? "
            "WHERE id = ?"),
            (job["lease_token"], now + LEASE_SECONDS, now, job["id"]))
    return job


def _complete(job, apply, clock):
    with transaction() as cur:
        row, now = _owned(cur, job, clock)
        if apply is not None:
            apply(cur)
        status = "pending" if row["rerun"] else "done"
        cur.execute(_q("""
            UPDATE dodo_jobs SET status = ?, run_at = ?, failures = 0,
                rerun = 0, last_error = NULL, lease_token = NULL,
                lease_until = NULL, alert_state = NULL, alert_token = NULL,
                alert_lease_until = NULL, updated_at = ?
            WHERE id = ?"""), (status, now, now, job["id"]))


def _error_code(exc):
    if isinstance(exc, JobError) and re.fullmatch(r"[a-z0-9_]{1,40}", exc.code):
        return exc.code
    return re.sub(r"[^A-Za-z0-9_]", "", type(exc).__name__)[:40]


def _run_one(job, handler, clock):
    try:
        try:
            apply = handler(dict(job))
            _complete(job, apply, clock)
            return "succeeded"
        except (_LeaseLost, SchemaMismatch):
            raise
        except Exception as exc:  # one bad job must not stop the others
            code = _error_code(exc)
            logging.warning("job %s failed: %s", job["id"], code)
            with transaction() as cur:
                row, now = _owned(cur, job, clock)
                _record_failure(cur, row, code, now)
            return "failed"
    except _LeaseLost:
        # A stale worker writes nothing; recovery or the new owner decides.
        logging.warning("job %s lost its lease", job["id"])
        return "lost"


def send_slack(text):
    url = os.environ.get("SLACK_WEBHOOK_URL", "")
    if not url.startswith("https://hooks.slack.com/"):
        raise JobError("slack_not_configured")
    request = urllib.request.Request(
        url, data=json.dumps({"text": text}).encode(),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5):
        pass


def send_alerts(notify, clock, limit=5):
    """One alert per failure streak. Unsent alerts are tried again later."""
    sent = 0
    for _ in range(limit):
        with transaction() as cur:
            now = clock()
            lock = " FOR UPDATE SKIP LOCKED" if _cfg["pg"] else ""
            cur.execute(_q(
                "SELECT id, kind, attempts, last_error FROM dodo_jobs "
                "WHERE alert_state = 'due' OR (alert_state = 'sending' "
                "AND alert_lease_until <= ?) ORDER BY id LIMIT 1" + lock), (now,))
            row = cur.fetchone()
            if row is None:
                break
            token = uuid.uuid4().hex
            cur.execute(_q(
                "UPDATE dodo_jobs SET alert_state = 'sending', "
                "alert_token = ?, alert_lease_until = ? WHERE id = ?"),
                (token, now + ALERT_LEASE, row["id"]))
        try:
            notify(f"Billing job {row['id']} ({row['kind']}) needs attention: "
                   f"{row['last_error']}, attempts {row['attempts']}.")
        except Exception as exc:
            logging.warning("alert not sent: %s", _error_code(exc))
            break  # stays 'sending'; retried after the short alert lease
        # Only a worker whose alert lease is still valid may close it.
        with transaction() as cur:
            lock = " FOR UPDATE" if _cfg["pg"] else ""
            cur.execute(_q(
                "SELECT alert_lease_until FROM dodo_jobs WHERE id = ? "
                "AND alert_state = 'sending' AND alert_token = ?" + lock),
                (row["id"], token))
            held = cur.fetchone()
            # Time is read after the lock, so waiting cannot hide expiry.
            owned = held is not None and held["alert_lease_until"] > clock()
            if owned:
                cur.execute(_q("UPDATE dodo_jobs SET alert_state = 'sent' "
                               "WHERE id = ?"), (row["id"],))
        if not owned:
            logging.warning("alert for job %s lost its lease", row["id"])
            break  # a later run sends it again
        sent += 1
    return sent


def run_batch(handlers=None, limit=BATCH_LIMIT, budget=TIME_BUDGET,
              notify=send_slack, clock=None):
    handlers = HANDLERS if handlers is None else handlers
    clock = clock or (lambda: int(time.time()))
    started = time.monotonic()
    result = {"recovered": 0, "succeeded": 0, "failed": 0, "lost": 0,
              "alerts": 0}
    with transaction() as cur:
        cur.execute(_q("UPDATE dodo_job_health SET last_started = ? "
                       "WHERE id = 1"), (clock(),))
    result["recovered"] = recover_expired(clock())
    for _ in range(limit):
        if time.monotonic() - started >= budget:
            break
        job = claim(sorted(handlers), clock())
        if job is None:
            break
        result[_run_one(job, handlers[job["kind"]], clock)] += 1
    result["alerts"] = send_alerts(notify, clock)
    with transaction() as cur:
        cur.execute(_q("UPDATE dodo_job_health SET last_finished = ? "
                       "WHERE id = 1"), (clock(),))
    return result
