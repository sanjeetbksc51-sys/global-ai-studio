"""Worker tests. SQLite always; PostgreSQL when TEST_POSTGRES_URL is set."""
import http.client
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import uuid
from unittest import mock
from urllib.parse import urlsplit

import dodo_jobs as jobs
import server

SECRET = "test-only-" + "x" * 40
NOW = 1_800_000_000


class WorkerCases:
    """Shared by both databases. Subclasses provide connect()."""

    is_postgres = False

    def setup_store(self):
        jobs.configure(self.connect, self.is_postgres)
        jobs.init_schema()
        self.now = NOW
        self.sent = []

    def add(self, key="a", kind="sync"):
        with jobs.transaction() as cur:
            jobs.enqueue(cur, kind, key, "ref_" + key, self.now)

    def rows(self):
        with jobs.transaction() as cur:
            cur.execute("SELECT * FROM dodo_jobs ORDER BY id")
            return [{k: r[k] for k in r.keys()} for r in cur.fetchall()]

    def run_batch(self, handler=lambda job: None, **extra):
        extra.setdefault("notify", self.sent.append)
        return jobs.run_batch({"sync": handler}, clock=lambda: self.now,
                              **extra)

    @staticmethod
    def broken(job):
        raise jobs.JobError("provider_timeout")

    def test_schema_is_repeatable(self):
        jobs.init_schema()
        self.add()
        jobs.init_schema()
        self.assertEqual(len(self.rows()), 1)

    def test_duplicate_open_job_is_ignored_then_allowed_after_done(self):
        self.add()
        self.add()
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.run_batch()["succeeded"], 1)
        self.add()
        self.assertEqual([r["status"] for r in self.rows()],
                         ["done", "pending"])

    def test_enqueue_rolls_back_with_its_transaction(self):
        with self.assertRaises(RuntimeError):
            with jobs.transaction() as cur:
                jobs.enqueue(cur, "sync", "a", "r", self.now)
                raise RuntimeError("event insert failed")
        self.assertEqual(self.rows(), [])

    def test_batch_is_bounded(self):
        for key in "abcde":
            self.add(key)
        self.assertEqual(self.run_batch(limit=2)["succeeded"], 2)
        self.assertEqual(self.run_batch(budget=0)["succeeded"], 0)

    def test_retry_schedule_and_single_alert(self):
        self.add()
        # The immediate retry happens inside the first batch.
        self.assertEqual(self.run_batch(self.broken)["failed"], 2)
        for delay, failures in ((300, 3), (1800, 4), (86400, 5)):
            self.now += delay - 1
            self.assertEqual(self.run_batch(self.broken)["failed"], 0)
            self.now += 1
            self.assertEqual(self.run_batch(self.broken)["failed"], 1)
            self.assertEqual(self.rows()[0]["failures"], failures)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["last_error"]),
                         ("pending", "provider_timeout"))
        self.assertEqual(len(self.sent), 1)

    def test_failed_alert_is_retried(self):
        self.add()

        def down(text):
            raise OSError("no network")

        self.run_batch(self.broken, notify=down)
        self.now += 300
        self.run_batch(self.broken, notify=down)
        self.now += 61
        self.assertEqual(self.run_batch(self.broken)["alerts"], 1)
        self.assertEqual(self.rows()[0]["alert_state"], "sent")

    def test_one_failure_does_not_stop_the_others(self):
        self.add("bad")
        self.add("good")

        def handler(job):
            if job["ref"] == "ref_bad":
                raise ValueError("secret@example.com")

        result = self.run_batch(handler)
        self.assertEqual((result["succeeded"], result["failed"]), (1, 2))
        self.assertEqual(self.rows()[0]["last_error"], "ValueError")

    def test_unknown_kind_is_left_pending(self):
        self.add(kind="not_built_yet")
        self.assertEqual(self.run_batch()["succeeded"], 0)
        self.assertEqual(self.rows()[0]["status"], "pending")

    def test_live_lease_blocks_and_expired_lease_recovers(self):
        self.add()
        first = jobs.claim(["sync"], self.now)
        self.assertIsNone(jobs.claim(["sync"], self.now))
        self.now += jobs.LEASE_SECONDS
        result = self.run_batch()
        self.assertEqual((result["recovered"], result["succeeded"]), (1, 1))
        # The old worker can no longer write.
        with self.assertRaises(jobs._LeaseLost):
            jobs._complete(first, None, lambda: self.now)

    def test_handler_that_outlives_its_lease_changes_nothing(self):
        self.add()
        applied = []

        def slow(job):
            self.now += jobs.LEASE_SECONDS + 1
            return applied.append

        self.assertEqual(self.run_batch(slow, limit=1)["lost"], 1)
        self.assertEqual(applied, [])

    def test_apply_failure_rolls_back_its_writes(self):
        self.add()

        def handler(job):
            def apply(cur):
                jobs.enqueue(cur, "sync", "child", "r", self.now)
                raise RuntimeError("db write failed")
            return apply

        self.run_batch(handler, limit=1)
        self.assertEqual(len(self.rows()), 1)
        self.assertEqual(self.rows()[0]["status"], "pending")

    def test_event_during_a_run_causes_one_more_run(self):
        self.add()
        calls = []

        def handler(job):
            calls.append(job["id"])
            if len(calls) == 1:
                self.add()

        self.run_batch(handler)
        self.assertEqual(len(calls), 2)
        self.assertEqual([r["status"] for r in self.rows()], ["done"])

    def test_parallel_workers_run_each_job_once(self):
        keys = [f"k{i}" for i in range(20)]
        for key in keys:
            self.add(key)
        seen, errors = [], []

        def work():
            try:
                self.run_batch(lambda job: seen.append(job["ref"]), limit=20)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sorted(seen), sorted("ref_" + k for k in keys))


    # --- stale workers -------------------------------------------------

    def test_stale_failure_changes_nothing(self):
        self.add()

        def slow_and_broken(job):
            self.now += jobs.LEASE_SECONDS  # expired, not yet reclaimed
            raise jobs.JobError("provider_timeout")

        self.assertEqual(self.run_batch(slow_and_broken, limit=1)["lost"], 1)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["failures"], row["last_error"]),
                         ("running", 0, None))

    def test_old_worker_cannot_fail_the_new_owners_job(self):
        self.add()
        second = []

        def old(job):
            self.now += jobs.LEASE_SECONDS
            jobs.recover_expired(self.now)
            second.append(jobs.claim(["sync"], self.now))
            raise jobs.JobError("provider_timeout")

        self.assertEqual(self.run_batch(old, limit=1)["lost"], 1)
        row = self.rows()[0]
        self.assertEqual((row["status"], row["failures"], row["lease_token"]),
                         ("running", 1, second[0]["lease_token"]))

    def test_parallel_recovery_counts_one_failure(self):
        self.add()
        jobs.claim(["sync"], self.now)
        later = self.now + jobs.LEASE_SECONDS
        counts, errors = [], []

        def work():
            try:
                counts.append(jobs.recover_expired(later))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])
        self.assertEqual(sum(counts), 1)
        self.assertEqual(self.rows()[0]["failures"], 1)

    # --- alert lease race ----------------------------------------------

    def make_alert_due(self):
        self.add()
        with jobs.transaction() as cur:
            cur.execute("UPDATE dodo_jobs SET alert_state = 'due', "
                        "run_at = run_at + 999999")

    def test_old_alert_worker_cannot_close_a_newer_claim(self):
        self.make_alert_due()
        seen = []

        def new_worker(text):
            seen.append(self.rows()[0]["alert_token"])
            raise OSError("still sending")

        def old_worker(text):
            seen.append(self.rows()[0]["alert_token"])
            jobs.send_alerts(new_worker,
                             lambda: self.now + jobs.ALERT_LEASE)

        self.assertEqual(jobs.send_alerts(old_worker, lambda: self.now), 0)
        row = self.rows()[0]
        self.assertNotEqual(seen[0], seen[1])
        self.assertEqual((row["alert_state"], row["alert_token"]),
                         ("sending", seen[1]))

    def test_live_alert_lease_is_not_taken(self):
        self.make_alert_due()
        inner = []

        def first(text):
            inner.append(
                jobs.send_alerts(self.sent.append, lambda: self.now))

        self.assertEqual(jobs.send_alerts(first, lambda: self.now), 1)
        self.assertEqual((inner, self.sent), ([0], []))

    def test_expired_alert_lease_cannot_mark_sent(self):
        self.make_alert_due()
        start, calls = self.now, []

        def slow(text):  # nobody else claims; the lease just runs out
            calls.append(text)
            self.now += jobs.ALERT_LEASE

        self.assertEqual(jobs.send_alerts(slow, lambda: self.now), 0)
        self.assertEqual(len(calls), 1, "no resend loop in the same run")
        self.assertEqual(self.rows()[0]["alert_state"], "sending")
        self.assertEqual(self.now, start + jobs.ALERT_LEASE)
        self.assertEqual(
            jobs.send_alerts(self.sent.append, lambda: self.now), 1)
        self.assertEqual(self.rows()[0]["alert_state"], "sent")

    def test_alert_sent_just_inside_its_lease_is_closed(self):
        self.make_alert_due()

        def quick(text):
            self.now += jobs.ALERT_LEASE - 1

        self.assertEqual(jobs.send_alerts(quick, lambda: self.now), 1)
        self.assertEqual(self.rows()[0]["alert_state"], "sent")

    def test_missing_health_table_or_record_is_schema_mismatch(self):
        for sql in ("DELETE FROM dodo_job_health",
                    "DROP TABLE dodo_job_health"):
            self.set_version(sql)
            with self.assertRaisesRegex(jobs.SchemaMismatch, "missing"):
                with jobs.transaction():
                    pass
            with self.assertRaisesRegex(jobs.SchemaMismatch, "missing"):
                self.run_batch()

    # --- schema version ------------------------------------------------

    def set_version(self, sql="UPDATE dodo_job_health SET schema_version = 99"):
        with jobs.transaction(check=False) as cur:
            cur.execute(sql)

    def raw_rows(self):
        with jobs.transaction(check=False) as cur:
            cur.execute("SELECT status, attempts FROM dodo_jobs")
            return [(r["status"], r["attempts"]) for r in cur.fetchall()]

    def test_unsupported_version_fails_closed(self):
        self.add()
        for sql in ("UPDATE dodo_job_health SET schema_version = 99",
                    "DELETE FROM dodo_job_health"):
            self.set_version(sql)
            for action in (self.run_batch, jobs.init_schema, self.add,
                           lambda: jobs.claim(["sync"], self.now),
                           lambda: jobs.recover_expired(self.now),
                           lambda: jobs.send_alerts(self.sent.append,
                                                    lambda: self.now)):
                with self.assertRaises(jobs.SchemaMismatch):
                    action()
            self.assertEqual(self.raw_rows(), [("pending", 0)])

    def test_version_change_during_a_job_blocks_completion(self):
        self.add()
        with self.assertRaises(jobs.SchemaMismatch):
            self.run_batch(lambda job: self.set_version())
        self.assertEqual(self.raw_rows(), [("running", 1)])

    def test_missing_jobs_table_is_schema_mismatch(self):
        self.set_version("DROP TABLE dodo_jobs")
        for action in (self.run_batch, jobs.init_schema,
                       lambda: jobs.claim(["sync"], self.now)):
            with self.assertRaisesRegex(jobs.SchemaMismatch,
                                        "dodo_jobs table is missing"):
                action()

    def test_tables_without_version_record_are_not_adopted(self):
        self.set_version("DROP TABLE dodo_job_health")
        with self.assertRaises(jobs.SchemaMismatch):
            jobs.init_schema()


