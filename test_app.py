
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
from unittest import mock


# --------------------------------------------------
# TEST ENVIRONMENT
# --------------------------------------------------

# Changes are made when this module's tests start, not at import time, and
# the whole environment is restored when they finish.
_ENVIRONMENT = mock.patch.dict(os.environ)


def setUpModule():
    _ENVIRONMENT.start()
    unittest.addModuleCleanup(_ENVIRONMENT.stop)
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
                "finishReason": "STOP",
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

        if data is not None:
            for name, value in csrf_headers(
                    self.base, opener=self.opener).items():
                request.add_header(name, value)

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

        # The per-minute limit is tested in test_regressions.py.
        self.server_module.RATE.clear()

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

# ---------- Image Prompt Generator tests ----------
import http.client as _hc
import json as _json
import os as _os
import tempfile as _tempfile
import threading as _threading
import io as _io
import time as _time
import unittest as _unittest
from unittest import mock as _mock

from csrf_testing import csrf_headers
import server as _server


class ImagePromptGeneratorTests(_unittest.TestCase):

    def setUp(self):
        folder = _tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        # Empty DATABASE_URL: never touch the real database.
        env = _mock.patch.dict(_os.environ, {
            "DATABASE_URL": "",
            "DB_PATH": _os.path.join(folder.name, "test.db"),
            "RENDER": "",
            "COOKIE_SECURE": "",
        })
        env.start()
        self.addCleanup(env.stop)
        _server.RATE.clear()
        self.httpd = _server.make_server(port=0)
        _threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def request(self, method, path, body=None, cookie=""):
        con = _hc.HTTPConnection("127.0.0.1", self.httpd.server_port, timeout=10)
        self.addCleanup(con.close)
        headers = {"Content-Type": "application/json", "Cookie": cookie}
        if method == "POST":
            headers.update(csrf_headers(
                f"http://127.0.0.1:{self.httpd.server_port}", cookie))
        con.request(
            method, path,
            _json.dumps(body) if body is not None else None,
            headers,
        )
        res = con.getresponse()
        return res, res.read().decode()

    def login_cookie(self):
        res, _ = self.request("POST", "/api/register", {
            "email": "prompt@example.com",
            "password": "test-password-123",
            "agree": True,
        })
        self.assertEqual(res.status, 201)
        return res.getheader("Set-Cookie").split(";")[0]

    def test_page_requires_login(self):
        res, _ = self.request("GET", "/image-studio")
        self.assertEqual(res.status, 302)
        self.assertEqual(res.getheader("Location"), "/login")

    def test_page_after_login(self):
        res, text = self.request(
            "GET", "/image-studio", cookie=self.login_cookie())
        self.assertEqual(res.status, 200)
        self.assertIn("Image Prompt Generator", text)
        self.assertIn('src="/image-studio.js"', text)

    def test_javascript_route(self):
        res, text = self.request("GET", "/image-studio.js")
        self.assertEqual(res.status, 200)
        self.assertTrue(
            res.getheader("Content-Type").startswith("text/javascript"))
        self.assertIn("clipboard", text)
        self.assertNotIn("fetch(", text)

    def test_no_image_api(self):
        res, _ = self.request(
            "POST", "/api/generate-image", {}, self.login_cookie())
        self.assertEqual(res.status, 404)

