"""Real PostgreSQL integration tests for Phase 5.1 (membership and quota).

Needs APP_ENV=test and TEST_POSTGRES_URL pointing to a disposable LOCAL
database whose name contains "test". A missing or unsafe setting FAILS the
tests; nothing is skipped. DATABASE_URL from the machine is never used.
Each test creates its own schema and drops only that schema.
Only Gemini is replaced with a local function. The database is real.
"""
import datetime as dt
import http.cookiejar
import json
import os
import re
import subprocess
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import ThreadingHTTPServer
from unittest import mock
from urllib.parse import urlsplit

import psycopg
from psycopg.rows import dict_row

import membership_block as mb
import quota
from csrf_testing import csrf_headers
import server

UTC = dt.timezone.utc
DAY = dt.timedelta(days=1)

# A separate Python process, like a second Render instance.
CHILD = """
import sys, psycopg
from psycopg.rows import dict_row
import quota, server

url, schema, uid = sys.argv[1], sys.argv[2], int(sys.argv[3])

def connect():
    return psycopg.connect(
        url, row_factory=dict_row, connect_timeout=10,
        options=f"-c search_path={schema} -c lock_timeout=15s")

quota.configure_quota(connect, True, server.count_generations)
print("ready", flush=True)
sys.stdin.readline()
try:
    quota.reserve(uid)
    print("ok", flush=True)
except quota.QuotaExceeded:
    print("full", flush=True)
"""

STUDIOS = [
    ("/api/generate", {"platform": "LinkedIn", "tone": "Friendly",
                       "locale": "en-US", "topic": "Handmade soap"}),
    ("/api/content", {"tool": "titles", "topic": "Handmade soap",
                      "tone": "Friendly", "language": "en-US"}),
    ("/api/seo", {"tool": "keywords", "topic": "Handmade soap",
                  "country": "India", "language": "en-US"}),
]
SEO_TEXT = "\n".join(
    f"## {s}\nSample text." for s in server.SEO_TOOLS["keywords"][3].split("|"))


def safe_url():
    """Return the test URL, or raise before anything connects."""
    url = os.environ.get("TEST_POSTGRES_URL", "").strip()
    if os.environ.get("APP_ENV") != "test":
        raise RuntimeError("Set APP_ENV=test")
    if not url:
        raise RuntimeError("TEST_POSTGRES_URL is missing")
    parts = urlsplit(url)
    if (parts.scheme not in ("postgres", "postgresql")
            or parts.hostname not in ("localhost", "127.0.0.1")
            or parts.query
            or not re.search(r"(^|[_-])test($|[_-])", parts.path[1:])):
        raise RuntimeError("Refusing: need a local database named like app_test")
    return url


class PostgresCase(unittest.TestCase):
    def setUp(self):
        self.url = safe_url()
        self.schema = "p51_" + uuid.uuid4().hex
        with psycopg.connect(self.url, autocommit=True) as con:
            con.execute(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.drop_schema)

        env = mock.patch.dict(os.environ, {
            "DATABASE_URL": self.url,
            "FREE_MONTHLY_LIMIT": "10", "PRO_MONTHLY_LIMIT": "100",
            "COOKIE_SECURE": "0", "RENDER": ""})
        env.start()
        self.addCleanup(env.stop)

        # The real server.db(), limited to this test's schema.
        patch = mock.patch.object(
            server, "db",
            lambda: server.DatabaseConnection(self.connect(), True))
        patch.start()
        self.addCleanup(patch.stop)

        server.init_db()
        self.a = self.new_user("a@example.com")
        self.b = self.new_user("b@example.com")
        self.now = dt.datetime.now(UTC)

    def connect(self):
        return psycopg.connect(
            self.url, row_factory=dict_row, connect_timeout=10,
            application_name=self.schema,
            options=f"-c search_path={self.schema} -c lock_timeout=15s")

    def drop_schema(self):
        with psycopg.connect(self.url, autocommit=True) as con:
            con.execute(f"DROP SCHEMA {self.schema} CASCADE")

    def query(self, sql, params=()):
        with self.connect() as con:
            cur = con.execute(sql, params)
            return cur.fetchall() if cur.description else []

    def new_user(self, email):
        return self.query(
            "INSERT INTO users(email,salt,pw_hash,created) "
            "VALUES(%s,%s,%s,%s) RETURNING id",
            (email, b"s", b"h", 0))[0]["id"]

    def add_history(self, uid, n):
        for _ in range(n):
            self.query(
                "INSERT INTO generations(user_id,output,created) "
                "VALUES(%s,'x',%s)", (uid, int(self.now.timestamp())))

    def saved(self, uid):
        return self.query("SELECT COUNT(*) AS n FROM generations "
                          "WHERE user_id=%s", (uid,))[0]["n"]

    def pending(self, uid):
        return self.query("SELECT COUNT(*) AS n FROM quota_reservations "
                          "WHERE user_id=%s", (uid,))[0]["n"]

    def pro(self, uid):
        mb.activate_pro_membership(uid, self.now - DAY, self.now + 30 * DAY)

    def save(self, cur, uid, result):
        server.save_generation(
            cur, uid, ("LinkedIn", "Friendly", "en-US", "t", "", result))

    def generate_once(self, uid):
        quota.run_with_quota(uid, lambda: "ok", self.save)

    def parallel_reserve(self, uid, n):
        gate, ok, full, errors = threading.Barrier(n), [], [], []

        def worker():
            try:
                gate.wait(timeout=30)
                ok.append(quota.reserve(uid))
            except quota.QuotaExceeded:
                full.append(1)
            except Exception as exc:
                errors.append(repr(exc))

        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        self.assertEqual(errors, [])
        return len(ok), len(full)


