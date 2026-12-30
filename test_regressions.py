"""Regression tests for the six reported bugs. SQLite and a fake Gemini only."""
import http.client
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

from csrf_testing import csrf_headers
import server

BASE = Path(__file__).parent
BRIEF = {"platform": "LinkedIn", "tone": "Friendly", "locale": "en-GB",
         "topic": "Fresh bread"}


class ServerRegressions(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = os.path.join(folder.name, "test.db")
        self.finish = "STOP"
        self.calls = 0
        for patcher in (
            mock.patch.dict(os.environ, {
                "DATABASE_URL": "", "DB_PATH": self.path, "RENDER": "",
                "COOKIE_SECURE": "", "GEMINI_API_KEY": "test-key",
                "FREE_MONTHLY_LIMIT": "10", "PRO_MONTHLY_LIMIT": "100"}),
            mock.patch.object(server.urllib.request, "urlopen", self.gemini),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        server.RATE.clear()
        self.httpd = server.make_server(port=0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def gemini(self, req, timeout=0):
        self.calls += 1
        candidate = {"content": {"parts": [{"text": "Some text"}]}}
        if self.finish:
            candidate["finishReason"] = self.finish
        return io.BytesIO(json.dumps({"candidates": [candidate]}).encode())

    def request(self, path, body=None, cookie=""):
        con = http.client.HTTPConnection(
            "127.0.0.1", self.httpd.server_port, timeout=10)
        self.addCleanup(con.close)
        headers = {"Content-Type": "application/json", "Cookie": cookie}
        if body is not None:
            headers.update(csrf_headers(
                f"http://127.0.0.1:{self.httpd.server_port}", cookie))
        con.request("GET" if body is None else "POST", path,
                    None if body is None else json.dumps(body), headers)
        res = con.getresponse()
        return res, res.read().decode()

    def login(self, email="a@example.com"):
        res, _ = self.request("/api/register", {
            "email": email, "password": "test-password-123", "agree": True})
        self.assertEqual(res.status, 201)
        return res.getheader("Set-Cookie").split(";")[0]

    def generate(self, cookie):
        res, text = self.request("/api/generate", BRIEF, cookie)
        return res.status, json.loads(text)

    def count(self, table):
        with closing(sqlite3.connect(self.path)) as con:
            return con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]

    def test_generate_rate_limit_is_per_user(self):
        first = self.login()
        second = self.login("b@example.com")
        self.assertEqual([self.generate(first)[0] for _ in range(6)],
                         [200] * 5 + [429])
        self.assertEqual(self.calls, 5)
        self.assertEqual(self.generate(second)[0], 200)

    def test_failed_replies_still_hit_rate_limit(self):
        cookie = self.login()
        self.finish = "MAX_TOKENS"
        self.assertEqual([self.generate(cookie)[0] for _ in range(6)],
                         [502] * 5 + [429])
        self.assertEqual(self.calls, 5)

    def test_incomplete_reply_is_not_saved_or_counted(self):
        cookie = self.login()
        for reason in ("MAX_TOKENS", "SAFETY", None):
            self.finish = reason
            code, body = self.generate(cookie)
            self.assertEqual(code, 502, reason)
            self.assertIn("incomplete", body["error"])
            self.assertEqual(self.count("generations"), 0)
            self.assertEqual(self.count("quota_reservations"), 0)

    def test_limit_message_offers_no_upgrade(self):
        cookie = self.login()
        with mock.patch.dict(os.environ, {"FREE_MONTHLY_LIMIT": "1"}):
            self.generate(cookie)
            code, body = self.generate(cookie)
        self.assertEqual(code, 429)
        self.assertIn("Free plan allows 1 generations", body["error"])
        self.assertIn("resets on", body["error"])
        self.assertNotIn("Upgrade", body["error"])

    def test_usage_reports_plan(self):
        cookie = self.login()
        self.assertEqual(self.generate(cookie)[1]["usage"]["plan"], "free")
        with closing(sqlite3.connect(self.path)) as con, con:
            uid = con.execute("SELECT id FROM users").fetchone()[0]
            now = int(time.time())
            con.execute(
                "INSERT INTO subscriptions(user_id,plan,status,starts_at,"
                "expires_at,created_at,updated_at) VALUES(?,?,?,?,?,?,?)",
                (uid, "pro", "active", now - 60, now + 3600, now, now))
        me = json.loads(self.request("/api/me", cookie=cookie)[1])
        self.assertEqual((me["usage"]["plan"], me["usage"]["limit"]),
                         ("pro", 100))
        self.assertEqual(self.generate(cookie)[1]["usage"]["plan"], "pro")

    def test_generate_buttons_start_disabled(self):
        for name in ("dashboard", "content-studio", "seo-studio"):
            html = (BASE / f"page-{name}.html").read_text(encoding="utf-8")
            line = next(x for x in html.splitlines() if 'type="submit"' in x)
            self.assertIn("disabled", line, name)


# A minimal fake page: enough of the DOM to run app.js in Node.
HARNESS = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
const tick = () => new Promise(r => setTimeout(r, 10));
function el(extra = {}) {
  const on = {}, attrs = {};
  return Object.assign({
    on, attrs, textContent: "", value: "", hidden: true, disabled: false,
    style: {}, dataset: {}, options: [], elements: {},
    classList: { toggle() {} },
    addEventListener(t, f) { (on[t] = on[t] || []).push(f); },
    getAttribute: k => attrs[k] === undefined ? null : attrs[k],
    setAttribute(k, v) { attrs[k] = v; },
    querySelector: () => null, append() {}, prepend() {}, add() {},
    fire(t) {
      const e = { prevented: false, preventDefault() { this.prevented = true; },
                  target: {} };
      (on[t] || []).forEach(f => f(e));
      return e;
    }
  }, extra);
}
function run(page, nodes, api, search = "") {
  const calls = [];
  vm.runInNewContext(fs.readFileSync("app.js", "utf8"), {
    document: {
      querySelector: s => nodes[s] || null, querySelectorAll: () => [],
      body: { dataset: { page } }, createElement: () => el()
    },
    location: { search, href: "" }, window: {}, navigator: {},
    URLSearchParams, setTimeout, alert() {},
    FormData: class { get() { return ""; } *[Symbol.iterator]() {} },
    Option: function () {},
    fetch: async path => {
      calls.push(path);
      const [ok, data] = await api(path);
      return { ok, json: async () => data };
    }
  });
  return calls;
}
const usage = plan => ({ plan, used: 3, limit: plan === "pro" ? 100 : 10,
                         resets: "01 Jan 2027" });
"""


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class BrowserRegressions(unittest.TestCase):
    def node(self, script):
        done = subprocess.run(
            ["node", "-e", HARNESS + "(async () => {" + script + "})()"],
            cwd=BASE, capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)

    def test_google_messages(self):
        self.node("""
          for (const [query, want] of [
              ["?google=failed", /Google sign-in failed/],
              ["?google=link_required", /already exists/],
              ["?google=other", /^$/], ["?google=toString", /^$/], ["", /^$/]]) {
            const msg = el();
            run("login", { "#login-form": el({ querySelector: () => msg }),
                           ".msg": msg }, async () => [false, {}], query);
            await tick();
            assert.match(msg.textContent, want, query);
          }
        """)

    def test_usage_label_matches_plan(self):
        self.node("""
          for (const [plan, want] of [["pro", "3 of 100 Pro"],
                                      ["free", "3 of 10 Free"]]) {
            const text = el();
            run("dashboard", { "#usage-text": text },
                async () => [true, { usage: usage(plan) }]);
            await tick();
            assert.ok(text.textContent.startsWith(want), text.textContent);
          }
        """)

    def test_rapid_clicks_send_one_request_and_errors_recover(self):
        self.node("""
          for (const [page, id] of [["dashboard", "#gen-form"],
                                    ["content-studio", "#content-form"]]) {
            const button = el({ disabled: true, textContent: "Generate with AI" });
            button.attrs["data-loading"] = "Generating...";
            const msg = el();
            const form = el({ querySelector:
              s => s === ".msg" ? msg : button });
            let finish;
            const nodes = { [id]: form, [id + " button[type=submit]"]: button,
              ".msg": msg, "button[type=submit]": button,
              "#content-form [name=tool]": el(), "#length-field": el(),
              "#content-copy": el() };
            const calls = run(page, nodes, path =>
              path === "/api/me" || path === "/api/brand" ?
                Promise.resolve([true, {}]) :
                new Promise(r => { finish = r; }));
            await tick();
            assert.strictEqual(button.disabled, false, "enabled when ready");
            assert.ok(form.fire("submit").prevented);
            assert.ok(form.fire("submit").prevented);
            assert.strictEqual(calls.filter(p =>
              p === "/api/generate" || p === "/api/content").length, 1);
            assert.strictEqual(button.textContent, "Generating...");
            finish([false, { error: "Nope" }]);
            await tick();
            assert.strictEqual(msg.textContent, "Nope");
            assert.strictEqual(button.disabled, false);
            assert.strictEqual(button.textContent, "Generate with AI");
          }
        """)

    def test_button_stays_disabled_until_history_loads(self):
        self.node("""
          const button = el({ disabled: true });
          let done;
          run("dashboard", { "#history": el(), "#gen-form": el(),
              "#gen-form button[type=submit]": button },
            path => path === "/api/history" ?
              new Promise(r => { done = r; }) : Promise.resolve([true, {}]));
          await tick();
          assert.strictEqual(button.disabled, true);
          done([true, { items: [] }]);
          await tick();
          assert.strictEqual(button.disabled, false);
        """)

    def test_seo_double_submit_sends_one_request(self):
        self.node("""
          const tool = el({ value: "keywords" });
          const button = el({ disabled: true });
          const form = el({ elements: { tool },
            querySelector: s => s === ".msg" ? el() : button });
          const nodes = { "#seo-form": form, "#seo-copy": el(),
            "#seo-fields": el(), "#seo-result": el(),
            "#seo-form button[type=submit]": button };
          // section() fills the tool menu; keep a valid selection.
          tool.add = () => {};
          const calls = run("seo-studio", nodes, path =>
            path === "/api/me" ? Promise.resolve([true, {}]) :
            path === "/api/seo" ? new Promise(() => {}) :
            Promise.resolve([true, {}]));
          await tick();
          assert.strictEqual(button.disabled, false);
          form.fire("submit");
          form.fire("submit");
          assert.strictEqual(calls.filter(p => p === "/api/seo").length, 1);
        """)


if __name__ == "__main__":
    unittest.main()
