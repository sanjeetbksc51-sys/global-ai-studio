"""CSRF token, trusted origin and worker-unavailable tests (SQLite)."""
import http.client
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

import server

BASE = Path(__file__).parent
SECRET = "test-only-" + "x" * 40
ACCOUNT = {"email": "a@example.com", "password": "test-password-123",
           "agree": True}
POSTS = ("/api/register", "/api/login", "/api/logout", "/api/generate",
         "/api/content", "/api/seo", "/api/brand", "/api/brand/delete",
         "/api/contact")
WORKER = {"DODO_WORKER_ENABLED": "true",
          "DODO_PAYMENTS_ENVIRONMENT": "test_mode", "CRON_SECRET": SECRET}


class Browser:
    """Keeps cookies and reads the token from real pages."""

    def __init__(self, port):
        self.port, self.cookies, self.token = port, {}, ""

    def send(self, method, path, body=None, headers=None):
        con = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        all_headers = {"Cookie": "; ".join(
            f"{k}={v}" for k, v in self.cookies.items())}
        if body is not None:
            all_headers["Content-Type"] = "application/json"
        all_headers.update(headers or {})
        try:
            con.request(method, path,
                        None if body is None else json.dumps(body),
                        all_headers)
            res = con.getresponse()
            for value in res.headers.get_all("Set-Cookie") or []:
                name, _, rest = value.partition("=")
                self.cookies[name] = rest.split(";")[0]
            return res.status, res.read().decode(), res.headers
        finally:
            con.close()

    def open_page(self, path="/login"):
        status, html, headers = self.send("GET", path)
        assert status == 200, status
        self.token = re.search(
            r'name="csrf-token" content="([0-9a-f]{64})"', html).group(1)
        return headers

    def post(self, path, body, headers=None, token=True):
        sent = {"X-CSRF-Token": self.token} if token else {}
        sent.update(headers or {})
        status, text, _ = self.send("POST", path, body, sent)
        return status, json.loads(text)


