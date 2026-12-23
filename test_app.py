
import os
import json
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
import http.cookiejar

from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path


# --------------------------------------------------
# TEST ENVIRONMENT
# --------------------------------------------------

os.environ["APP_ENV"] = "test"
os.environ.pop("DATABASE_URL", None)
os.environ.pop("GOOGLE_CLIENT_ID", None)

SEEN = []


# --------------------------------------------------
# MOCK GEMINI API
# --------------------------------------------------

class Mock(BaseHTTPRequestHandler):
    """Stands in for Gemini API during tests."""

    def log_message(self, *args):
        pass

    def do_POST(self):
        n = int(self.headers["Content-Length"])
        raw = self.rfile.read(n)

        SEEN.append((
            self.headers.get("x-goog-api-key"),
            json.loads(raw),
            self.path
        ))

        if b"RATELIMIT" in raw:
            self.send_response(429)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        body = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [{"text": "UPSTREAM_TEXT"}]
                }
            }]
        }).encode()

        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


# --------------------------------------------------
# TEST HTTP CLIENT
# --------------------------------------------------

class Client:
    def __init__(self, base):
        self.base = base
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(
                http.cookiejar.CookieJar()
            )
        )

    def req(self, path, data=None, ctype="application/json"):
        request = urllib.request.Request(
            self.base + path,
            None if data is None else (
                json.dumps(data).encode()
                if ctype == "application/json"
                else data
            ),
            {"Content-Type": ctype} if data is not None else {}
        )

        try:
            with self.opener.open(request) as response:
                return (
                    response.status,
                    response.read().decode(),
                    response.geturl()
                )

        except urllib.error.HTTPError as error:
            return (
                error.code,
                error.read().decode(),
                path
            )

    def j(self, path, data=None):
        status, body, _ = self.req(path, data)
        return status, json.loads(body)


# --------------------------------------------------
# APPLICATION TESTS
# --------------------------------------------------