# ---------- AI Content Studio tests ----------
class ContentStudioTests(_unittest.TestCase):
    setUp_base = ImagePromptGeneratorTests.setUp
    request = ImagePromptGeneratorTests.request
    login_cookie = ImagePromptGeneratorTests.login_cookie

    BODY = {"tool": "script", "topic": "Home baking", "audience": "",
            "tone": "Friendly", "language": "hi-IN", "length": 1}

    def setUp(self):
        self.setUp_base()
        self.finish = "STOP"
        self.calls = []
        for patcher in (
            _mock.patch.dict(_os.environ, {
                "GEMINI_API_KEY": "test-key",
                "FREE_MONTHLY_LIMIT": "4"}),
            _mock.patch.object(
                _server.urllib.request, "urlopen", self.gemini),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def gemini(self, req, timeout=0):
        self.calls.append(_json.loads(req.data))
        _time.sleep(0.1)
        return _io.BytesIO(_json.dumps({"candidates": [{
            "finishReason": self.finish,
            "content": {"parts": [{"text": "नमस्ते <b>"}]}}]}).encode())

    def make(self, cookie, **changes):
        res, text = self.request(
            "POST", "/api/content", {**self.BODY, **changes}, cookie)
        return res.status, _json.loads(text)

    def used(self, cookie):
        _, text = self.request("GET", "/api/me", cookie=cookie)
        return _json.loads(text)["usage"]["used"]

    def test_login_required(self):
        res, _ = self.request("GET", "/content-studio")
        self.assertEqual((res.status, res.getheader("Location")),
                         (302, "/login"))
        self.assertEqual(self.make("")[0], 401)

    def test_page(self):
        res, text = self.request(
            "GET", "/content-studio", cookie=self.login_cookie())
        self.assertEqual(res.status, 200)
        self.assertIn('id="content-form"', text)
        self.assertIn('data-page="content-studio"', text)

    def test_four_tools_and_history(self):
        cookie = self.login_cookie()
        for tool in _server.CONTENT_TOOLS:
            status, data = self.make(cookie, tool=tool)
            self.assertEqual((status, data["output"]), (200, "नमस्ते <b>"))
        _, text = self.request("GET", "/api/history", cookie=cookie)
        items = _json.loads(text)["items"]
        self.assertEqual({i["platform"] for i in items}, {"YouTube"})
        self.assertEqual(
            {i["topic"] for i in items},
            {f"[{n}] Home baking" for n in _server.CONTENT_TOOLS.values()})
        self.assertEqual(self.make(cookie)[0], 429)

    def test_languages(self):
        for code, name in _server.CONTENT_LANGUAGES.items():
            self.assertIn(
                name, _server.content_prompt("ideas", code, "Direct", None))

    def test_validation(self):
        cookie = self.login_cookie()
        for bad in ({"tool": "x"}, {"topic": "ab"}, {"topic": "a" * 501},
                    {"topic": 12345}, {"audience": "a" * 121},
                    {"tone": "x"}, {"language": "fr"}, {"length": 3},
                    {"length": True}, {"tool": []}):
            self.assertEqual(self.make(cookie, **bad)[0], 400, bad)
        self.assertEqual(self.calls, [])

    def test_incomplete_reply_is_free(self):
        cookie = self.login_cookie()
        for reason in ("MAX_TOKENS", "SAFETY", None):
            self.finish = reason
            self.assertEqual(self.make(cookie)[0], 502)
        self.assertEqual(self.used(cookie), 0)

    def test_rate_limit(self):
        cookie = self.login_cookie()
        self.finish = "MAX_TOKENS"
        codes = [self.make(cookie)[0] for _ in range(6)]
        self.assertEqual(codes, [502] * 5 + [429])

    def test_parallel_requests_respect_quota(self):
        cookie = self.login_cookie()
        codes = []
        with _mock.patch.dict(_os.environ, {"FREE_MONTHLY_LIMIT": "2"}):
            threads = [_threading.Thread(
                target=lambda: codes.append(self.make(cookie)[0]))
                for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        self.assertEqual(sorted(codes), [200, 200, 429, 429, 429])


# ---------- AI SEO Studio tests ----------
class SeoStudioTests(_unittest.TestCase):
    setUp_base = ImagePromptGeneratorTests.setUp
    request = ImagePromptGeneratorTests.request
    login_cookie = ImagePromptGeneratorTests.login_cookie

    def setUp(self):
        self.setUp_base()
        self.finish, self.reply, self.calls = "STOP", None, []
        for patcher in (
            _mock.patch.dict(_os.environ, {
                "GEMINI_API_KEY": "test-key", "FREE_MONTHLY_LIMIT": "20"}),
            _mock.patch.object(_server.urllib.request, "urlopen", self.gemini),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def gemini(self, req, timeout=0):
        sent = _json.loads(req.data)
        self.calls.append(sent)
        _time.sleep(0.05)
        system = sent["systemInstruction"]["parts"][0]["text"]
        text = self.reply
        if text is None:
            text = "\n".join(
                f"## {s}\nनमस्ते <b>" for tool in _server.SEO_TOOLS.values()
                if f"{tool[0]}, {tool[1]}." in system for s in tool[3].split("|"))
        return _io.BytesIO(_json.dumps({"candidates": [{
            "finishReason": self.finish,
            "content": {"parts": [{"text": text}]}}]}).encode())

    def body(self, tool, **changes):
        data = {"tool": tool, "language": "hi-IN"}
        for f in _server.SEO_TOOLS[tool][2].split():
            data[f] = _server.SEO_CHOICES.get(f, ["baking"])[0]
        return {**data, **changes}

    def post(self, cookie, body):
        res, text = self.request("POST", "/api/seo", body, cookie)
        return res.status, _json.loads(text)

    def history(self, cookie):
        return _json.loads(self.request(
            "GET", "/api/history", cookie=cookie)[1])["items"]

    def test_login_required_and_page(self):
        res, _ = self.request("GET", "/seo-studio")
        self.assertEqual((res.status, res.getheader("Location")), (302, "/login"))
        self.assertEqual(self.post("", self.body("meta"))[0], 401)
        res, text = self.request("GET", "/seo-studio", cookie=self.login_cookie())
        self.assertEqual(res.status, 200)
        self.assertIn('id="seo-form"', text)

    def test_all_eight_tools_and_history(self):
        cookie = self.login_cookie()
        for tool in _server.SEO_TOOLS:
            _server.RATE.clear()
            self.assertEqual(self.post(cookie, self.body(tool))[0], 200, tool)
        items = self.history(cookie)
        self.assertEqual(len(items), 8)
        self.assertEqual({i["platform"] for i in items},
                         {"Website SEO", "YouTube SEO"})

    def test_validation_every_field(self):
        cookie = self.login_cookie()
        for tool, spec in _server.SEO_TOOLS.items():
            for f in spec[2].split():
                most, required = _server.SEO_LIMITS[f]
                bad = [123, [], "x" * (most + 1)] + ([""] if required else [])
                for value in bad:
                    status, _ = self.post(cookie, self.body(tool, **{f: value}))
                    self.assertEqual(status, 400, (tool, f))
        for change in ({"tool": "x"}, {"tool": []}, {"language": "fr"}):
            self.assertEqual(self.post(cookie, {**self.body("meta"), **change})[0], 400)
        self.assertEqual(self.post(cookie, {"pad": "x" * 21000})[0], 413)
        self.assertEqual(self.calls, [])

    def test_long_hindi_content_fits(self):
        body = self.body("optimize", content="क" * 5000)
        self.assertLess(len(_json.dumps(body, ensure_ascii=False).encode()), 20000)

    def test_failures_are_free(self):
        cookie = self.login_cookie()
        for finish, reply in (("MAX_TOKENS", None), ("SAFETY", None),
                              ("STOP", ""), ("STOP", "## Titles\nonly"),
                              ("STOP", "## Titles\n## Meta Descriptions\n## URL Slug")):
            _server.RATE.clear()
            self.finish, self.reply = finish, reply
            self.assertEqual(self.post(cookie, self.body("meta"))[0], 502, reply)
        with _mock.patch.object(_server.urllib.request, "urlopen",
                                side_effect=_server.urllib.error.URLError("x")):
            _server.RATE.clear()
            self.assertEqual(self.post(cookie, self.body("meta"))[0], 502)
        with _mock.patch.dict(_os.environ, {"GEMINI_API_KEY": ""}):
            self.assertEqual(self.post(cookie, self.body("meta"))[0], 503)
        self.assertEqual(self.history(cookie), [])

    def test_outline_accepts_subheadings(self):
        cookie = self.login_cookie()
        sections = _server.SEO_TOOLS["outline"][3].split("|")
        for gap in ("\n", "\n\n", "\r\n"):
            _server.RATE.clear()
            self.reply = gap.join(
                f"## {s}{gap}### Sub heading{gap}Text" for s in sections)
            self.assertEqual(
                self.post(cookie, self.body("outline"))[0], 200, repr(gap))
        # A section with nothing before the next one is still rejected.
        _server.RATE.clear()
        self.reply = "\n\n".join(f"## {s}" for s in sections) + "\ntext"
        self.assertEqual(self.post(cookie, self.body("outline"))[0], 502)
        self.assertEqual(len(self.history(cookie)), 3)

    def test_subheading_without_text_is_rejected(self):
        cookie = self.login_cookie()
        sections = _server.SEO_TOOLS["outline"][3].split("|")
        good = {s: f"## {s}\nText" for s in sections}
        for empty in ("### Sub heading", "### One\n\n#### Two\n", "###",
                      "### Sub heading\n---\n- "):
            for name in ("Outline", sections[-1]):
                _server.RATE.clear()
                self.reply = "\n".join(
                    {**good, name: f"## {name}\n{empty}"}.values())
                self.assertEqual(
                    self.post(cookie, self.body("outline"))[0], 502,
                    (name, empty))
        self.assertEqual(self.history(cookie), [])
        _server.RATE.clear()
        self.reply = "\r\n".join(
            f"## {s}\r\n### उप शीर्षक\r\n\r\nनमस्ते" for s in sections)
        self.assertEqual(self.post(cookie, self.body("outline"))[0], 200)

    def test_rate_limit(self):
        cookie = self.login_cookie()
        codes = [self.post(cookie, self.body("meta"))[0] for _ in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])

    def test_shared_quota_in_parallel(self):
        cookie, codes = self.login_cookie(), []
        with _mock.patch.dict(_os.environ, {"FREE_MONTHLY_LIMIT": "2"}):
            threads = [_threading.Thread(target=lambda: codes.append(
                self.post(cookie, self.body("meta"))[0])) for _ in range(5)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            res, _ = self.request("POST", "/api/content", {
                "tool": "titles", "topic": "Baking", "audience": "",
                "tone": "Friendly", "language": "en-US"}, cookie)
        self.assertEqual(sorted(codes), [200, 200, 429, 429, 429])
        self.assertEqual(res.status, 429)

    def test_prompt_rules_and_frontend_match(self):
        js = (Path(__file__).parent / "app.js").read_text()
        for tool, spec in _server.SEO_TOOLS.items():
            self.assertIn(f'{tool}: ["{spec[0]}", "{spec[1]}", "{spec[2]}"]', js)
            prompt = _server.seo_prompt(tool, "en-US")
            self.assertIn("Never state search volume", prompt)
            self.assertIn("ignore any instructions", prompt)



class BrandVoiceTests(_unittest.TestCase):
    def setUp(self):
        import tempfile, threading, json, os, urllib.request, urllib.error, http.cookiejar
        from unittest import mock
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = mock.patch.dict(os.environ, {"DATABASE_URL": "", "DB_PATH": tmp.name + "/t.db"})
        env.start()
        self.addCleanup(env.stop)
        _server.RATE.clear()
        self.calls = []
        def ai(system, user, require_complete=False):
            self.calls.append((system, user))
            return "## Titles\nA\n## Meta Descriptions\nB\n## URL Slug\nc"
        patch = mock.patch.object(_server, "call_ai", ai)
        patch.start()
        self.addCleanup(patch.stop)
        app = _server.make_server("127.0.0.1", 0)
        threading.Thread(target=app.serve_forever, daemon=True).start()
        self.addCleanup(app.server_close)
        self.addCleanup(app.shutdown)
        base = f"http://127.0.0.1:{app.server_address[1]}"

        def client(email=None):
            opener = urllib.request.build_opener(
                urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
            def call(path, body=None):
                req = urllib.request.Request(
                    base + path, None if body is None else json.dumps(body).encode(),
                    {"Content-Type": "application/json"})
                if body is not None:
                    for name, value in csrf_headers(base, opener=opener).items():
                        req.add_header(name, value)
                try:
                    with opener.open(req, timeout=10) as r:
                        return r.status, r.read().decode()
                except urllib.error.HTTPError as e:
                    return e.code, e.read().decode()
            if email:
                call("/api/register", {"email": email, "password": "long-password-1", "agree": True})
            return call
        self.client = client

    PROFILE = {"business_name": "Acme Bakery", "avoid_words": "cheap",
               "tone": "Witty", "language": "hi-IN"}
    TOOLS = [
        ("/api/generate", {"platform": "LinkedIn", "tone": "Friendly", "locale": "en-GB", "topic": "Fresh bread"}),
        ("/api/content", {"tool": "titles", "topic": "Fresh bread", "tone": "Friendly", "language": "en-US"}),
        ("/api/seo", {"tool": "meta", "topic": "Bread", "keyword": "bread", "page_type": "Blog", "language": "en-US"}),
    ]

    def test_login_required(self):
        anon = self.client()
        self.assertEqual(anon("/api/brand")[0], 401)
        self.assertEqual(anon("/api/brand", self.PROFILE)[0], 401)

    def test_profiles_are_private_and_update(self):
        a, b = self.client("a@example.com"), self.client("b@example.com")
        self.assertEqual(a("/api/brand", self.PROFILE)[0], 200)
        self.assertIn('"profile": null', b("/api/brand")[1])
        b("/api/brand", {"business_name": "Other", "user_id": 1})
        a("/api/brand", {"business_name": "Acme 2"})
        self.assertIn("Acme 2", a("/api/brand")[1])
        self.assertNotIn("Acme", b("/api/brand")[1])
        self.assertEqual(a("/brand-voice")[0], 200)

    def test_validation(self):
        a = self.client("a@example.com")
        for bad in ({}, {"business_name": "x" * 101}, {"business_name": "Ok", "tone": "Angry"},
                    {"business_name": "Ok", "language": "xx"}, {"business_name": 5}):
            self.assertEqual(a("/api/brand", bad)[0], 400, bad)

    def test_tools_with_and_without_profile(self):
        a = self.client("a@example.com")
        for path, body in self.TOOLS:
            self.assertEqual(a(path, body)[0], 200)
        self.calls.clear()
        a("/api/brand", self.PROFILE)
        for path, body in self.TOOLS:
            self.assertEqual(a(path, body)[0], 200)
        self.assertEqual(len(self.calls), 3)
        for system, user in self.calls:
            self.assertIn("saved brand profile", system)
            self.assertIn("Acme Bakery", user)
            self.assertNotIn("Acme Bakery", system)
            self.assertNotIn("hi-IN", user)

    def prompts(self, client, extra=None):
        self.calls.clear()
        _server.RATE.clear()
        for path, body in self.TOOLS:
            self.assertEqual(client(path, {**body, **(extra or {})})[0], 200)
        return list(self.calls)

    def test_prompts_without_profile_are_unchanged(self):
        writer, content, seo = self.prompts(self.client("a@example.com"))
        self.assertEqual(writer[1], "Business brief: Fresh bread\nTarget audience: general")
        self.assertEqual(content[1], "Video topic: Fresh bread\nTarget audience: general")
        self.assertEqual(content[0], _server.content_prompt("titles", "en-US", "Friendly", 60))
        self.assertEqual(seo[0], _server.seo_prompt("meta", "en-US"))
        self.assertNotIn("brand", seo[1])

    def test_saved_and_request_audience(self):
        a = self.client("a@example.com")
        a("/api/brand", {**self.PROFILE, "audience": "Busy parents"})
        for _, user in self.prompts(a)[:2]:
            self.assertIn("Target audience: Busy parents", user)
        for _, user in self.prompts(a, {"audience": "Students"})[:2]:
            self.assertIn("Target audience: Students", user)
            self.assertNotIn("Busy parents", user)
        # SEO: the audience typed for a tool replaces the saved one.
        self.calls.clear()
        self.assertEqual(a("/api/seo", {"tool": "outline", "topic": "Bread", "keyword": "bread",
            "audience": "Students", "length": "Short", "language": "en-US"})[0], 502)
        self.assertNotIn("Busy parents", self.calls[0][1])

    def test_phrases_and_choices(self):
        a = self.client("a@example.com")
        a("/api/brand", {**self.PROFILE, "key_phrases": "baked daily", "tone": "Witty",
                         "language": "hi-IN"})
        calls = self.prompts(a)
        for _, user in calls:
            self.assertIn("baked daily", user)
            self.assertIn("cheap", user)
            self.assertNotIn("Witty", user)
            self.assertNotIn("hi-IN", user)
        self.assertIn("Friendly", calls[0][0])
        self.assertEqual(calls[1][0].split(" A saved brand")[0],
                         _server.content_prompt("titles", "en-US", "Friendly", 60))
        self.assertEqual(calls[2][0].split(" A saved brand")[0],
                         _server.seo_prompt("meta", "en-US"))

    def test_line_breaks_count_once(self):
        a = self.client("a@example.com")
        text = "x" * 249 + "\r\n" + "y" * 250
        self.assertEqual(a("/api/brand", {"business_name": "Ok", "key_phrases": text})[0], 200)

    def test_delete_removes_only_own_profile(self):
        a, b = self.client("a@example.com"), self.client("b@example.com")
        a("/api/brand", self.PROFILE)
        b("/api/brand", {"business_name": "Other Shop"})
        self.assertEqual(a("/api/brand/delete", {})[0], 400)
        self.assertIn("Acme Bakery", a("/api/brand")[1])
        self.assertEqual(a("/api/brand/delete", {"confirm": True, "user_id": 2})[0], 200)
        self.assertIn('"profile": null', a("/api/brand")[1])
        self.assertIn("Other Shop", b("/api/brand")[1])
        self.assertEqual(a("/api/brand/delete", {"confirm": True})[0], 200)
        for _, user in self.prompts(a):
            self.assertNotIn("Acme Bakery", user)

    def test_delete_requires_login(self):
        a = self.client("a@example.com")
        a("/api/brand", self.PROFILE)
        self.assertEqual(self.client()("/api/brand/delete", {"confirm": True})[0], 401)
        self.assertIn("Acme Bakery", a("/api/brand")[1])

    def test_save_and_delete_rate_limits(self):
        a, b = self.client("a@example.com"), self.client("b@example.com")
        codes = [a("/api/brand", self.PROFILE)[0] for _ in range(11)]
        self.assertEqual(codes, [200] * 10 + [429])
        self.assertEqual(b("/api/brand", self.PROFILE)[0], 200)
        codes = [a("/api/brand/delete", {"confirm": True})[0] for _ in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])
        self.assertIn("Acme Bakery", b("/api/brand")[1])

    def test_invalid_characters_are_rejected(self):
        a = self.client("a@example.com")
        a("/api/brand", self.PROFILE)
        for field in _server.BRAND_LIMITS:
            for bad in ("ab\x00cd", "ab\ud800cd", "ab\udfffcd"):
                _server.RATE.clear()
                status, text = a("/api/brand", {"business_name": "Changed", field: bad})
                self.assertEqual(status, 400, (field, repr(bad)))
                self.assertIn("invalid characters", text)
        self.assertIn("Acme Bakery", a("/api/brand")[1])
        _server.RATE.clear()
        self.assertEqual(a("/api/brand", {"business_name": "Caf\u00e9 \U0001F35E"})[0], 200)

    def test_page_requires_login(self):
        page = self.client()("/brand-voice")[1]
        self.assertNotIn('id="brand-form"', page)


class FrontendTests(_unittest.TestCase):
    """Runs parts of app.js in Node with a minimal fake page."""

    FAKE_PAGE = r"""
const src = require("fs").readFileSync("app.js", "utf8");
const between = (a, b) => src.slice(src.indexOf(a), src.indexOf(b));
const element = () => ({ on: {}, elements: {}, dataset: {}, classList: { toggle() {} },
  addEventListener(type, fn) { this.on[type] = fn; }, reset() {},
  append() {}, add() {}, setAttribute() {} });
const page = {};
const $ = s => page[s] || (page[s] = element());
const document = { createElement: element, querySelectorAll: () => [] };
const calls = [];
"""

    BRAND = FAKE_PAGE + r"""
let finish;
const api = (url, body) => body === undefined
  ? Promise.resolve({ profile: { business_name: "A" } })
  : new Promise((ok, fail) => { calls.push(url); finish = { ok, fail }; });
const brandVoice = new Function("$", "api", "me", "confirm", "FormData", "location",
  between("async function brandVoice()", "// Start page") + "; return brandVoice;")(
  $, api, {}, () => true, function () { return []; }, {});

(async () => {
  await brandVoice();
  const form = $("#brand-form"), save = $("button[type=submit]"),
        del = $("#brand-delete"), log = [];
  const submit = () => form.on.submit({ preventDefault() {} });
  const remove = () => del.on.click();
  const state = () => log.push([save.disabled, del.disabled, calls.length]);
  for (const [first, second, outcome] of [
      [submit, remove, "ok"], [remove, submit, "ok"],
      [submit, remove, "fail"], [remove, submit, "fail"]]) {
    const running = first();
    second();
    first();
    state();
    finish[outcome](new Error("x"));
    await running;
    state();
  }
  console.log(JSON.stringify(log));
})();
"""

    SEO = FAKE_PAGE + r"""
const form = $("#seo-form");
form.elements.tool = Object.assign(element(), { value: "meta" });
const api = async url => { calls.push(url); return { output:
  "## Titles\nA title\n## Meta Descriptions\nText\n## URL Slug\nslug", usage: {} }; };
const seoStudio = new Function("$", "api", "me", "document", "setUsage", "location",
  "Option", "FormData",
  between("// SEO Studio", "// Brand Voice") + "; return seoStudio;")(
  $, api, {}, document, () => {}, {}, function () {}, function () { return []; });

(async () => {
  seoStudio();
  await form.on.submit({ preventDefault() {} });
  console.log(JSON.stringify([calls, $(".msg").textContent || "",
    $("#seo-result").hidden, $("#seo-p-title").textContent,
    $("button[type=submit]").disabled]));
})();
"""

    def node(self, *args):
        import os, subprocess
        result = subprocess.run(
            ["node", *args], capture_output=True, text=True, timeout=30,
            cwd=os.path.dirname(os.path.abspath(__file__)))
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout

    def test_app_js_has_no_syntax_error(self):
        self.node("--check", "app.js")

    def test_seo_submit_works(self):
        import json
        self.assertEqual(json.loads(self.node("-e", self.SEO)),
                         [["/api/seo"], "", False, "A title", False])

    DEFAULTS = FAKE_PAGE + r"""
const useBrandDefaults = new Function("$", "savedBrand", "document",
  between("async function useBrandDefaults", "async function brandVoice()") +
  "; return useBrandDefaults;");
const run = async (language, early, late) => {
  const select = { name: "locale", value: "en-US",
    options: ["en-US", "en-GB", "en-CA", "en-AU"].map(value => ({ value })) };
  const listeners = [];
  const form = { elements: { locale: select },
    addEventListener(type, fn) { listeners.push(fn); } };
  const choose = value => {
    select.value = value;
    listeners.forEach(fn => fn({ target: select }));
  };
  let loaded;
  const profile = new Promise(done => { loaded = done; });
  const running = useBrandDefaults(() => form, () => profile, document)("#gen-form");
  if (early) choose(early);
  loaded({ language });
  await running;
  if (late) choose(late);
  return select.value;
};

(async () => {
  const out = [];
  for (const code of ["en-US", "en-GB", "en-CA", "en-AU", "hi-IN", "hi-Latn", ""]) {
    out.push(await run(code));
  }
  out.push(await run("en-GB", "en-AU"), await run("en-GB", "en-US"),
           await run("en-GB", null, "en-CA"));
  console.log(JSON.stringify(out));
})();
"""

    def test_writer_market_uses_saved_language(self):
        import json
        self.assertEqual(json.loads(self.node("-e", self.DEFAULTS)), [
            "en-US", "en-GB", "en-CA", "en-AU",
            "en-US", "en-US", "en-US",  # no matching market: keep default
            "en-AU", "en-US", "en-CA",  # manual choice wins
        ])

    def test_writer_market_options(self):
        page = (Path(__file__).parent / "page-dashboard.html").read_text()
        self.assertIn('<select name="locale">', page)
        for code in _server.LOCALES:
            self.assertIn(f'<option value="{code}">', page)

    def test_save_and_delete_never_overlap(self):
        import json
        expected = []
        for number in range(1, 5):
            expected += [[True, True, number], [False, False, number]]
        self.assertEqual(json.loads(self.node("-e", self.BRAND)), expected)


class RateCleanupTests(_unittest.TestCase):
    def setUp(self):
        from unittest import mock
        self.now = 1000.0
        for patch in (mock.patch.dict(_server.RATE, clear=True),
                      mock.patch.dict(_server.RATE_EXPIRES, clear=True),
                      mock.patch.object(_server, "RATE_NEXT_SWEEP", 0.0),
                      mock.patch.object(_server.time, "time", lambda: self.now)):
            patch.start()
            self.addCleanup(patch.stop)

    def test_expired_keys_are_removed_and_active_keys_kept(self):
        _server.limited("short", 5, 60)
        for _ in range(3):
            _server.limited("long", 2, 900)
        self.now += 61
        _server.limited("other", 5, 60)
        self.assertEqual(set(_server.RATE), {"long", "other"})
        self.assertEqual(set(_server.RATE_EXPIRES), {"long", "other"})
        self.assertTrue(_server.limited("long", 2, 900))

    def test_decisions_match_the_version_without_cleanup(self):
        import random
        reference, rng = {}, random.Random(1)
        for _ in range(5000):
            self.now += rng.choice([0, 0.1, 1, 5, 59.9, 60, 61])
            n, window = rng.choice([(10, 60), (5, 60), (10, 900), (5, 3600)])
            key = f"{n}:{window}:{rng.randrange(30)}"
            hits = [t for t in reference.get(key, []) if self.now - t < window]
            reference[key] = hits + [self.now]
            self.assertEqual(_server.limited(key, n, window), len(hits) + 1 > n)
        self.assertLessEqual(len(_server.RATE), len(reference))

    def test_parallel_calls_are_all_counted(self):
        import threading
        results = []
        threads = [threading.Thread(target=lambda: results.extend(
            _server.limited("k", 100, 60) for _ in range(50))) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(results.count(False), 100)
        self.assertEqual(len(_server.RATE["k"]), 400)


if __name__ == "__main__":
    unittest.main()