class Base(unittest.TestCase):
    ENV = {}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "app.db")
        for patcher in (
            mock.patch.dict(os.environ, {
                "DATABASE_URL": "", "DB_PATH": self.path, "RENDER": "",
                "COOKIE_SECURE": "", "PUBLIC_ORIGIN": "",
                "RENDER_EXTERNAL_URL": "", "CSRF_SECRET": "",
                "GEMINI_API_KEY": "test-key", "DODO_WORKER_ENABLED": "",
                "DODO_PAYMENTS_ENVIRONMENT": "", "CRON_SECRET": "",
                **self.ENV}),
            mock.patch.object(server.urllib.request, "urlopen", self.gemini),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        server.RATE.clear()
        self.port = self.start().server_port
        self.browser = Browser(self.port)

    def start(self):
        httpd = server.make_server(port=0)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        return httpd

    @staticmethod
    def gemini(req, timeout=0):
        return io.BytesIO(json.dumps({"candidates": [{
            "finishReason": "STOP",
            "content": {"parts": [{"text": "Some text"}]}}]}).encode())

    def count(self, table):
        with closing(sqlite3.connect(self.path)) as con:
            return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def own(self):
        return f"http://127.0.0.1:{self.port}"

    def register_and_reload(self):
        self.browser.open_page("/register")
        self.assertEqual(
            self.browser.post("/api/register", ACCOUNT)[0], 201)
        self.browser.open_page("/dashboard")


class TokenTests(Base):
    def test_page_sets_cookie_token_and_no_store(self):
        headers = self.browser.open_page()
        cookie = headers["Set-Cookie"]
        for part in ("csrf=", "HttpOnly", "SameSite=Lax", "Path=/"):
            self.assertIn(part, cookie)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("Set-Cookie", self.browser.open_page())

    def test_missing_and_invalid_tokens_are_refused_everywhere(self):
        self.browser.open_page()
        other = Browser(self.port)
        other.open_page()
        for path in POSTS:
            for headers in ({}, {"X-CSRF-Token": "wrong"},
                            {"X-CSRF-Token": other.token}):
                status, body = self.browser.post(path, ACCOUNT, headers, False)
                self.assertEqual((status, body["code"]), (403, "csrf"),
                                 (path, headers))
        self.browser.cookies.clear()  # header without its cookie
        self.assertEqual(self.browser.post("/api/register", ACCOUNT)[0], 403)
        self.assertEqual(self.count("users"), 0)
        self.assertEqual(self.count("messages"), 0)

    def test_register_login_logout_generate_brand(self):
        self.register_and_reload()
        brief = {"platform": "LinkedIn", "tone": "Friendly",
                 "locale": "en-GB", "topic": "Fresh bread"}
        self.assertEqual(self.browser.post("/api/generate", brief)[0], 200)
        status, body = self.browser.post(
            "/api/brand", {"business_name": "Corner Bakery"})
        self.assertEqual(status, 200, body)
        self.assertEqual(
            self.browser.post("/api/brand/delete", {"confirm": True})[0], 200)
        self.assertEqual(self.browser.post("/api/logout", {})[0], 200)
        self.browser.open_page("/login")
        self.assertEqual(self.browser.post("/api/login", ACCOUNT)[0], 200)

    def test_token_from_before_login_is_stale(self):
        self.browser.open_page("/register")
        self.assertEqual(self.browser.post("/api/register", ACCOUNT)[0], 201)
        self.assertEqual(self.browser.post("/api/logout", {})[0], 403)
        status, text, _ = self.browser.send("GET", "/api/csrf")
        self.browser.token = json.loads(text)["token"]
        self.assertEqual(self.browser.post("/api/logout", {})[0], 200)

    def test_google_callback_is_not_blocked(self):
        status, _, headers = self.browser.send(
            "GET", "/auth/google/callback?code=x&state=y",
            headers={"Referer": "https://accounts.google.com/"})
        self.assertEqual(status, 302)
        self.assertIn("/login", headers["Location"])


class OriginTests(Base):
    def status(self, headers, token=True):
        return self.browser.post("/api/register", {}, headers, token)

    def setUp(self):
        super().setUp()
        self.browser.open_page()

    def assertPasses(self, headers):
        server.RATE.clear()
        self.assertEqual(self.status(headers)[0], 400, headers)  # validation

    def assertBlocked(self, headers):
        status, body = self.status(headers)
        self.assertEqual((status, body.get("code")), (403, "origin"), headers)

    def test_local_defaults(self):
        self.assertPasses({"Origin": self.own()})
        self.assertPasses({"Referer": self.own() + "/register"})
        self.assertPasses({"Origin": f"http://localhost:{self.port}"})
        for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                        {"Referer": "https://evil.example/x"},
                        {"Origin": "http://127.0.0.1:1"},
                        {"Origin": self.own() + ".evil.example"}):
            self.assertBlocked(headers)

    def test_missing_origin_and_referer_needs_the_token(self):
        self.assertPasses({})
        self.assertEqual(self.status({}, token=False)[0], 403)

    def test_host_header_is_not_trusted(self):
        self.assertBlocked({"Host": "evil.example",
                            "Origin": "http://evil.example"})

    def test_configured_public_origins(self):
        with mock.patch.dict(os.environ, {
                "PUBLIC_ORIGIN": "https://app.example, https://www.app.example"}):
            self.assertPasses({"Origin": "https://app.example"})
            self.assertPasses({"Referer": "https://www.app.example/login"})
            self.assertBlocked({"Origin": "http://app.example"})
            self.assertBlocked({"Origin": self.own()})

    def test_render_uses_its_external_url_or_fails_closed(self):
        cookie = self.browser.cookies["csrf"]
        self.browser.cookies["__Host-csrf"] = cookie
        with mock.patch.dict(os.environ, {
                "RENDER": "true",
                "RENDER_EXTERNAL_URL": "https://site.onrender.com"}):
            self.assertPasses({"Origin": "https://site.onrender.com"})
            self.assertBlocked({"Origin": "https://other.onrender.com"})
        with mock.patch.dict(os.environ, {"RENDER": "true"}):
            self.assertBlocked({"Origin": "https://site.onrender.com"})


