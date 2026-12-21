import os, json, tempfile, threading, unittest, urllib.request, urllib.error, http.cookiejar
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path

SEEN = []
class Mock(BaseHTTPRequestHandler):  # stands in for the Gemini API during tests only
    def log_message(self, *a): pass
    def do_POST(self):
        n = int(self.headers["Content-Length"]); raw = self.rfile.read(n); SEEN.append((self.headers.get("x-goog-api-key"), json.loads(raw), self.path))
        if b"RATELIMIT" in raw:
            self.send_response(429); self.send_header("Content-Length", "0"); self.end_headers(); return
        b = json.dumps({"candidates": [{"content": {"parts": [{"text": "UPSTREAM_TEXT"}]}}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

class Client:
    def __init__(self, base): self.base = base; self.o = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    def req(self, path, data=None, ctype="application/json"):
        r = urllib.request.Request(self.base + path, None if data is None else (json.dumps(data).encode() if ctype == "application/json" else data),
                                   {"Content-Type": ctype} if data is not None else {})
        try:
            with self.o.open(r) as x: return x.status, x.read().decode(), x.geturl()
        except urllib.error.HTTPError as e: return e.code, e.read().decode(), path
    def j(self, path, data=None):
        s, b, _ = self.req(path, data); return s, json.loads(b)

class T(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(); os.environ["DB_PATH"] = cls.tmp + "/t.db"; os.environ["FREE_MONTHLY_LIMIT"] = "2"
        os.environ.pop("GEMINI_API_KEY", None)
        import server
        cls.mock = HTTPServer(("127.0.0.1", 0), Mock); threading.Thread(target=cls.mock.serve_forever, daemon=True).start()
        cls.app = server.make_server("127.0.0.1", 0); threading.Thread(target=cls.app.serve_forever, daemon=True).start()
        cls.base = f"http://127.0.0.1:{cls.app.server_address[1]}"
    def test_all(self):
        c = Client(self.base)
        for p in ["/", "/pricing", "/login", "/register", "/privacy", "/terms", "/contact"]:
            self.assertEqual(c.req(p)[0], 200, p)
        self.assertTrue(c.req("/dashboard")[2].endswith("/login"), "dashboard must redirect when logged out")
        self.assertEqual(c.j("/api/me")[0], 401)
        self.assertEqual(c.req("/api/register", b"x", "text/plain")[0], 415)
        reg = {"email": "Ann@Example.com", "password": "short", "agree": True}
        self.assertEqual(c.j("/api/register", reg)[0], 400)
        reg["password"] = "a-long-password-1"
        self.assertEqual(c.j("/api/register", {**reg, "agree": False})[0], 400)
        self.assertEqual(c.j("/api/register", reg)[0], 201)
        self.assertEqual(c.j("/api/register", reg)[0], 409)
        s, me = c.j("/api/me"); self.assertEqual((s, me["email"], me["usage"]["used"]), (200, "ann@example.com", 0))
        self.assertEqual(c.req("/dashboard")[0], 200)
        g = {"platform": "LinkedIn", "tone": "Friendly", "locale": "en-GB", "topic": "Launching our new bakery menu", "audience": "locals"}
        s, r = c.j("/api/generate", g); self.assertEqual(s, 503)          # no key: honest error, no fake output
        self.assertEqual(c.j("/api/me")[1]["usage"]["used"], 0)           # and nothing counted
        os.environ["GEMINI_API_KEY"] = "test-key-123"; os.environ["GEMINI_BASE_URL"] = f"http://127.0.0.1:{self.mock.server_address[1]}"
        self.assertEqual(c.j("/api/generate", {**g, "platform": "Nope"})[0], 400)
        s, r = c.j("/api/generate", g); self.assertEqual((s, r["post"], r["usage"]["used"]), (200, "UPSTREAM_TEXT", 1))
        key, sent, path = SEEN[-1]; self.assertEqual(key, "test-key-123"); self.assertIn(":generateContent", path)
        self.assertIn("British English", sent["systemInstruction"]["parts"][0]["text"]); self.assertIn("bakery", sent["contents"][0]["parts"][0]["text"])
        s, r = c.j("/api/generate", {**g, "topic": "RATELIMIT test"}); self.assertEqual(s, 502); self.assertIn("free usage limit", r["error"])
        self.assertEqual(c.j("/api/me")[1]["usage"]["used"], 1)           # upstream failure not counted
        self.assertEqual(c.j("/api/generate", g)[0], 200)
        self.assertEqual(c.j("/api/generate", g)[0], 429)                 # limit of 2 reached
        s, h = c.j("/api/history"); self.assertEqual((s, len(h["items"]), h["items"][0]["output"]), (200, 2, "UPSTREAM_TEXT"))
        other = Client(self.base); self.assertEqual(other.j("/api/history")[0], 401)
        self.assertEqual(other.j("/api/login", {"email": "ann@example.com", "password": "wrong-password-1"})[0], 401)
        self.assertEqual(other.j("/api/login", {"email": "ann@example.com", "password": "a-long-password-1"})[0], 200)
        self.assertEqual(len(other.j("/api/history")[1]["items"]), 2)
        self.assertEqual(c.j("/api/contact", {"name": "Bo", "email": "bo@x.com", "message": "Hello there"})[0], 201)
        c.j("/api/logout", {}); self.assertEqual(c.j("/api/me")[0], 401)
        for f in ["app.js", "style.css"]:
            t = (Path(__file__).parent / f).read_text(); self.assertNotIn("test-key-123", t); self.assertNotIn("AIza", t); self.assertNotIn("googleapis", t)
        for bad in ["/static/../server.py", "/static/server.py", "/static/.env", "/static/data.db", "/static/page-index.html"]: self.assertEqual(c.req(bad)[0], 404, bad)
        self.assertEqual(c.req("/static/style.css")[0], 200)

if __name__ == "__main__": unittest.main()
