
"""PostgreSQL integration tests for Global AI Studio."""

import os
import json
import time
import threading
import unittest
import urllib.request
import urllib.error
import http.cookiejar
from contextlib import closing
from unittest import mock

import psycopg
from http.server import ThreadingHTTPServer


TEST_URL = os.environ.get("TEST_POSTGRES_URL")


@unittest.skipUnless(TEST_URL, "PostgreSQL test database not configured")
class PostgreSQLIntegrationTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        os.environ["DATABASE_URL"] = TEST_URL
        os.environ["APP_ENV"] = "test"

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

    def setUp(self):
        # Each test starts with empty tables in the disposable CI database.
        with psycopg.connect(TEST_URL) as con:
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


if __name__ == "__main__":
    unittest.main()