class SchemaAndPlanTests(PostgresCase):
    def test_server_is_postgresql_16(self):
        version = self.query("SHOW server_version_num")[0]["server_version_num"]
        self.assertEqual(int(version) // 10000, 16)

    def test_repeated_initialization_keeps_data(self):
        self.pro(self.a)
        self.generate_once(self.a)
        server.init_db()
        server.init_db()
        tables = {r["table_name"] for r in self.query(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema=%s", (self.schema,))}
        self.assertLessEqual(
            {"users", "generations", "subscriptions", "quota_reservations"},
            tables)
        self.assertEqual(self.saved(self.a), 1)
        self.assertEqual(mb.get_user_plan(self.a), "pro")

    def test_user_id_type_matches_users(self):
        rows = self.query(
            "SELECT table_name, data_type FROM information_schema.columns "
            "WHERE table_schema=%s AND column_name='user_id' "
            "AND table_name IN ('subscriptions','quota_reservations')",
            (self.schema,))
        self.assertEqual(sorted(r["data_type"] for r in rows),
                         ["bigint", "bigint"])

    def test_free_limit_is_10(self):
        for _ in range(10):
            self.generate_once(self.a)
        with self.assertRaises(quota.QuotaExceeded):
            quota.reserve(self.a)
        self.assertEqual((self.saved(self.a), self.pending(self.a)), (10, 0))

    def test_pro_limit_is_100(self):
        self.pro(self.a)
        self.add_history(self.a, 99)
        self.generate_once(self.a)
        with self.assertRaises(quota.QuotaExceeded):
            quota.reserve(self.a)
        self.assertEqual(self.saved(self.a), 100)

    def test_cancelled_stays_pro_until_expiry(self):
        self.pro(self.a)
        self.assertTrue(mb.cancel_membership(self.a))
        self.assertEqual(mb.get_user_plan(self.a), "pro")
        self.assertEqual(mb.get_user_plan(self.a, self.now + 31 * DAY), "free")
        self.add_history(self.a, 10)
        quota.reserve(self.a)

    def test_expired_and_revoked_are_free(self):
        self.add_history(self.a, 40)
        for end in (mb.expire_membership, mb.revoke_membership):
            self.pro(self.a)
            self.assertTrue(end(self.a))
            self.assertEqual(mb.get_user_plan(self.a), "free")
            self.assertEqual(mb.get_user_quota(self.a)["remaining"], 0)
            with self.assertRaises(quota.QuotaExceeded):
                quota.reserve(self.a)


class ConcurrencyTests(PostgresCase):
    def test_simultaneous_requests_stop_at_limit(self):
        self.assertEqual(self.parallel_reserve(self.a, 20), (10, 10))
        self.assertEqual(self.pending(self.a), 10)

    def test_last_free_slot_only_one_wins(self):
        self.add_history(self.a, 9)
        for _ in range(10):  # repeat to exercise different timings
            self.assertEqual(self.parallel_reserve(self.a, 2), (1, 1))
            self.query("DELETE FROM quota_reservations")

    def test_last_pro_slot_only_one_wins(self):
        self.pro(self.a)
        self.add_history(self.a, 99)
        self.assertEqual(self.parallel_reserve(self.a, 2), (1, 1))

    def race_processes(self, uid, n):
        here = os.path.dirname(os.path.abspath(__file__))
        children = [subprocess.Popen(
            [sys.executable, "-c", CHILD, self.url, self.schema, str(uid)],
            cwd=here, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            for _ in range(n)]
        try:
            for child in children:
                self.assertEqual(child.stdout.readline().strip(), "ready")
            for child in children:  # start them together
                child.stdin.write("go\n")
                child.stdin.flush()
            results = [c.communicate(timeout=60)[0].strip() for c in children]
        finally:
            for child in children:
                if child.poll() is None:
                    child.kill()
                    child.wait()
                child.stdin.close()
                child.stdout.close()
        return sorted(results)

    def test_separate_processes_share_last_slot(self):
        self.add_history(self.a, 9)
        self.assertEqual(
            self.race_processes(self.a, 4), ["full", "full", "full", "ok"])
        self.assertEqual(self.pending(self.a), 1)

    def test_safe_when_default_isolation_is_repeatable_read(self):
        plain = self.connect

        def strict():
            con = plain()
            con.execute("SET default_transaction_isolation = 'repeatable read'")
            con.commit()
            return con

        with mock.patch.object(self, "connect", strict):
            self.assertEqual(self.parallel_reserve(self.a, 20), (10, 10))

    def test_reservation_uses_database_clock(self):
        wrong = dt.datetime.now(UTC) + dt.timedelta(hours=2)
        with mock.patch.object(mb, "_now", lambda now=None: now or wrong):
            quota.reserve(self.a)
        left = self.query(
            "SELECT expires_at - EXTRACT(EPOCH FROM now()) AS s "
            "FROM quota_reservations")[0]["s"]
        self.assertLessEqual(float(left), quota.RESERVATION_TTL + 5)
        self.assertGreater(float(left), quota.RESERVATION_TTL - 60)

    def test_row_lock_blocks_same_user_only(self):
        done = threading.Event()
        errors = []

        def reserve_a():
            try:
                quota.reserve(self.a)
            except Exception as exc:
                errors.append(repr(exc))
            done.set()

        holder = self.connect()
        try:
            holder.execute(
                "SELECT id FROM users WHERE id=%s FOR UPDATE", (self.a,))
            thread = threading.Thread(target=reserve_a)
            thread.start()
            quota.reserve(self.b)  # another user is not blocked
            waiting = False
            for _ in range(100):
                waiting = bool(self.query(
                    "SELECT 1 FROM pg_stat_activity "
                    "WHERE application_name=%s AND wait_event_type='Lock'",
                    (self.schema,)))
                if waiting:
                    break
                done.wait(0.05)
            self.assertTrue(waiting, "reserve() did not wait on the row lock")
            self.assertFalse(done.is_set())
            holder.commit()
        finally:
            holder.close()
        thread.join(timeout=30)
        self.assertTrue(done.is_set())
        self.assertEqual(errors, [])
        self.assertEqual(self.pending(self.a), 1)

    def test_no_lock_while_generating(self):
        def generate():
            with self.connect() as con:  # raises at once if the row is locked
                con.execute("SELECT id FROM users WHERE id=%s "
                            "FOR UPDATE NOWAIT", (self.a,))
            self.assertEqual(self.pending(self.a), 1)  # already committed
            return "ok"

        quota.run_with_quota(self.a, generate, self.save)
        self.assertEqual(self.saved(self.a), 1)


class TransactionTests(PostgresCase):
    def test_gemini_failure_releases(self):
        def fail():
            raise server.AIError("boom")

        with self.assertRaises(server.AIError):
            quota.run_with_quota(self.a, fail, self.save)
        self.assertEqual((self.saved(self.a), self.pending(self.a)), (0, 0))

    def test_save_failure_rolls_back_history(self):
        def bad_save(cur, uid, result):
            self.save(cur, uid, result)
            cur.execute("INSERT INTO generations(user_id) VALUES(%s)", (uid,))

        with self.assertRaises(psycopg.errors.NotNullViolation):
            quota.run_with_quota(self.a, lambda: "ok", bad_save)
        self.assertEqual((self.saved(self.a), self.pending(self.a)), (0, 0))

    def test_save_and_delete_are_atomic(self):
        seen = []

        def watching_save(cur, uid, result):
            self.save(cur, uid, result)
            # A second connection must not see the half-finished change.
            seen.append((self.saved(uid), self.pending(uid)))

        quota.run_with_quota(self.a, lambda: "ok", watching_save)
        self.assertEqual(seen, [(0, 1)])
        self.assertEqual((self.saved(self.a), self.pending(self.a)), (1, 0))

    def old_time(self):
        return self.now - dt.timedelta(seconds=quota.RESERVATION_TTL + 5)

    def test_expired_reservation_rejected_when_full(self):
        self.add_history(self.a, 9)
        old = quota.reserve(self.a, self.old_time())
        quota.reserve(self.a)  # the expired one no longer counts
        with self.assertRaises(quota.ReservationExpired):
            quota.complete(self.a, old, "late", self.save)
        self.assertEqual(self.saved(self.a), 9)

    def test_expired_reservation_accepted_when_room(self):
        old = quota.reserve(self.a, self.old_time())
        quota.complete(self.a, old, "late", self.save)
        self.assertEqual((self.saved(self.a), self.pending(self.a)), (1, 0))

    def test_users_do_not_affect_each_other(self):
        ids = [quota.reserve(self.a) for _ in range(10)]
        rid_b = quota.reserve(self.b)
        with self.assertRaises(quota.ReservationExpired):
            quota.complete(self.b, ids[0], "x", self.save)
        quota.release(self.b, ids[0])
        self.assertEqual((self.pending(self.a), self.pending(self.b)), (10, 1))
        quota.complete(self.b, rid_b, "x", self.save)
        self.assertEqual((self.saved(self.a), self.saved(self.b)), (0, 1))


class StudioHTTPTests(PostgresCase):
    """server.py handlers on real PostgreSQL."""

    def setUp(self):
        super().setUp()
        server.RATE.clear()
        app = ThreadingHTTPServer(("127.0.0.1", 0), server.H)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        self.base = "http://127.0.0.1:%d" % app.server_address[1]
        self.client = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        status, body = self.call("/api/register", {
            "email": "http@example.com", "password": "long-password-1",
            "agree": True})
        self.assertEqual(status, 201, body)
        self.uid = self.query("SELECT id FROM users WHERE email=%s",
                              ("http@example.com",))[0]["id"]

    def call(self, path, data=None):
        req = urllib.request.Request(
            self.base + path,
            None if data is None else json.dumps(data).encode(),
            {"Content-Type": "application/json"})
        if data is not None:
            for name, value in csrf_headers(
                    self.base, opener=self.client).items():
                req.add_header(name, value)
        try:
            with self.client.open(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def test_success_saves_history_for_all_studios(self):
        idle = []

        def fake_ai(system, user, require_complete=False):
            time.sleep(0.3)  # let the previous request close its connection
            idle.extend(self.query(
                "SELECT 1 FROM pg_stat_activity WHERE application_name=%s "
                "AND state='idle in transaction'", (self.schema,)))
            return SEO_TEXT

        with mock.patch.object(server, "call_ai", fake_ai):
            for path, data in STUDIOS:
                status, body = self.call(path, data)
                self.assertEqual(status, 200, (path, body))
        self.assertEqual(idle, [], "a transaction stayed open during Gemini")
        self.assertEqual(
            (self.saved(self.uid), self.pending(self.uid)), (3, 0))
        status, me = self.call("/api/me")
        self.assertEqual((me["plan"], me["usage"]["used"]), ("Free", 3))

    def test_pending_generation_has_its_own_message(self):
        self.add_history(self.uid, 9)
        quota.reserve(self.uid)
        for path, data in STUDIOS:
            status, body = self.call(path, data)
            self.assertEqual(status, 429, (path, body))
            self.assertIn("in progress", json.dumps(body))
        self.add_history(self.uid, 1)
        status, body = self.call(*STUDIOS[0])
        self.assertNotIn("in progress", json.dumps(body))

    def test_gemini_failure_releases_in_all_studios(self):
        def fail(system, user, require_complete=False):
            raise server.AIError("Gemini failed")

        with mock.patch.object(server, "call_ai", fail):
            for path, data in STUDIOS:
                status, body = self.call(path, data)
                self.assertEqual(status, 502, (path, body))
        self.assertEqual(
            (self.saved(self.uid), self.pending(self.uid)), (0, 0))


if __name__ == "__main__":
    unittest.main()