class T(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()

        os.environ["DB_PATH"] = cls.tmp + "/t.db"
        os.environ["FREE_MONTHLY_LIMIT"] = "5"

        os.environ.pop("GEMINI_API_KEY", None)

        import server

        cls.server_module = server

        cls.mock = HTTPServer(
            ("127.0.0.1", 0),
            Mock
        )

        threading.Thread(
            target=cls.mock.serve_forever,
            daemon=True
        ).start()

        cls.app = server.make_server(
            "127.0.0.1",
            0
        )

        threading.Thread(
            target=cls.app.serve_forever,
            daemon=True
        ).start()

        cls.base = (
            f"http://127.0.0.1:"
            f"{cls.app.server_address[1]}"
        )

    @classmethod
    def tearDownClass(cls):
        cls.app.shutdown()
        cls.app.server_close()

        cls.mock.shutdown()
        cls.mock.server_close()

    def test_all(self):

        client = Client(self.base)

        # Public pages
        for path in [
            "/",
            "/pricing",
            "/login",
            "/register",
            "/privacy",
            "/terms",
            "/contact"
        ]:
            self.assertEqual(
                client.req(path)[0],
                200,
                path
            )

        # Dashboard must redirect when logged out
        self.assertTrue(
            client.req("/dashboard")[2].endswith("/login")
        )

        # Authentication checks
        self.assertEqual(
            client.j("/api/me")[0],
            401
        )

        self.assertEqual(
            client.req(
                "/api/register",
                b"x",
                "text/plain"
            )[0],
            415
        )

        registration = {
            "email": "Ann@Example.com",
            "password": "short",
            "agree": True
        }

        self.assertEqual(
            client.j("/api/register", registration)[0],
            400
        )

        registration["password"] = "a-long-password-1"

        self.assertEqual(
            client.j(
                "/api/register",
                {**registration, "agree": False}
            )[0],
            400
        )

        self.assertEqual(
            client.j("/api/register", registration)[0],
            201
        )

        self.assertEqual(
            client.j("/api/register", registration)[0],
            409
        )

        status, me = client.j("/api/me")

        self.assertEqual(
            (
                status,
                me["email"],
                me["usage"]["used"]
            ),
            (200, "ann@example.com", 0)
        )

        self.assertEqual(
            client.req("/dashboard")[0],
            200
        )

        # Gemini generation input
        generation = {
            "platform": "LinkedIn",
            "tone": "Friendly",
            "locale": "en-GB",
            "topic": "Launching our new bakery menu",
            "audience": "locals"
        }

        # No API key must return honest error
        status, response = client.j(
            "/api/generate",
            generation
        )

        self.assertEqual(status, 503)

        self.assertEqual(
            client.j("/api/me")[1]["usage"]["used"],
            0
        )

        # Start mock Gemini API
        os.environ["GEMINI_API_KEY"] = "test-key-123"

        os.environ["GEMINI_BASE_URL"] = (
            f"http://127.0.0.1:"
            f"{self.mock.server_address[1]}"
        )

        # Invalid platform
        self.assertEqual(
            client.j(
                "/api/generate",
                {**generation, "platform": "Nope"}
            )[0],
            400
        )

        # Invalid new AI writer options
        self.assertEqual(
            client.j(
                "/api/generate",
                {**generation, "content_type": "invalid"}
            )[0],
            400
        )

        self.assertEqual(
            client.j(
                "/api/generate",
                {**generation, "variations": 2}
            )[0],
            400
        )

        # Successful generation
        status, response = client.j(
            "/api/generate",
            generation
        )

        self.assertEqual(
            (
                status,
                response["post"],
                response["usage"]["used"]
            ),
            (200, "UPSTREAM_TEXT", 1)
        )

        key, sent, path = SEEN[-1]

        self.assertEqual(
            key,
            "test-key-123"
        )

        self.assertIn(
            ":generateContent",
            path
        )

        self.assertIn(
            "British English",
            sent["systemInstruction"]["parts"][0]["text"]
        )

        self.assertIn(
            "bakery",
            sent["contents"][0]["parts"][0]["text"]
        )

        # Upstream rate-limit failure
        status, response = client.j(
            "/api/generate",
            {
                **generation,
                "topic": "RATELIMIT test"
            }
        )

        self.assertEqual(status, 502)

        self.assertIn(
            "free usage limit",
            response["error"]
        )

        self.assertEqual(
            client.j("/api/me")[1]["usage"]["used"],
            1
        )

        # Second successful generation
        self.assertEqual(
            client.j(
                "/api/generate",
                generation
            )[0],
            200
        )

        # Product description with 3 variations
        status, response = client.j(
            "/api/generate",
            {
                **generation,
                "content_type": "product_description",
                "variations": 3
            }
        )

        self.assertEqual(status, 200)
        self.assertEqual(response["usage"]["used"], 3)
        self.assertEqual(response["post"], "UPSTREAM_TEXT")

        system_text = SEEN[-1][1]["systemInstruction"]["parts"][0]["text"]

        self.assertIn("Product description", system_text)
        self.assertIn("exactly 3", system_text)

        # Advertisement copy
        status, response = client.j(
            "/api/generate",
            {
                **generation,
                "content_type": "ad_copy"
            }
        )

        self.assertEqual(status, 200)
        self.assertEqual(response["usage"]["used"], 4)

        # Hashtag generator
        status, response = client.j(
            "/api/generate",
            {
                **generation,
                "content_type": "hashtags"
            }
        )

        self.assertEqual(status, 200)
        self.assertEqual(response["usage"]["used"], 5)

        # Monthly free limit reached
        self.assertEqual(
            client.j(
                "/api/generate",
                generation
            )[0],
            429
        )

        # History
        status, history = client.j("/api/history")

        self.assertEqual(
            (
                status,
                len(history["items"]),
                history["items"][0]["output"]
            ),
            (200, 5, "UPSTREAM_TEXT")
        )

        # User isolation
        other = Client(self.base)

        self.assertEqual(
            other.j("/api/history")[0],
            401
        )

        self.assertEqual(
            other.j(
                "/api/login",
                {
                    "email": "ann@example.com",
                    "password": "wrong-password-1"
                }
            )[0],
            401
        )

        self.assertEqual(
            other.j(
                "/api/login",
                {
                    "email": "ann@example.com",
                    "password": "a-long-password-1"
                }
            )[0],
            200
        )

        self.assertEqual(
            len(other.j("/api/history")[1]["items"]),
            5
        )

        # Contact form
        self.assertEqual(
            client.j(
                "/api/contact",
                {
                    "name": "Bo",
                    "email": "bo@x.com",
                    "message": "Hello there"
                }
            )[0],
            201
        )

        # Logout
        client.j("/api/logout", {})

        self.assertEqual(
            client.j("/api/me")[0],
            401
        )

        # Check that secret keys are not exposed in frontend files
        for filename in ["app.js", "style.css"]:
            content = (
                Path(__file__).parent / filename
            ).read_text()

            self.assertNotIn(
                "test-key-123",
                content
            )

            self.assertNotIn(
                "AIza",
                content
            )

            self.assertNotIn(
                "googleapis",
                content
            )

        # Static file protection
        for path in [
            "/static/../server.py",
            "/static/server.py",
            "/static/.env",
            "/static/data.db",
            "/static/page-index.html"
        ]:
            self.assertEqual(
                client.req(path)[0],
                404,
                path
            )

        self.assertEqual(
            client.req("/static/style.css")[0],
            200
        )


if __name__ == "__main__":
    unittest.main()
