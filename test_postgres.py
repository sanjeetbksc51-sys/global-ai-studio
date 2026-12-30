
"""PostgreSQL integration tests for Global AI Studio."""

import os
import re
import json
import time
import threading
import unittest
import urllib.request
import urllib.error
import http.cookiejar
from contextlib import closing
from unittest import mock
from urllib.parse import urlsplit, parse_qsl, unquote

import psycopg
from http.server import ThreadingHTTPServer


TEST_URL = os.environ.get("TEST_POSTGRES_URL")


from csrf_testing import csrf_headers
class UnsafeTestDatabase(RuntimeError):
    """Raised before any write. Messages never include connection details."""


def database_target(url):
    parts = urlsplit((url or "").strip())
    if parts.scheme not in ("postgres", "postgresql"):
        raise UnsafeTestDatabase("Test database URL is missing or invalid.")
    # Options such as ?host= or ?dbname= could point somewhere else.
    if any(k not in ("sslmode", "channel_binding")
           for k, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise UnsafeTestDatabase("Unexpected option in the test database URL.")
    host = (parts.hostname or "").rstrip(".").replace("-pooler.", ".")
    name = unquote(parts.path[1:])
    if not host or "," in parts.netloc or not name:
        raise UnsafeTestDatabase("Test database needs one host and a name.")
    return host, parts.port or 5432, name


def check_test_config(test_url, env):
    if env.get("APP_ENV") != "test":
        raise UnsafeTestDatabase("Set APP_ENV=test to run these tests.")
    target = database_target(test_url)
    if not re.search(r"(^|[_-])test($|[_-])", target[2]):
        raise UnsafeTestDatabase('Database name must contain "test".')
    # Extra check only. It catches an obvious mix-up, but it cannot prove a
    # database is disposable: DATABASE_URL may be unset, and another host
    # name or IP address can reach the same database.
    production = env.get("DATABASE_URL", "").strip()
    if production and database_target(production) == target:
        raise UnsafeTestDatabase("Test database matches DATABASE_URL.")


def check_only_test_data(con):
    """Read-only check: refuse a database holding anyone's real data."""
    for table in ("users", "messages"):
        if con.execute(f"SELECT to_regclass('{table}')").fetchone()[0] is None:
            continue
        if con.execute(
            f"SELECT 1 FROM {table} "
            "WHERE lower(email) NOT LIKE '%@example.com' LIMIT 1"
        ).fetchone():
            raise UnsafeTestDatabase("Database holds non-test data.")


def must_run(test_url, env):
    """Skip only on a local machine. In CI a missing URL has to fail."""
    in_ci = any(env.get(k, "").lower() == "true"
                for k in ("CI", "GITHUB_ACTIONS"))
    return bool(test_url) or in_ci


@unittest.skipUnless(must_run(TEST_URL, os.environ),
                     "PostgreSQL test database not configured")
class PostgreSQLIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        # Both checks must pass before anything can write.
        check_test_config(TEST_URL, os.environ)
        with psycopg.connect(TEST_URL) as con:
            check_only_test_data(con)

        # Remember the original value for the checks in setUp.
        cls.original_database_url = os.environ.get("DATABASE_URL", "")
        environment = mock.patch.dict(os.environ, {"DATABASE_URL": TEST_URL})
        environment.start()
        # Restores the environment even if the rest of this setup fails.
        cls.addClassCleanup(environment.stop)

        import server
        cls.server_module = server

        cls.app = server.make_server("127.0.0.1", 0)

        cls.thread = threading.Thread(
            target=cls.app.serve_forever,
            daemon=True
        )
        cls.thread.start()

        cls.base = (
            f"http://127.0.0.1:"
            f"{cls.app.server_address[1]}"
        )

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "app"):
            cls.app.shutdown()
            cls.app.server_close()
            cls.thread.join(timeout=5)

    def check_before_truncate(self):
        original = getattr(self, "original_database_url", None)
        if original is None:
            raise UnsafeTestDatabase("Class safety setup did not run.")
        check_test_config(TEST_URL, {
            "APP_ENV": os.environ.get("APP_ENV"), "DATABASE_URL": original})
        # The app under test writes to DATABASE_URL, so it must not change.
        if os.environ.get("DATABASE_URL") != TEST_URL:
            raise UnsafeTestDatabase("DATABASE_URL changed during the tests.")

    def setUp(self):
        # Each test starts with empty tables in the disposable CI database.
        self.check_before_truncate()
        with psycopg.connect(TEST_URL) as con:
            check_only_test_data(con)
            con.execute(
                "TRUNCATE TABLE messages, generations, sessions, users "
                "RESTART IDENTITY CASCADE"
            )

        self.jar = http.cookiejar.CookieJar()
        self.client = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(self.jar)
        )

    def request(self, path, payload=None):
        data = (
            None if payload is None
            else json.dumps(payload).encode()
        )

        req = urllib.request.Request(
            self.base + path,
            data=data,
            headers=(
                {"Content-Type": "application/json"}
                if data is not None else {}
            )
        )

        if data is not None:
            for name, value in csrf_headers(
                    self.base, opener=self.client).items():
                req.add_header(name, value)

        try:
            with self.client.open(req, timeout=10) as response:
                return (
                    response.status,
                    json.loads(response.read() or b"{}")
                )

        except urllib.error.HTTPError as error:
            return (
                error.code,
                json.loads(error.read() or b"{}")
            )

    def register_user(self):
        return self.request(
            "/api/register",
            {
                "email": "postgres-user@example.com",
                "password": "postgres-test-password",
                "agree": True
            }
        )

    def test_registration_duplicate_login_and_history(self):
        status, result = self.register_user()
        self.assertEqual(status, 201, result)

        status, me = self.request("/api/me")
        self.assertEqual(status, 200, me)
        self.assertEqual(
            me["email"],
            "postgres-user@example.com"
        )
        self.assertEqual(me["usage"]["used"], 0)

        status, duplicate = self.register_user()
        self.assertEqual(status, 409, duplicate)

        # Check PostgreSQL BYTEA fields and generated user ID.
        with closing(self.server_module.db()) as con:
            user = con.execute(
                "SELECT id, salt, pw_hash FROM users WHERE email=?",
                ("postgres-user@example.com",)
            ).fetchone()

            self.assertIsNotNone(user)
            self.assertIsInstance(user["id"], int)
            self.assertTrue(user["salt"])
            self.assertTrue(user["pw_hash"])

            con.execute(
                "INSERT INTO generations("
                "user_id,platform,tone,locale,topic,audience,output,created"
                ") VALUES(?,?,?,?,?,?,?,?)",
                (
                    user["id"],
                    "LinkedIn",
                    "Friendly",
                    "en-GB",
                    "PostgreSQL integration test",
                    "test audience",
                    "Test output",
                    int(time.time())
                )
            )
            con.commit()

        status, history = self.request("/api/history")
        self.assertEqual(status, 200, history)
        self.assertEqual(len(history["items"]), 1)
        self.assertEqual(
            history["items"][0]["output"],
            "Test output"
        )

        status, me = self.request("/api/me")
        self.assertEqual(status, 200, me)
        self.assertEqual(me["usage"]["used"], 1)

        # Logout and login again.
        self.request("/api/logout", {})

        status, logged_out = self.request("/api/me")
        self.assertEqual(status, 401, logged_out)

        status, login = self.request(
            "/api/login",
            {
                "email": "postgres-user@example.com",
                "password": "postgres-test-password"
            }
        )
        self.assertEqual(status, 200, login)

    def test_content_quota_across_instances(self):
        self.assertEqual(self.register_user()[0], 201)
        server = self.server_module
        server.RATE.clear()

        class SeparateLocks(dict):
            # Every request gets its own thread lock, like separate
            # instances, so only the database lock can protect the quota.
            def setdefault(self, key, value):
                return value

        def slow_ai(system, user, require_complete=False):
            time.sleep(0.3)
            return "PostgreSQL content"

        body = {"tool": "titles", "topic": "Baking", "audience": "",
                "tone": "Friendly", "language": "hi-IN"}
        codes = []

        with mock.patch.object(server, "USER_LOCKS", SeparateLocks()), \
                mock.patch.object(server, "call_ai", slow_ai), \
                mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "2"}):
            threads = [
                threading.Thread(target=lambda: codes.append(
                    self.request("/api/content", body)[0]))
                for _ in range(5)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(sorted(codes), [200, 200, 429, 429, 429])
        _, history = self.request("/api/history")
        self.assertEqual(
            [i["platform"] for i in history["items"]], ["YouTube"] * 2)

    def test_seo_quota_across_instances(self):
        self.assertEqual(self.register_user()[0], 201)
        server = self.server_module
        server.RATE.clear()

        class SeparateLocks(dict):
            def setdefault(self, key, value):
                return value

        def slow_ai(system, user, require_complete=False):
            time.sleep(0.3)
            return "## Titles\nA\n## Meta Descriptions\nB\n## URL Slug\nc"

        body = {"tool": "meta", "topic": "Baking", "keyword": "bread",
                "page_type": "Blog", "language": "en-US"}
        codes = []

        with mock.patch.object(server, "USER_LOCKS", SeparateLocks()), \
                mock.patch.object(server, "call_ai", slow_ai), \
                mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "2"}):
            threads = [
                threading.Thread(target=lambda: codes.append(
                    self.request("/api/seo", body)[0]))
                for _ in range(5)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        self.assertEqual(sorted(codes), [200, 200, 429, 429, 429])

    def test_brand_profile_save_and_update(self):
        self.assertEqual(self.register_user()[0], 201)
        for name in ("First name", "Second name"):
            status, result = self.request("/api/brand", {"business_name": name})
            self.assertEqual(status, 200, result)
        _, result = self.request("/api/brand")
        self.assertEqual(result["profile"]["business_name"], "Second name")
        for bad in ("ab\x00cd", "ab\ud800cd"):
            status, result = self.request("/api/brand", {"business_name": bad})
            self.assertEqual(status, 400, result)
        status, result = self.request("/api/brand/delete", {"confirm": True})
        self.assertEqual(status, 200, result)
        _, result = self.request("/api/brand")
        self.assertIsNone(result["profile"])

    def test_contact_message_is_saved(self):
        status, result = self.request(
            "/api/contact",
            {
                "name": "CI Test",
                "email": "ci@example.com",
                "message": "PostgreSQL contact integration test"
            }
        )

        self.assertEqual(status, 201, result)

        with closing(self.server_module.db()) as con:
            row = con.execute(
                "SELECT name,email,message FROM messages WHERE email=?",
                ("ci@example.com",)
            ).fetchone()

        self.assertEqual(row["name"], "CI Test")
        self.assertEqual(
            row["message"],
            "PostgreSQL contact integration test"
        )


class SafetyGuardTests(unittest.TestCase):
    GOOD = "postgresql://u:p@localhost:5432/app_test"

    class FakeConnection:
        def __init__(self, real_data):
            self.real_data, self.sql = real_data, []

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def execute(self, sql):
            self.sql.append(sql)
            row = ("t",) if "to_regclass" in sql else (
                (1,) if self.real_data else None)
            return mock.Mock(fetchone=lambda: row)

    def rejected(self, url, **env):
        with self.assertRaises(UnsafeTestDatabase):
            check_test_config(url, {"APP_ENV": "test", **env})

    def test_missing_or_suspicious_configuration_is_rejected(self):
        for url in (None, "", "host=x dbname=app_test", "postgresql:///app_test",
                    "postgresql://h/neondb", "postgresql://h/latest",
                    "postgresql://a,b/app_test", self.GOOD + "?host=other"):
            self.rejected(url)
        self.rejected(self.GOOD, APP_ENV="")
        # DATABASE_URL is never used as a fallback.
        self.rejected(None, DATABASE_URL=self.GOOD)

    def test_production_configuration_is_rejected(self):
        self.rejected(
            "postgresql://a:b@ep-x-pooler.example.net/app_test",
            DATABASE_URL="postgresql://c:d@ep-x.example.net:5432/app_test")

    def test_disposable_configuration_is_accepted(self):
        check_test_config(self.GOOD, {"APP_ENV": "test"})
        check_only_test_data(self.FakeConnection(False))

    def test_no_write_after_a_failed_check(self):
        for url, real_data in (("postgresql://h/neondb", False), (self.GOOD, True)):
            con = self.FakeConnection(real_data)
            server = mock.Mock()
            case = PostgreSQLIntegrationTests("test_contact_message_is_saved")
            with mock.patch.dict(os.environ, {"APP_ENV": "test", "DATABASE_URL": ""}), \
                    mock.patch.dict(globals(), {"TEST_URL": url}), \
                    mock.patch.dict("sys.modules", {"server": server}), \
                    mock.patch.object(psycopg, "connect", lambda _: con, create=True), \
                    mock.patch.object(PostgreSQLIntegrationTests,
                                      "original_database_url", "", create=True):
                for step in (PostgreSQLIntegrationTests.setUpClass, case.setUp):
                    if step == case.setUp:
                        if not real_data:
                            continue
                        os.environ["DATABASE_URL"] = url
                    with self.assertRaises(UnsafeTestDatabase):
                        step()
            server.make_server.assert_not_called()
            self.assertTrue(all(q.startswith("SELECT") for q in con.sql), con.sql)

    def test_missing_url_runs_and_fails_in_ci(self):
        self.assertFalse(must_run(None, {}))
        for env in ({"CI": "true"}, {"GITHUB_ACTIONS": "true"}):
            self.assertTrue(must_run("", env))

    def attempt(self, step, url, env, original=None, connect=None):
        """Run a setup step and return the fake connect and server."""
        con, server = self.FakeConnection(False), mock.Mock()
        connect = connect or mock.Mock()
        connect.return_value = con
        patches = [
            mock.patch.dict(os.environ, env, clear=True),
            mock.patch.dict(globals(), {"TEST_URL": url}),
            mock.patch.dict("sys.modules", {"server": server}),
            mock.patch.object(psycopg, "connect", connect, create=True),
            # Always set, so an earlier real run cannot leak into this test.
            mock.patch.object(PostgreSQLIntegrationTests,
                              "original_database_url", original, create=True),
        ]
        for patch in patches:
            patch.start()
        try:
            step()
        finally:
            for patch in reversed(patches):
                patch.stop()
        return connect, con

    def test_bad_config_never_connects_at_class_setup(self):
        good = {"APP_ENV": "test"}
        for url, env in ((None, good), ("", {**good, "DATABASE_URL": self.GOOD}),
                         (self.GOOD, {}), (self.GOOD, {"APP_ENV": "production"}),
                         (self.GOOD, {**good, "DATABASE_URL": self.GOOD})):
            connect = mock.Mock()
            with self.subTest(url=url, env=env):
                with self.assertRaises(UnsafeTestDatabase):
                    self.attempt(PostgreSQLIntegrationTests.setUpClass, url, env,
                                 connect=connect)
                connect.assert_not_called()

    def test_every_setup_rechecks_before_truncate(self):
        case = PostgreSQLIntegrationTests("test_contact_message_is_saved")
        good = {"APP_ENV": "test", "DATABASE_URL": self.GOOD}
        connect, con = self.attempt(case.setUp, self.GOOD, good, original="")
        self.assertTrue(con.sql[-1].startswith("TRUNCATE"))
        for url, env, original in (
                (self.GOOD, {"DATABASE_URL": self.GOOD}, ""),
                ("postgresql://h/neondb", good, ""),
                (None, good, ""),
                (self.GOOD, {**good, "DATABASE_URL": "postgresql://h/other"}, ""),
                (self.GOOD, good, self.GOOD),
                (self.GOOD, good, None)):
            fake = mock.Mock()
            with self.assertRaises(UnsafeTestDatabase):
                with mock.patch.object(self, "FakeConnection", return_value=fake):
                    self.attempt(case.setUp, url, env, original)
            fake.execute.assert_not_called()

    def test_class_setup_restores_environment(self):
        cls = PostgreSQLIntegrationTests
        env = {"APP_ENV": "test", "DATABASE_URL": "postgresql://h/other"}
        with mock.patch.dict(os.environ, env), \
                mock.patch.dict(globals(), {"TEST_URL": self.GOOD}), \
                mock.patch.dict("sys.modules", {"server": mock.MagicMock()}), \
                mock.patch.object(psycopg, "connect", create=True,
                                  return_value=self.FakeConnection(False)), \
                mock.patch.multiple(cls, create=True, app=None, thread=None,
                                    base=None, server_module=None,
                                    original_database_url=None):
            before = dict(os.environ)
            cls.setUpClass()
            self.assertEqual(os.environ["DATABASE_URL"], self.GOOD)
            cls.doClassCleanups()
            self.assertEqual(dict(os.environ), before)


if __name__ == "__main__":
    unittest.main()