class WorkerTests(Base):
    ENV = WORKER

    def run_jobs(self, header="Bearer " + SECRET):
        headers = {"Authorization": header} if header else {}
        return Browser(self.port).send("POST", "/internal/jobs/run",
                                       headers=headers)[0]

    def break_schema(self):
        with closing(sqlite3.connect(self.path)) as con, con:
            con.execute("UPDATE dodo_job_health SET schema_version = 99")

    def app_still_works(self):
        self.register_and_reload()
        self.assertEqual(self.browser.post("/api/generate", {
            "platform": "LinkedIn", "tone": "Friendly", "locale": "en-GB",
            "topic": "Fresh bread"})[0], 200)
        self.assertEqual(self.browser.post("/api/logout", {})[0], 200)
        self.browser.open_page("/login")
        self.assertEqual(self.browser.post("/api/login", ACCOUNT)[0], 200)

    def test_bearer_only(self):
        self.assertEqual(self.run_jobs(), 200)
        for header in (None, "Bearer wrong", SECRET):
            self.assertEqual(self.run_jobs(header), 401, header)
        self.browser.open_page()
        self.assertEqual(self.browser.post("/internal/jobs/run", {})[0], 401)

    def assert_stays_off(self):
        with mock.patch.object(server.dodo_jobs, "run_batch") as batch, \
                mock.patch.object(server.dodo_jobs, "init_schema") as init, \
                mock.patch.object(server.dodo_jobs, "transaction") as tx:
            self.assertEqual([self.run_jobs() for _ in range(3)], [503] * 3)
            self.assertEqual(self.run_jobs("Bearer wrong"), 401)
            for call in (batch, init, tx):
                call.assert_not_called()

    def test_mismatch_found_while_running(self):
        self.break_schema()
        self.assertEqual(self.run_jobs(), 503)
        self.assert_stays_off()
        self.app_still_works()

    def test_mismatch_found_at_startup(self):
        self.break_schema()
        self.port = self.start().server_port
        self.browser = Browser(self.port)
        self.assert_stays_off()
        self.app_still_works()


JS = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
(async () => {
  const meta = { content: "old" }, calls = [];
  let refused = 1;
  const context = {
    document: { querySelector: s => s === 'meta[name="csrf-token"]' ? meta : null,
      querySelectorAll: () => [], body: { dataset: {} } },
    location: {}, window: {}, navigator: {}, URLSearchParams, setTimeout,
    fetch: async (path, init) => {
      calls.push([path, init.method, init.headers["X-CSRF-Token"]]);
      if (path === "/api/csrf")
        return { ok: true, status: 200, json: async () => ({ token: "new" }) };
      if (path === "/api/x" && refused-- > 0)
        return { ok: false, status: 403,
                 json: async () => ({ code: "csrf", error: "stale" }) };
      return { ok: true, status: 200, json: async () => ({}) };
    }
  };
  vm.runInNewContext(fs.readFileSync("app.js", "utf8"), context);
  await new Promise(r => setTimeout(r, 10));
  calls.length = 0;
  await context.api("/api/x", {});
  assert.deepStrictEqual(calls, [["/api/x", "POST", "old"],
    ["/api/csrf", "GET", undefined], ["/api/x", "POST", "new"]]);
  refused = 5; calls.length = 0;
  await assert.rejects(context.api("/api/x", {}), /stale/);
  assert.strictEqual(calls.length, 3, "only one retry");
})().catch(e => { console.error(e); process.exit(1); });
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ScriptTests(unittest.TestCase):
    def test_token_is_sent_and_refreshed_once(self):
        done = subprocess.run(["node", "-e", JS], cwd=BASE, timeout=30,
                              capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
