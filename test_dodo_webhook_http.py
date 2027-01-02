"""POST /webhooks/dodo tests. Fake secrets only."""
import base64
import contextlib
import hashlib
import hmac
import io
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import uuid
from contextlib import closing
from unittest import mock
from urllib.parse import urlsplit

import server

KEY = b"fake-webhook-key-for-tests-only"
SECRET = "whsec_" + base64.b64encode(KEY).decode()
EVENT = {"type": "payment.succeeded",
         "data": {"payment_id": "pay_fake", "email": "p@example.com"}}
BROWSER_POSTS = ("/api/register", "/api/login", "/api/logout",
                 "/api/generate", "/api/content", "/api/seo", "/api/brand",
                 "/api/brand/delete", "/api/contact")


def signed(body, delivery="msg_1", when=None, key=KEY):
    stamp = str(int(time.time()) if when is None else when)
    digest = hmac.new(key, f"{delivery}.{stamp}.".encode() + body,
                      hashlib.sha256).digest()
    return {"webhook-id": delivery, "webhook-timestamp": stamp,
            "webhook-signature": "v1," + base64.b64encode(digest).decode()}


class ServerCase:
    def start(self, **env):
        patcher = mock.patch.dict(os.environ, {
            "DATABASE_URL": "", "RENDER": "", "COOKIE_SECURE": "",
            "PUBLIC_ORIGIN": "", "DODO_WORKER_ENABLED": "",
            "CRON_SECRET": "", "DODO_PAYMENTS_ENVIRONMENT": "test_mode",
            "DODO_PAYMENTS_WEBHOOK_KEY": SECRET,
            "DODO_PAYMENTS_API_KEY": "fake-api-key", **env})
        patcher.start()
        self.addCleanup(patcher.stop)
        httpd = server.make_server(port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        self.port = httpd.server_port

    def raw(self, head, body=b""):
        """Send exact bytes, so bad lengths can be tested."""
        with socket.create_connection(("127.0.0.1", self.port), 10) as s:
            s.sendall(head.encode("latin-1") + b"\r\n" + body)
            data = b""
            while chunk := s.recv(65536):
                data += chunk
        status, _, rest = data.partition(b"\r\n\r\n")
        return int(status.split()[1]), json.loads(rest)

    def post(self, body, headers, path="/webhooks/dodo", length=None):
        lines = [f"POST {path} HTTP/1.0",
                 f"Content-Length: {len(body) if length is None else length}",
                 "Content-Type: application/json",
                 *(f"{k}: {v}" for k, v in headers.items())]
        return self.raw("\r\n".join(lines) + "\r\n", body)


class WebhookHTTPTests(ServerCase, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "app.db")
        server.RATE.clear()
        self.start(DB_PATH=self.path)
        self.body = json.dumps(EVENT).encode()

    def query(self, sql):
        with closing(sqlite3.connect(self.path)) as con:
            return con.execute(sql).fetchall()

    def stored(self):
        return (self.query("SELECT COUNT(*) FROM dodo_webhook_inbox")[0][0],
                self.query("SELECT COUNT(*) FROM dodo_jobs")[0][0])

    def test_valid_delivery_is_stored_and_queued_without_pro(self):
        status, body = self.post(self.body, signed(self.body))
        self.assertEqual((status, body),
                         (200, {"received": True, "duplicate": False}))
        self.assertEqual(
            self.query("SELECT kind, ref, status FROM dodo_jobs"),
            [("dodo_webhook_event", "msg_1", "pending")])
        self.assertEqual(self.stored(), (1, 1))
        self.assertEqual(self.query("SELECT COUNT(*) FROM subscriptions"),
                         [(0,)])

    def test_exact_bytes_are_verified(self):
        body = b'{ "type" : "payment.succeeded",\n "data":{} }\n'
        self.assertEqual(self.post(body, signed(body))[0], 200)

    def stored_payload(self):
        return json.loads(self.query(
            "SELECT payload_json FROM dodo_webhook_inbox")[0][0])

    def test_only_allowlisted_fields_are_stored(self):
        event = {
            "business_id": "bus_fake", "type": "payment.succeeded",
            "timestamp": "2026-12-30T10:00:00.000001Z",
            "data": {
                "payload_type": "Payment", "payment_id": "pay_fake",
                "subscription_id": "sub_fake", "total_amount": 999,
                "card_last_four": "4242", "card_network": "visa",
                "payment_link": "https://pay.example/secret",
                "client_secret": "cs_fake",
                "customer": {"email": "p@example.com", "name": "A Person"},
                "billing": {"street": "1 Fake Road"},
                "metadata": {"note": "private"}}}
        body = json.dumps(event).encode()
        self.assertEqual(self.post(body, signed(body))[0], 200)
        self.assertEqual(self.stored_payload(), {
            "type": "payment.succeeded",
            "timestamp": "2026-12-30T10:00:00.000001Z",
            "data": {"payload_type": "Payment", "payment_id": "pay_fake",
                     "subscription_id": "sub_fake"}})

    def test_personal_data_in_an_allowed_field_is_dropped(self):
        body = json.dumps({
            "type": "a", "timestamp": "A Person",
            "data": {"payment_id": "p@example.com", "refund_id": ["x"],
                     "dispute_id": "d" * 81}}).encode()
        self.assertEqual(self.post(body, signed(body))[0], 200)
        self.assertEqual(self.stored_payload(), {"type": "a", "data": {}})

    def test_signature_covers_the_bytes_not_the_json(self):
        sent = b'{"type": "a", "data": {}}'
        other = json.dumps(json.loads(sent), separators=(",", ":")).encode()
        self.assertEqual(self.post(sent, signed(other))[0], 401)
        self.assertEqual(self.stored(), (0, 0))

    def test_concurrent_duplicates_store_once(self):
        results = []
        headers = signed(self.body)
        threads = [threading.Thread(
            target=lambda: results.append(self.post(self.body, headers)))
            for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual([r[0] for r in results], [200] * 8)
        self.assertEqual(sum(not r[1]["duplicate"] for r in results), 1)
        self.assertEqual(self.stored(), (1, 1))

    def test_duplicate_delivery_id(self):
        self.post(self.body, signed(self.body))
        status, body = self.post(self.body, signed(self.body))
        self.assertEqual((status, body["duplicate"]), (200, True))
        self.assertEqual(self.stored(), (1, 1))

    def test_bad_signatures(self):
        api_key = signed(self.body, key=b"fake-api-key")
        non_ascii = {**signed(self.body), "webhook-signature": "v1,\xe9"}
        for headers in (signed(self.body, key=b"other"), api_key, non_ascii,
                        {}, signed(b"something else")):
            self.assertEqual(self.post(self.body, headers)[0], 401, headers)
        self.assertEqual(self.stored(), (0, 0))

    def test_timestamp_out_of_range(self):
        for when in (int(time.time()) - 600, int(time.time()) + 600):
            headers = signed(self.body, when=when)
            self.assertEqual(self.post(self.body, headers)[0], 401)
        self.assertEqual(self.stored(), (0, 0))

    def test_signed_but_malformed_events(self):
        for body in (b"not json", b"[1]", b"\xff", b'{"data":{}}',
                     b'{"type":"a","data":[]}', b'{"type":"bad type","data":{}}',
                     b"[" * 100000,
                     b'{"type":"a","data":{},"n":' + b"1" * 5000 + b"}"):
            self.assertEqual(self.post(body, signed(body))[0], 400, body[:30])
        self.assertEqual(self.stored(), (0, 0))

    def test_length_rules(self):
        big = 1024 * 1024 + 1
        self.assertEqual(self.post(b"", {}, length=big)[0], 413)
        for length in ("abc", "-1", "0"):
            self.assertEqual(self.post(b"", {}, length=length)[0], 400, length)
        head = "POST /webhooks/dodo HTTP/1.0\r\n"
        self.assertEqual(self.raw(head)[0], 411)
        self.assertEqual(self.raw(
            head + "Content-Length: 2\r\nContent-Length: 3\r\n")[0], 400)
        self.assertEqual(self.raw(
            head + "Transfer-Encoding: chunked\r\n")[0], 411)

    def test_exactly_one_megabyte_is_accepted(self):
        start = b'{"type":"a","data":{"x":"'
        body = start + b"y" * (1024 * 1024 - len(start) - 3) + b'"}}'
        self.assertEqual(len(body), 1024 * 1024)
        self.assertEqual(self.post(body, signed(body))[0], 200)

    def test_slow_body_times_out(self):
        with mock.patch.object(server, "WEBHOOK_READ_TIMEOUT", 0.2):
            self.assertEqual(
                self.post(b"{", signed(self.body), length=50)[0], 408)

    def test_missing_or_unusable_secret(self):
        for secret in ("", "not-a-whsec"):
            with mock.patch.dict(os.environ,
                                 {"DODO_PAYMENTS_WEBHOOK_KEY": secret}), \
                    contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    self.post(self.body, signed(self.body))[0], 503, secret)
        self.assertEqual(self.stored(), (0, 0))

    def test_storage_failure_is_retryable_and_leaks_nothing(self):
        errors = io.StringIO()
        headers = signed(self.body)
        with mock.patch.object(server.dodo_webhook_inbox.dodo_jobs, "enqueue",
                               side_effect=sqlite3.OperationalError(
                                   "p@example.com")), \
                contextlib.redirect_stderr(errors), \
                contextlib.redirect_stdout(errors):
            status, body = self.post(self.body, headers)
        self.assertEqual(status, 503)
        self.assertEqual(self.stored(), (0, 0), "inbox row must roll back")
        for private in ("p@example.com", "pay_fake", SECRET,
                        headers["webhook-signature"]):
            self.assertNotIn(private, errors.getvalue() + json.dumps(body))
        self.assertEqual(self.post(self.body, headers)[0], 200)

    def test_only_the_webhook_skips_origin_and_csrf(self):
        headers = {**signed(self.body), "Origin": "https://evil.example"}
        self.assertEqual(self.post(self.body, headers)[0], 200)
        for path in BROWSER_POSTS:
            status, body = self.post(b"{}", signed(b"{}"), path)
            self.assertEqual((status, body["code"]), (403, "csrf"), path)
            status, body = self.post(b"{}", headers, path)
            self.assertEqual((status, body["code"]), (403, "origin"), path)
        status, body = self.post(b"{}", {}, "/webhooks/dodo/extra")
        self.assertEqual((status, body["code"]), (403, "csrf"))


class DisabledWebhookTests(ServerCase, unittest.TestCase):
    def check(self, **env):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        path = os.path.join(folder.name, "app.db")
        self.start(DB_PATH=path, **env)
        body = json.dumps(EVENT).encode()
        self.assertEqual(self.post(body, signed(body))[0], 503)
        with closing(sqlite3.connect(path)) as con:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE name LIKE 'dodo%'"
            ).fetchone()[0], 0)

    def test_no_secret_creates_no_tables(self):
        self.check(DODO_PAYMENTS_WEBHOOK_KEY="")

    def test_live_mode_stays_off(self):
        self.check(DODO_PAYMENTS_ENVIRONMENT="live_mode")

    def test_unset_environment_stays_off(self):
        self.check(DODO_PAYMENTS_ENVIRONMENT="")

    def test_near_miss_environment_stays_off(self):
        self.check(DODO_PAYMENTS_ENVIRONMENT="TEST_MODE")


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_URL"),
                     "TEST_POSTGRES_URL is not set")