class SQLiteWorkerTests(WorkerCases, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "jobs.db")
        self.setup_store()

    def connect(self):
        con = sqlite3.connect(self.path, timeout=10)
        con.row_factory = sqlite3.Row
        return con


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_URL"),
                     "TEST_POSTGRES_URL is not set")
class PostgresWorkerTests(WorkerCases, unittest.TestCase):
    is_postgres = True

    def setUp(self):
        url = os.environ["TEST_POSTGRES_URL"]
        # Disposable local test database only.
        self.assertEqual(os.environ.get("APP_ENV"), "test")
        self.assertIn(urlsplit(url).hostname, ("localhost", "127.0.0.1"))
        self.assertIn("test", urlsplit(url).path)
        self.url = url
        self.schema = "dodo_test_" + uuid.uuid4().hex
        self.admin(f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.admin, f"DROP SCHEMA {self.schema} CASCADE")
        self.setup_store()

    def admin(self, sql):
        with server.psycopg.connect(self.url, autocommit=True) as con:
            con.execute(sql)

    def connect(self):
        return server.psycopg.connect(
            self.url, row_factory=server.dict_row,
            options=f"-c search_path={self.schema}")


    # --- PostgreSQL only: schemas and search_path ----------------------

    def connect_to(self, schema):
        return lambda: server.psycopg.connect(
            self.url, row_factory=server.dict_row,
            options=f"-c search_path={schema}")

    def extra_schema(self):
        name = "dodo_test_" + uuid.uuid4().hex
        self.admin(f"CREATE SCHEMA {name}")
        self.addCleanup(self.admin, f"DROP SCHEMA {name} CASCADE")
        return name

    def exists(self, table):
        with jobs.transaction(check=False) as cur:
            return jobs._table_exists(cur, table)

    def test_table_exists_follows_search_path(self):
        other = self.extra_schema()
        self.admin(f"CREATE TABLE {other}.only_elsewhere (id INTEGER)")
        self.assertTrue(self.exists("dodo_job_health"))
        self.assertTrue(self.exists("dodo_jobs"))
        self.assertFalse(self.exists("only_elsewhere"))
        jobs.configure(self.connect_to(other), True)
        self.assertTrue(self.exists("only_elsewhere"))
        self.assertFalse(self.exists("dodo_job_health"))
        self.assertFalse(self.exists("dodo_jobs"))

    def test_init_is_not_confused_by_another_schemas_tables(self):
        other = self.extra_schema()
        jobs.configure(self.connect_to(other), True)
        jobs.init_schema()
        self.assertTrue(self.exists("dodo_jobs"))
        self.add()
        self.assertEqual(len(self.rows()), 1)
        jobs.configure(self.connect, True)
        self.assertEqual(self.rows(), [])

    def assert_clean_mismatch(self, message):
        """SchemaMismatch, and the PostgreSQL transaction stays usable."""
        with jobs.transaction(check=False) as cur:
            with self.assertRaisesRegex(jobs.SchemaMismatch, message):
                jobs._require_version(cur)
            cur.execute("SELECT 1 AS ok")  # fails if the transaction aborted
            self.assertEqual(cur.fetchone()["ok"], 1)
        for action in (self.run_batch, self.add,
                       lambda: jobs.claim(["sync"], self.now)):
            with self.assertRaisesRegex(jobs.SchemaMismatch, message):
                action()

    def test_postgres_missing_health_table(self):
        self.set_version("DROP TABLE dodo_job_health")
        self.assert_clean_mismatch("table is missing")
        with self.assertRaises(jobs.SchemaMismatch):
            jobs.init_schema()
        self.assertFalse(self.exists("dodo_job_health"), "must not recreate")

    def test_postgres_missing_version_record(self):
        self.add()
        self.set_version("DELETE FROM dodo_job_health")
        self.assert_clean_mismatch("record is missing")

        def records():
            with jobs.transaction(check=False) as cur:
                cur.execute("SELECT COUNT(*) AS n FROM dodo_job_health")
                return cur.fetchone()["n"]

        for attempt in (1, 2):
            with self.assertRaisesRegex(jobs.SchemaMismatch,
                                        "record is missing"):
                jobs.init_schema()
            self.assertEqual(records(), 0, "record must not be recreated")
        self.assertEqual(self.raw_rows(), [("pending", 0)],
                         "old jobs must stay untouched")

    def test_health_table_in_another_schema_does_not_count(self):
        other = self.extra_schema()
        self.admin(f"CREATE TABLE {other}.dodo_job_health "
                   "(id INTEGER, schema_version INTEGER)")
        self.admin(f"INSERT INTO {other}.dodo_job_health VALUES "
                   f"(1, {jobs.SCHEMA_VERSION})")
        self.set_version("DROP TABLE dodo_job_health")
        self.assert_clean_mismatch("table is missing")


