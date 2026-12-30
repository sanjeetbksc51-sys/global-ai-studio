"""HTTP tests for the three Studios with a local fake Gemini. SQLite only."""
import json
import os
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

import membership_block as mb
import quota
from csrf_testing import csrf_headers
import server

MODE = {"status": 200}
TEXT = "\n".join(
    f"## {s}\nSample text." for s in server.SEO_TOOLS["keywords"][3].split("|"))

STUDIOS = [
    ("/api/generate", {"platform": "LinkedIn", "tone": "Friendly",
                       "locale": "en-US", "topic": "Handmade soap"}),
    ("/api/content", {"tool": "titles", "topic": "Handmade soap",
                      "tone": "Friendly", "language": "en-US"}),
    ("/api/seo", {"tool": "keywords", "topic": "Handmade soap",
                  "country": "India", "language": "en-US"}),
]


CALLS = []


class Gemini(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        CALLS.append(1)
        body = json.dumps({"candidates": [{
            "content": {"parts": [{"text": TEXT}]},
            "finishReason": "STOP"}]}).encode()
        self.send_response(MODE["status"])
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


def serve(srv):
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return "http://127.0.0.1:%d" % srv.server_address[1]


class IntegrationTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        fake = ThreadingHTTPServer(("127.0.0.1", 0), Gemini)
        env = mock.patch.dict(os.environ, {
            "DB_PATH": os.path.join(self.dir.name, "t.db"),
            "DATABASE_URL": "", "GEMINI_API_KEY": "test-key",
            "GEMINI_BASE_URL": serve(fake),
            "FREE_MONTHLY_LIMIT": "10", "PRO_MONTHLY_LIMIT": "100",
            "COOKIE_SECURE": "0", "RENDER": ""})
        env.start()
        self.addCleanup(env.stop)
        app = server.make_server(port=0)
        self.url = serve(app)
        for s in (app, fake):
            self.addCleanup(s.server_close)
            self.addCleanup(s.shutdown)
        self.addCleanup(self.dir.cleanup)
        server.RATE.clear()
        MODE["status"] = 200
        CALLS.clear()
        self.cookie = ""
        code, _ = self.call("/api/register", {
            "email": "a@example.com", "password": "long-password-1",
            "agree": True})
        self.assertEqual(code, 201)

    def call(self, path, data=None):
        req = urllib.request.Request(
            self.url + path,
            None if data is None else json.dumps(data).encode(),
            {"Content-Type": "application/json", "Cookie": self.cookie})
        if data is not None:
            for name, value in csrf_headers(self.url, self.cookie).items():
                req.add_header(name, value)
        try:
            with urllib.request.urlopen(req) as r:
                cookie = r.headers.get("Set-Cookie")
                if cookie:
                    self.cookie = cookie.split(";")[0]
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def me(self):
        return self.call("/api/me")[1]

    def pending(self):
        conn = sqlite3.connect(os.environ["DB_PATH"])
        try:
            return conn.execute(
                "SELECT COUNT(*) FROM quota_reservations").fetchone()[0]
        finally:
            conn.close()

    def test_ten_succeed_then_blocked_before_gemini(self):
        for i in range(10):
            path, data = STUDIOS[i % 3]
            server.RATE.clear()  # per-minute limit is tested elsewhere
            self.assertEqual(self.call(path, data)[0], 200, (i, path))
        self.assertEqual(len(CALLS), 10)
        for path, data in STUDIOS:
            server.RATE.clear()
            code, body = self.call(path, data)
            self.assertEqual(code, 429, path)
            self.assertEqual(
                body["error"],
                "Monthly generation limit reached. Your Free plan allows 10 "
                f"generations per month. Your allowance resets on "
                f"{server.month_bounds()[1]:%d %b %Y}.")
        self.assertEqual(len(CALLS), 10, "Gemini was called after the limit")
        self.assertEqual(self.me()["usage"]["used"], 10)

    def test_500_and_503_release_and_next_request_works(self):
        for status in (500, 503):
            MODE["status"] = status
            for path, data in STUDIOS:
                server.RATE.clear()
                code, body = self.call(path, data)
                self.assertEqual(code, 502, (status, path))
                self.assertIn(f"error {status}", body["error"])
            self.assertEqual(
                (self.me()["usage"]["used"], self.pending()), (0, 0))
        MODE["status"] = 200
        self.assertEqual(self.call(*STUDIOS[0])[0], 200)
        self.assertEqual(self.me()["usage"]["used"], 1)

    def test_image_prompt_pages_use_no_quota(self):
        for path in ("/image-studio", "/image-studio.js"):
            req = urllib.request.Request(
                self.url + path, headers={"Cookie": self.cookie})
            with urllib.request.urlopen(req) as r:
                self.assertEqual(r.status, 200)
        self.assertEqual((self.me()["usage"]["used"], len(CALLS)), (0, 0))

    def page(self, path):
        with urllib.request.urlopen(self.url + path) as r:
            return r.status, r.read().decode()

    def test_refund_policy_page_and_footer_link(self):
        status, html = self.page("/refund-policy")
        self.assertEqual(status, 200)
        self.assertIn("Refund and Cancellation Policy", html)
        for path in ("/refund-policy", "/pricing", "/privacy", "/terms"):
            status, html = self.page(path)
            self.assertEqual(status, 200, path)
            footer = html[html.index("<footer>"):html.index("</footer>")]
            self.assertIn('href="/refund-policy"', footer, path)

    def policy_text(self):
        """The policy section only, with whitespace collapsed."""
        status, html = self.page("/refund-policy")
        self.assertEqual(status, 200)
        main = html[html.index("<main"):html.index("</main>")]
        return " ".join(main.split())

    def test_refund_policy_headings(self):
        text = self.policy_text()
        self.assertIn("<h1>Refund and Cancellation Policy</h1>", text)
        for heading in ("Orders and payments", "Your statutory rights",
                        "Paddle's discretionary refunds",
                        "How to request a refund", "Cancellation",
                        "After a refund"):
            self.assertIn(f"<h2>{heading}</h2>", text)

    def test_refund_within_14_days_is_not_guaranteed(self):
        text = self.policy_text()
        self.assertIn("if you ask within 14 days of the transaction date", text)
        self.assertIn("Asking within 14 days does not guarantee approval.",
                      text)
        self.assertNotIn("You may request a full refund within 14 days", text)

    def test_cancellation_rules(self):
        text = self.policy_text()
        self.assertIn("Cancelling does not by itself issue a refund.", text)
        self.assertIn("Pro stays active until the end of the paid period.",
                      text)

    def test_refund_policy_links(self):
        text = self.policy_text()
        self.assertIn('href="https://www.paddle.com/legal/refund-policy"', text)
        self.assertIn('href="https://paddle.net"', text)

    def test_refund_policy_placeholders_and_template_tokens(self):
        # Update this list when the confirmed public details are filled in.
        _, html = self.page("/refund-policy")
        for placeholder in ("[YOUR LEGAL NAME]", "[SUPPORT EMAIL]",
                            "[EFFECTIVE DATE]"):
            self.assertIn(placeholder, html)
        self.assertNotIn("{{", html)
        self.assertNotIn("}}", html)

    def pro(self):
        now = datetime.now(timezone.utc)
        mb.activate_pro_membership(1, now - timedelta(1), now + timedelta(30))

    def test_all_studios_count(self):
        for path, data in STUDIOS:
            self.assertEqual(self.call(path, data)[0], 200, path)
        me = self.me()
        self.assertEqual((me["plan"], me["usage"]["used"],
                          me["usage"]["remaining"]), ("Free", 3, 7))

    def test_failed_gemini_releases(self):
        MODE["status"] = 500
        with mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "1"}):
            for path, data in STUDIOS:
                self.assertEqual(self.call(path, data)[0], 502, path)
            MODE["status"] = 200
            self.assertEqual(self.call(*STUDIOS[0])[0], 200)
            self.assertEqual(self.me()["usage"]["used"], 1)

    def test_free_limit_then_pro(self):
        with mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "1"}):
            self.assertEqual(self.call(*STUDIOS[0])[0], 200)
            for path, data in STUDIOS:
                self.assertEqual(self.call(path, data)[0], 429, path)
            self.pro()
            self.assertEqual(self.call(*STUDIOS[1])[0], 200)
            me = self.me()
            self.assertEqual((me["plan"], me["usage"]["limit"]), ("Pro", 100))
            self.assertTrue(me["expires_at"])
            mb.revoke_membership(1)
            self.assertEqual(self.me()["plan"], "Free")
            self.assertEqual(self.me()["usage"]["remaining"], 0)

    def test_pending_generation_has_its_own_message(self):
        with mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "1"}):
            quota.reserve(1)
            code, body = self.call(*STUDIOS[0])
            self.assertEqual(code, 429)
            self.assertIn("in progress", json.dumps(body))

    def test_browser_cannot_activate_pro(self):
        for path in ("/api/activate", "/api/membership", "/api/pro"):
            self.assertEqual(self.call(path, {"plan": "pro"})[0], 404)
        self.call(STUDIOS[0][0], {**STUDIOS[0][1], "plan": "pro"})
        self.assertEqual(self.me()["plan"], "Free")

    def test_brand_save_and_delete_are_free(self):
        self.assertEqual(
            self.call("/api/brand", {"business_name": "Soap Co"})[0], 200)
        self.assertEqual(
            self.call("/api/brand/delete", {"confirm": True})[0], 200)
        self.assertEqual(self.me()["usage"]["used"], 0)


if __name__ == "__main__":
    unittest.main()
