const $ = (s, r = document) => r.querySelector(s);
async function api(path, body) {
  const r = await fetch(path, { method: body === undefined ? "GET" : "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
  let d = {}; try { d = await r.json(); } catch (e) {}
  if (!r.ok) throw Object.assign(new Error(d.error || "Something went wrong. Try again."), { status: r.status });
  return d;
}
const menu = $(".menu"); menu.addEventListener("click", () => {
  const open = $("#nav").classList.toggle("open"); menu.setAttribute("aria-expanded", open); });

let me = null;
async function loadMe() {
  try { me = await api("/api/me"); } catch (e) { me = null; }
  if (me) {
    const box = $("#auth-links"); box.textContent = "";
    const d = Object.assign(document.createElement("a"), { href: "/dashboard", textContent: "Dashboard" });
    const o = Object.assign(document.createElement("a"), { href: "#", textContent: "Log out" });
    o.addEventListener("click", async e => { e.preventDefault(); await api("/api/logout", {}); location.href = "/"; });
    box.append(d, o);
  }
  return me;
}
function form(id, path, onOk, build) {
  const f = $(id); if (!f) return;
  f.addEventListener("submit", async e => {
    e.preventDefault(); const msg = $(".msg", f), btn = $("button[type=submit]", f);
    msg.textContent = ""; msg.className = "msg"; btn.disabled = true;
    try { await onOk(await api(path, build(new FormData(f))), f, msg); }
    catch (err) { msg.textContent = err.message; } finally { btn.disabled = false; }
  });
}
const fd = (x, keys) => Object.fromEntries(keys.map(k => [k, x.get(k) || ""]));
form("#login-form", "/api/login", () => location.href = "/dashboard", x => fd(x, ["email", "password"]));
form("#register-form", "/api/register", () => location.href = "/dashboard", x => ({ ...fd(x, ["email", "password"]), agree: x.get("agree") === "on" }));
form("#contact-form", "/api/contact", (_, f, m) => { f.reset(); m.className = "msg ok"; m.textContent = "Message sent. We'll reply by email."; }, x => fd(x, ["name", "email", "message"]));

function setUsage(u) {
  $("#usage-text").textContent = `${u.used} of ${u.limit} free posts used. Resets ${u.resets}.`;
  $("#usage-bar").style.width = Math.min(100, (u.used / u.limit) * 100) + "%";
}
function item(g) {
  const w = document.createElement("div"); w.className = "item";
  const m = document.createElement("div"); m.className = "meta";
  m.textContent = `${g.platform}, ${g.tone}, ${g.locale}, ${new Date(g.created * 1000).toLocaleString()}. Brief: ${g.topic}`;
  const p = document.createElement("pre"); p.textContent = g.output; w.append(m, p); return w;
}
async function dashboard() {
  if (!me) { location.href = "/login"; return; }
  setUsage(me.usage);
  const h = $("#history"), items = (await api("/api/history")).items;
  if (items.length) { h.textContent = ""; items.forEach(g => h.append(item(g))); }
  form("#gen-form", "/api/generate", (d, f) => {
    $("#post").textContent = d.post; $("#result").hidden = false; setUsage(d.usage);
    if (!h.querySelector(".item")) h.textContent = "";
    h.prepend(item({ platform: f.platform.value, tone: f.tone.value, locale: f.locale.value, created: Date.now() / 1000, topic: f.topic.value, output: d.post }));
  }, x => fd(x, ["topic", "audience", "platform", "tone", "locale"]));
  $("#copy").addEventListener("click", async e => { await navigator.clipboard.writeText($("#post").textContent); e.target.textContent = "Copied"; });
}
loadMe().then(() => { if (document.body.dataset.page === "dashboard") dashboard(); });