class PostgresWebhookTests(ServerCase, unittest.TestCase):
    def test_store_queue_and_duplicate(self):
        url = os.environ["TEST_POSTGRES_URL"]
        parts = urlsplit(url)
        # Disposable local test database only.
        self.assertEqual(os.environ.get("APP_ENV"), "test")
        self.assertIn(parts.hostname, ("localhost", "127.0.0.1"))
        self.assertIn("test", parts.path)
        self.assertEqual(parts.query, "")
        schema = "dodo_test_" + uuid.uuid4().hex

        def sql(statement):
            with server.psycopg.connect(url, autocommit=True) as con:
                cur = con.execute(statement)
                return cur.fetchone() if cur.description else None

        sql(f"CREATE SCHEMA {schema}")
        self.addCleanup(sql, f"DROP SCHEMA {schema} CASCADE")
        self.start(DATABASE_URL=f"{url}?options=-csearch_path%3D{schema}")
        body = json.dumps(EVENT).encode()
        self.assertFalse(self.post(body, signed(body))[1]["duplicate"])
        self.assertTrue(self.post(body, signed(body))[1]["duplicate"])
        for table in ("dodo_webhook_inbox", "dodo_jobs"):
            self.assertEqual(
                sql(f"SELECT COUNT(*) FROM {schema}.{table}")[0], 1)