class EndpointTests(unittest.TestCase):
    ENV = {"DODO_WORKER_ENABLED": "true",
           "DODO_PAYMENTS_ENVIRONMENT": "test_mode", "CRON_SECRET": SECRET}

    def start(self, env):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "app.db")
        patcher = mock.patch.dict(os.environ, {
            "DATABASE_URL": "", "DB_PATH": self.path, "RENDER": "",
            "DODO_WORKER_ENABLED": "", "DODO_PAYMENTS_ENVIRONMENT": "",
            "CRON_SECRET": "", "SLACK_WEBHOOK_URL": "", **env})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.serve()

    def serve(self):
        server.RATE.clear()
        httpd = server.make_server(port=0)
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.stop, httpd, thread)
        self.httpd, self.thread = httpd, thread
        self.port = httpd.server_port

    def stop(self, httpd, thread):
        """Safe to call again from the cleanup."""
        httpd.shutdown()
        httpd.server_close()
        thread.join(10)
        self.assertFalse(thread.is_alive())

    def browser_post(self, headers, path="/api/logout"):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(con.close)
        con.request("POST", path, "{}",
                    {"Content-Type": "application/json", **headers})
        return con.getresponse().status

    def test_worker_exemption_needs_the_bearer_secret(self):
        self.start(self.ENV)
        foreign = {"Origin": "https://evil.example", "Cookie": "sid=anything"}
        self.assertEqual(
            self.browser_post(foreign, "/internal/jobs/run"), 401)
        self.assertEqual(self.browser_post(
            {**foreign, "Authorization": "Bearer " + SECRET},
            "/internal/jobs/run"), 200)

    def test_schema_mismatch_disables_only_the_worker(self):
        self.start(self.ENV)
        con = sqlite3.connect(self.path)
        with con:
            con.execute("UPDATE dodo_job_health SET schema_version = 99")
        con.close()
        self.assertEqual(self.post("Bearer " + SECRET)[0], 503)
        self.assertEqual(self.post(path="/healthz", method="GET")[0], 200)

        # Restart: the old server is fully closed before the new one starts.
        old, thread = self.httpd, self.thread
        self.stop(old, thread)
        self.assertEqual(old.socket.fileno(), -1)
        self.serve()
        self.assertIsNot(self.httpd, old)

        # The new server starts, serves the app and keeps the worker off.
        self.assertEqual(self.post(path="/healthz", method="GET")[0], 200)
        with mock.patch.object(jobs, "run_batch") as batch:
            self.assertEqual(self.post("Bearer " + SECRET)[0], 503)
            batch.assert_not_called()

    def test_missing_health_table_gives_503_not_500(self):
        self.start(self.ENV)
        con = sqlite3.connect(self.path)
        with con:
            con.execute("DROP TABLE dodo_job_health")
        con.close()
        self.assertEqual(self.post("Bearer " + SECRET)[0], 503)
        self.assertEqual(self.post(path="/healthz", method="GET")[0], 200)

    def post(self, header=None, path="/internal/jobs/run", method="POST"):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(con.close)
        con.request(method, path,
                    headers={"Authorization": header} if header else {})
        res = con.getresponse()
        return res.status, res.read().decode()

    def tables(self):
        con = sqlite3.connect(self.path)
        try:
            return {r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
        finally:
            con.close()

    def test_disabled_by_default_and_creates_no_tables(self):
        self.start({})
        self.assertEqual(self.post("Bearer " + SECRET)[0], 404)
        self.assertNotIn("dodo_jobs", self.tables())

    def test_live_mode_and_short_secret_stay_disabled(self):
        for change in ({"DODO_PAYMENTS_ENVIRONMENT": "live_mode"},
                       {"CRON_SECRET": "short"}):
            with mock.patch.dict(os.environ, {**self.ENV, **change}):
                self.assertFalse(jobs.enabled(), change)

    def test_authentication(self):
        self.start(self.ENV)
        for header in (None, SECRET, "Bearer wrong", "Basic " + SECRET):
            self.assertEqual(self.post(header)[0], 401, header)
        in_url = "/internal/jobs/run?secret=" + SECRET
        self.assertEqual(self.post(path=in_url)[0], 401)
        status, body = self.post("Bearer " + SECRET)
        self.assertEqual(status, 200)
        self.assertNotIn(SECRET, body)

    def test_repeated_bad_attempts_are_limited(self):
        self.start(self.ENV)
        codes = [self.post("Bearer wrong")[0] for _ in range(11)]
        self.assertEqual(codes[-1], 429)
        self.assertEqual(self.post("Bearer " + SECRET)[0], 200)

    def test_get_does_not_run_jobs(self):
        self.start(self.ENV)
        self.assertEqual(
            self.post("Bearer " + SECRET, method="GET")[0], 404)


class ServerWiringCase:
    """The endpoint processes a job over the server's own connections."""

    def check_endpoint_runs_a_job(self, extra_env):
        patcher = mock.patch.dict(os.environ, {
            "DATABASE_URL": "", "RENDER": "", "SLACK_WEBHOOK_URL": "",
            "COOKIE_SECURE": "", **EndpointTests.ENV, **extra_env})
        patcher.start()
        self.addCleanup(patcher.stop)
        httpd = server.make_server(port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        with jobs.transaction() as cur:
            jobs.enqueue(cur, "sync", "a", "ref_a")
        seen = []
        with mock.patch.dict(jobs.HANDLERS,
                             {"sync": lambda job: seen.append(job["ref"])}):
            con = http.client.HTTPConnection(
                "127.0.0.1", httpd.server_port, timeout=10)
            self.addCleanup(con.close)
            con.request("POST", "/internal/jobs/run",
                        headers={"Authorization": "Bearer " + SECRET})
            res = con.getresponse()
            self.assertEqual(res.status, 200)
            self.assertEqual(json.loads(res.read())["succeeded"], 1)
        self.assertEqual(seen, ["ref_a"])
        with jobs.transaction() as cur:
            cur.execute("SELECT status FROM dodo_jobs")
            self.assertEqual([r["status"] for r in cur.fetchall()], ["done"])


class SQLiteServerWiringTests(ServerWiringCase, unittest.TestCase):
    def test_endpoint_runs_a_job(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.check_endpoint_runs_a_job(
            {"DB_PATH": os.path.join(folder.name, "app.db")})


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_URL"),
                     "TEST_POSTGRES_URL is not set")
class PostgresServerWiringTests(ServerWiringCase, unittest.TestCase):
    def test_endpoint_runs_a_job(self):
        url = os.environ["TEST_POSTGRES_URL"]
        parts = urlsplit(url)
        # Disposable local test database only.
        self.assertEqual(os.environ.get("APP_ENV"), "test")
        self.assertIn(parts.hostname, ("localhost", "127.0.0.1"))
        self.assertIn("test", parts.path)
        self.assertEqual(parts.query, "")
        schema = "dodo_test_" + uuid.uuid4().hex

        def admin(sql):
            with server.psycopg.connect(url, autocommit=True) as con:
                con.execute(sql)

        admin(f"CREATE SCHEMA {schema}")
        # Registered first, so it runs after the server has stopped.
        self.addCleanup(admin, f"DROP SCHEMA {schema} CASCADE")
        self.check_endpoint_runs_a_job(
            {"DATABASE_URL": f"{url}?options=-csearch_path%3D{schema}"})


if __name__ == "__main__":
    unittest.main()