COLUMNS = ("delivery_id TEXT NOT NULL{unique}, event_type TEXT NOT NULL, "
           "payload_json TEXT NOT NULL, status TEXT NOT NULL, "
           "received_at BIGINT NOT NULL, processed_at BIGINT, last_error TEXT")


def inbox_table(id_type, unique=""):
    return (f"CREATE TABLE dodo_webhook_inbox(id {id_type} PRIMARY KEY, "
            + COLUMNS.format(unique=unique) + ")")


class StartupCase(ServerCase):
    def assert_state(self, worker_unavailable, ready):
        self.assertEqual(
            (server.WORKER_UNAVAILABLE, server.WEBHOOK_READY),
            (worker_unavailable, ready))
        con_status = self.raw("GET /healthz HTTP/1.0\r\n")[0]
        self.assertEqual(con_status, 200, "the app itself must keep working")


class SQLiteStartupTests(StartupCase, unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "app.db")

    def sql(self, *statements):
        with closing(sqlite3.connect(self.path)) as con, con:
            return [con.execute(s).fetchall() for s in statements]

    def boot(self, **env):
        errors = io.StringIO()
        with contextlib.redirect_stderr(errors):
            self.start(DB_PATH=self.path, **env)
        return errors.getvalue()

    def unique_indexes(self):
        rows = self.sql("PRAGMA index_list(dodo_webhook_inbox)")[0]
        return sorted(
            (r[1], r[3], r[4],
             tuple(c[2] for c in self.sql(f"PRAGMA index_info('{r[1]}')")[0]))
            for r in rows if r[2])

    def check_table(self, ready, *statements):
        self.sql(*statements)
        before = self.unique_indexes()
        log = self.boot()
        self.assert_state(False, ready)
        self.assertEqual(self.unique_indexes(), before, "no migration")
        self.assertEqual("Webhook inbox setup failed" in log, not ready, log)
        body = json.dumps(EVENT).encode()
        self.assertEqual(self.post(body, signed(body))[0],
                         200 if ready else 503)

    def test_new_database_is_ready(self):
        self.boot()
        self.assert_state(False, True)

    def test_missing_columns(self):
        self.check_table(False, "CREATE TABLE dodo_webhook_inbox("
                         "id INTEGER, status TEXT, received_at INTEGER)")

    def test_index_cannot_be_created(self):
        self.check_table(False,
                         "CREATE TABLE dodo_webhook_inbox(id INTEGER)")

    def test_missing_unique(self):
        self.check_table(False, inbox_table("INTEGER"))

    def test_composite_unique(self):
        self.check_table(False, inbox_table("INTEGER"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id, event_type)")

    def test_partial_unique(self):
        self.check_table(False, inbox_table("INTEGER"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id) WHERE status = 'received'")

    def test_separate_unique_index_is_accepted(self):
        self.check_table(True, inbox_table("INTEGER"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id)")

    def test_job_version_mismatch(self):
        self.sql("CREATE TABLE dodo_job_health(id INTEGER PRIMARY KEY, "
                 "schema_version INTEGER, last_started INTEGER, "
                 "last_finished INTEGER)",
                 "INSERT INTO dodo_job_health(id, schema_version) "
                 "VALUES (1, 99)")
        self.boot()
        self.assert_state(True, False)

    def forced(self, module, error, worker_unavailable):
        with mock.patch.object(module, "init_schema", side_effect=error):
            log = self.boot()
        self.assert_state(worker_unavailable, False)
        self.assertIn(type(error).__name__, log)
        return log

    def test_job_setup_errors(self):
        jobs = server.dodo_jobs
        self.forced(jobs, jobs.SchemaMismatch("forced"), True)
        log = self.forced(
            jobs, sqlite3.OperationalError("password=hunter2"), True)
        self.assertNotIn("hunter2", log)

    def test_inbox_setup_errors(self):
        inbox = server.dodo_webhook_inbox
        self.forced(inbox, inbox.InboxError("forced"), False)
        log = self.forced(
            inbox, sqlite3.OperationalError("password=hunter2"), False)
        self.assertNotIn("hunter2", log)


@unittest.skipUnless(os.environ.get("TEST_POSTGRES_URL"),
                     "TEST_POSTGRES_URL is not set")
class PostgresStartupTests(StartupCase, unittest.TestCase):
    INSERT = ("INSERT INTO dodo_webhook_inbox (delivery_id, event_type, "
              "payload_json, status, received_at) "
              "VALUES ('k', 't', '{}', 'received', 0) "
              "ON CONFLICT (delivery_id) DO NOTHING")
    UNIQUE_INDEXES = (
        "SELECT i.indexrelid::bigint, i.indimmediate, i.indisvalid, "
        "pg_get_indexdef(i.indexrelid) FROM pg_index i "
        "WHERE i.indrelid = to_regclass('dodo_webhook_inbox') "
        "AND i.indisunique ORDER BY 1")

    def setUp(self):
        url = os.environ["TEST_POSTGRES_URL"]
        parts = urlsplit(url)
        # Disposable local test database only.
        self.assertEqual(os.environ.get("APP_ENV"), "test")
        self.assertIn(parts.hostname, ("localhost", "127.0.0.1"))
        self.assertIn("test", parts.path)
        self.assertEqual(parts.query, "")
        self.schema = "dodo_test_" + uuid.uuid4().hex
        self.url = f"{url}?options=-csearch_path%3D{self.schema}"
        self.run_sql(url, f"CREATE SCHEMA {self.schema}")
        self.addCleanup(self.run_sql, url,
                        f"DROP SCHEMA {self.schema} CASCADE")

    def run_sql(self, url, *statements):
        with server.psycopg.connect(url, autocommit=True) as con:
            result = []
            for statement in statements:
                cur = con.execute(statement)
                result = cur.fetchall() if cur.description else []
            return result

    def check_table(self, ready, *statements):
        if statements:
            self.run_sql(self.url, *statements)
        before = self.run_sql(self.url, self.UNIQUE_INDEXES) \
            if statements else None
        with contextlib.redirect_stderr(io.StringIO()):
            self.start(DATABASE_URL=self.url)
        self.assert_state(False, ready)
        if statements:
            self.assertEqual(self.run_sql(self.url, self.UNIQUE_INDEXES),
                             before, "no migration")
        # The catalog check must agree with what PostgreSQL really does.
        with server.psycopg.connect(self.url) as con:
            try:
                con.execute(self.INSERT)
                worked = True
            except server.psycopg.Error:
                worked = False
            con.rollback()
        self.assertEqual(worked, ready)

    def test_new_schema(self):
        self.check_table(True)

    def test_missing_unique(self):
        self.check_table(False, inbox_table("BIGSERIAL"))

    def test_deferrable_unique(self):
        self.check_table(False, inbox_table("BIGSERIAL",
                                            " UNIQUE DEFERRABLE"))

    def test_initially_deferred_unique(self):
        self.check_table(False, inbox_table(
            "BIGSERIAL", " UNIQUE DEFERRABLE INITIALLY DEFERRED"))

    def test_immediate_and_deferrable_together(self):
        self.check_table(
            False, inbox_table("BIGSERIAL", " UNIQUE"),
            "ALTER TABLE dodo_webhook_inbox ADD CONSTRAINT u_def "
            "UNIQUE (delivery_id) DEFERRABLE")

    def test_composite_unique(self):
        self.check_table(False, inbox_table("BIGSERIAL"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id, event_type)")

    def test_partial_unique(self):
        self.check_table(False, inbox_table("BIGSERIAL"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id) WHERE status = 'received'")

    def test_separate_unique_index(self):
        self.check_table(True, inbox_table("BIGSERIAL"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id)")

    def test_unique_index_with_include(self):
        self.check_table(True, inbox_table("BIGSERIAL"),
                         "CREATE UNIQUE INDEX u ON dodo_webhook_inbox"
                         "(delivery_id) INCLUDE (event_type)")


if __name__ == "__main__":
    unittest.main()
