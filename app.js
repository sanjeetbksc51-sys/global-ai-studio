
const $ = (s, r = document) => r.querySelector(s);

// CSRF token: the server puts it in the page and checks it on every POST.
const csrfMeta = () => $('meta[name="csrf-token"]');

async function send(path, body) {
  const headers = { "Content-Type": "application/json" };
  const meta = csrfMeta();
  if (body !== undefined && meta) headers["X-CSRF-Token"] = meta.content;

  const r = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin",
    headers,
    body: body === undefined ? undefined : JSON.stringify(body)
  });

  let d = {};
  try {
    d = await r.json();
  } catch (e) {}

  return [r, d];
}

async function api(path, body) {
  let [r, d] = await send(path, body);

  // The token can go stale (login in another tab, server restart). The
  // server rejected the request before acting, so one retry is safe.
  if (r.status === 403 && d.code === "csrf" && csrfMeta()) {
    const [fresh, data] = await send("/api/csrf");
    if (fresh.ok) {
      csrfMeta().content = data.token;
      [r, d] = await send(path, body);
    }
  }

  if (!r.ok) {
    throw new Error(d.error || "Something went wrong. Please try again.");
  }

  return d;
}

// Mobile navigation
const menu = $(".menu");
if (menu) {
  menu.addEventListener("click", () => {
    const nav = $("#nav");
    if (!nav) return;
    const open = nav.classList.toggle("open");
    menu.setAttribute("aria-expanded", String(open));
  });
}

// Authentication
let me = null;

async function loadMe() {
  try {
    me = await api("/api/me");
  } catch (e) {
    me = null;
  }

  const box = $("#auth-links");

  if (box && me) {
    box.textContent = "";

    const dashboardLink = document.createElement("a");
    dashboardLink.href = "/dashboard";
    dashboardLink.textContent = "Dashboard";

    const logoutLink = document.createElement("a");
    logoutLink.href = "#";
    logoutLink.textContent = "Log out";

    logoutLink.addEventListener("click", async e => {
      e.preventDefault();
      logoutLink.textContent = "Logging out...";

      try {
        await api("/api/logout", {});
        location.href = "/";
      } catch (err) {
        logoutLink.textContent = "Log out";
        alert(err.message);
      }
    });

    box.append(dashboardLink, logoutLink);
  }

  return me;
}

// Form handling
function form(id, path, onOk, build) {
  const f = $(id);
  if (!f) return;

  let busy = false;

  f.addEventListener("submit", async e => {
    e.preventDefault();
    if (busy) return;
    busy = true;

    const msg = $(".msg", f);
    const btn = $("button[type=submit]", f);

    if (msg) {
      msg.textContent = "";
      msg.className = "msg";
    }

    // Buttons with data-loading show that text while the request runs.
    const loading = btn && btn.getAttribute("data-loading");
    const label = loading && btn.textContent;
    if (btn) btn.disabled = true;
    if (loading) btn.textContent = loading;

    try {
      const data = await api(path, build(new FormData(f)));
      await onOk(data, f, msg);
    } catch (err) {
      if (msg) {
        msg.textContent = err.message;
        msg.className = "msg";
      } else {
        alert(err.message);
      }
    } finally {
      busy = false;
      if (btn) btn.disabled = false;
      if (loading) btn.textContent = label;
    }
  });
}

const fd = (data, keys) =>
  Object.fromEntries(keys.map(k => [k, data.get(k) || ""]));

// Google sign-in result, sent back by the server as /login?google=...
const GOOGLE_MESSAGES = {
  failed: "Google sign-in failed. Please try again or log in with email.",
  link_required:
    "An account with this email already exists. Log in with your email and password."
};

function showGoogleMessage() {
  const f = $("#login-form");
  if (!f) return;
  const code = new URLSearchParams(location.search).get("google");
  if (Object.prototype.hasOwnProperty.call(GOOGLE_MESSAGES, code)) {
    $(".msg", f).textContent = GOOGLE_MESSAGES[code];
  }
}
showGoogleMessage();

// Login
form(
  "#login-form",
  "/api/login",
  () => {
    location.href = "/dashboard";
  },
  data => fd(data, ["email", "password"])
);

// Register
form(
  "#register-form",
  "/api/register",
  () => {
    location.href = "/dashboard";
  },
  data => ({
    ...fd(data, ["email", "password"]),
    agree: data.get("agree") === "on"
  })
);

// Contact
form(
  "#contact-form",
  "/api/contact",
  (_, f, msg) => {
    f.reset();

    if (msg) {
      msg.className = "msg ok";
      msg.textContent = "Message sent. We'll reply by email.";
    }
  },
  data => fd(data, ["name", "email", "message"])
);

// Usage display
function setUsage(u) {
  const text = $("#usage-text");
  const bar = $("#usage-bar");

  if (text) {
    text.textContent =
      `${u.used} of ${u.limit} ${u.plan === "pro" ? "Pro" : "Free"} ` +
      `generations used. Resets ${u.resets}.`;
  }

  if (bar) {
    const percent = u.limit > 0
      ? Math.min(100, (u.used / u.limit) * 100)
      : 0;

    bar.style.width = percent + "%";
  }
}

function enableSubmit(id) {
  const button = $(`${id} button[type=submit]`);
  if (button) button.disabled = false;
}

// History item
function item(g) {
  const w = document.createElement("div");
  w.className = "item";

  const meta = document.createElement("div");
  meta.className = "meta";

  meta.textContent =
    `${g.platform}, ${g.tone}, ${g.locale}, ` +
    `${new Date(g.created * 1000).toLocaleString()}. ` +
    `Brief: ${g.topic}`;

  const output = document.createElement("pre");
  output.textContent = g.output;

  w.append(meta, output);
  return w;
}

// Dashboard
async function dashboard() {
  if (!me) {
    location.href = "/login";
    return;
  }

  if (me.usage) setUsage(me.usage);

  const history = $("#history");

  if (history) {
    try {
      const data = await api("/api/history");

      if (data.items && data.items.length) {
        history.textContent = "";
        data.items.forEach(g => history.append(item(g)));
      }
    } catch (err) {
      history.textContent = "Could not load history. Please refresh.";
    }
  }

  form(
    "#gen-form",
    "/api/generate",
    (data, f) => {
      const post = $("#post");
      const result = $("#result");

      if (post) post.textContent = data.post;
      if (result) result.hidden = false;
      if (data.usage) setUsage(data.usage);

      if (history) {
        if (!history.querySelector(".item")) {
          history.textContent = "";
        }

        history.prepend(item({
          platform: f.elements.platform.value,
          tone: f.elements.tone.value,
          locale: f.elements.locale.value,
          created: Date.now() / 1000,
          topic:
            `[${f.elements.content_type.value}] ` +
            f.elements.topic.value,
          output: data.post
        }));
      }
    },
    data => ({
      ...fd(data, [
        "topic",
        "audience",
        "platform",
        "tone",
        "locale",
        "content_type"
      ]),
      variations: Number(data.get("variations") || 1)
    })
  );

  enableSubmit("#gen-form");

  // Copy generated content
  const copyButton = $("#copy");

  if (copyButton) {
    copyButton.addEventListener("click", async () => {
      const post = $("#post");
      if (!post) return;

      const content = post.textContent;

      try {
        if (navigator.clipboard && window.isSecureContext) {
          await navigator.clipboard.writeText(content);
        } else {
          const temp = document.createElement("textarea");
          temp.value = content;
          document.body.appendChild(temp);
          temp.select();
          document.execCommand("copy");
          temp.remove();
        }

        copyButton.textContent = "Copied!";

        setTimeout(() => {
          copyButton.textContent = "Copy content";
        }, 1800);
      } catch (err) {
        copyButton.textContent = "Copy failed";
      }
    });
  }
}

// Content Studio
function contentStudio() {
  if (!me) {
    location.href = "/login";
    return;
  }

  if (me.usage) setUsage(me.usage);

  const tool = $("#content-form [name=tool]");
  const showLength = () => {
    $("#length-field").hidden = tool.value !== "script";
  };
  tool.addEventListener("change", showLength);
  showLength();

  form(
    "#content-form",
    "/api/content",
    data => {
      $("#content-output").textContent = data.output;
      $("#content-result").hidden = false;
      $("#content-copy").textContent = "Copy content";
      setUsage(data.usage);
    },
    data => ({
      ...fd(data, ["tool", "topic", "audience", "language", "tone"]),
      length: Number(data.get("length"))
    })
  );

  enableSubmit("#content-form");

  const copy = $("#content-copy");
  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("#content-output").textContent);
      copy.textContent = "Copied!";
    } catch (err) {
      copy.textContent = "Copy failed. Press and hold the text.";
    }
  });
}

// SEO Studio
const SEO_FIELDS = {
  keywords: ["Website SEO", "AI Keyword Research", "topic country niche"],
  meta: ["Website SEO", "Meta Title & Description", "topic keyword page_type"],
  outline: ["Website SEO", "Blog Outline", "topic keyword audience length"],
  optimize: ["Website SEO", "Content Optimizer", "keyword audience content"],
  yt_title: ["YouTube SEO", "Title Generator", "topic audience country tone"],
  yt_description: ["YouTube SEO", "Description Generator", "topic keyword details"],
  yt_tags: ["YouTube SEO", "Tags Generator", "topic keyword niche"],
  yt_analyze: ["YouTube SEO", "SEO Analyzer", "title description tags thumbnail"]
};
const SEO_LABELS = {
  topic: ["Topic", 500], country: ["Target country"], niche: ["Niche (optional)", 120],
  keyword: ["Main keyword", 120], page_type: ["Page type", 80],
  audience: ["Target audience", 120], length: ["Article length"],
  content: ["Your content", 5000], tone: ["Tone"], details: ["Video details", 1500],
  title: ["Video title", 100], description: ["Video description", 5000],
  tags: ["Video tags", 500], thumbnail: ["Thumbnail description (optional)", 300]
};
const SEO_OPTIONS = {
  country: ["United States", "United Kingdom", "Canada", "Australia", "India"],
  tone: ["Friendly", "Professional", "Witty", "Inspirational", "Direct"],
  length: ["Short", "Medium", "Long"]
};
function cleanSeoOutput(text) {
  return String(text || "").replace(/^#{1,6}[ \t]+/gm, "");
}
function seoSection(text, name) {
  const part = text.split("## " + name)[1] || "";
  const line = part.split("\n").map(s => s.trim()).find(Boolean) || "";
  return line.replace(/^(\d+[.)]|[-*])\s*/, "").replace(/\*\*/g, "");
}

function seoStudio() {
  if (!me) {
    location.href = "/login";
    return;
  }
  if (me.usage) setUsage(me.usage);

  const f = $("#seo-form");
  const tool = f.elements.tool;
  const button = $("button[type=submit]", f);
  const msg = $(".msg", f);
  const copy = $("#seo-copy");

  const fields = () => {
    const box = $("#seo-fields");
    box.textContent = "";
    for (const key of SEO_FIELDS[tool.value][2].split(" ")) {
      const [text, max] = SEO_LABELS[key];
      const label = document.createElement("label");
      const input = document.createElement(
        SEO_OPTIONS[key] ? "select" : max > 200 ? "textarea" : "input");
      input.name = key;
      if (SEO_OPTIONS[key]) {
        SEO_OPTIONS[key].forEach(o => input.add(new Option(o)));
      } else {
        input.maxLength = max;
        if (max > 200) input.rows = 4;
      }
      label.append(text, input);
      box.append(label);
    }
  };

  const section = name => {
    tool.textContent = "";
    for (const [id, spec] of Object.entries(SEO_FIELDS)) {
      if (spec[0] === name) tool.add(new Option(spec[1], id));
    }
    document.querySelectorAll("[data-section]").forEach(b => {
      const on = b.dataset.section === name;
      b.classList.toggle("ghost", !on);
      b.setAttribute("aria-pressed", String(on));
    });
    fields();
  };

  document.querySelectorAll("[data-section]").forEach(b =>
    b.addEventListener("click", () => section(b.dataset.section)));
  tool.addEventListener("change", fields);
  section("Website SEO");

  let busy = false;
  f.addEventListener("submit", async e => {
    e.preventDefault();
    if (busy) return;
    busy = true;
    const used = tool.value;
    msg.textContent = "";
    button.disabled = true;
    button.textContent = "Generating...";
    $("#seo-result").hidden = true;

    try {
      const data = await api("/api/seo", Object.fromEntries(new FormData(f)));
      const meta = used === "meta";
      $("#seo-output").textContent = cleanSeoOutput(data.output);
      $("#seo-preview").hidden = !meta;
      if (meta) {
        $("#seo-p-title").textContent = seoSection(data.output, "Titles");
        $("#seo-p-slug").textContent = "example.com/" + seoSection(data.output, "URL Slug").replace(/^\//, "");
        $("#seo-p-desc").textContent = seoSection(data.output, "Meta Descriptions");
      }
      $("#seo-result").hidden = false;
      copy.textContent = "Copy content";
      setUsage(data.usage);
    } catch (err) {
      msg.textContent = err.message;
    } finally {
      busy = false;
      button.disabled = false;
      button.textContent = "Generate with AI";
    }
  });

  button.disabled = false;  // the handler is ready

  copy.addEventListener("click", async () => {
    try {
      await navigator.clipboard.writeText($("#seo-output").textContent);
      copy.textContent = "Copied!";
    } catch (err) {
      copy.textContent = "Copy failed. Press and hold the text.";
    }
  });
}

// Brand Voice
async function savedBrand() {
  try {
    return (await api("/api/brand")).profile;
  } catch (err) {
    return null;
  }
}

// Pre-select the saved tone and language; the user's own choice always wins.
async function useBrandDefaults(selector) {
  const f = $(selector);
  if (!f) return;
  const chosen = {};
  f.addEventListener("change", e => {
    if (["tone", "language", "locale"].includes(e.target.name)) {
      chosen[e.target.name] = e.target.value;
    }
  });

  const profile = await savedBrand();
  if (!profile) return;

  const apply = () => {
    for (const name of ["tone", "language", "locale"]) {
      const select = f.elements[name];
      const value = Object.prototype.hasOwnProperty.call(chosen, name)
        ? chosen[name]
        // Marketing Writer calls the saved language "locale" (Market).
        : profile[name === "locale" ? "language" : name];
      if (select && [...select.options].some(o => o.value === value)) {
        select.value = value;
      }
    }
  };
  apply();

  // SEO Studio rebuilds some menus when the tool or section changes.
  f.addEventListener("change", e => {
    if (e.target.name === "tool") apply();
  });
  document.querySelectorAll("[data-section]").forEach(b =>
    b.addEventListener("click", apply));
}

async function brandVoice() {
  if (!me) {
    location.href = "/login";
    return;
  }
  const f = $("#brand-form");
  const button = $("button[type=submit]", f);
  const msg = $(".msg", f);
  const status = $("#brand-status");
  const remove = $("#brand-delete");
  const removeBox = $("#brand-delete-box");
  // Only one save or delete may run at a time.
  let busy = false;
  const setBusy = value => {
    busy = button.disabled = remove.disabled = value;
  };

  f.addEventListener("submit", async e => {
    e.preventDefault();
    if (busy) return;
    msg.textContent = status.textContent = "";
    setBusy(true);
    try {
      await api("/api/brand", Object.fromEntries(new FormData(f)));
      status.textContent = "Brand voice saved.";
      removeBox.hidden = false;
    } catch (err) {
      msg.textContent = err.message;
    } finally {
      setBusy(false);
    }
  });

  remove.addEventListener("click", async () => {
    if (busy || !confirm("Delete your saved brand voice? This cannot be undone.")) return;
    msg.textContent = status.textContent = "";
    setBusy(true);
    try {
      await api("/api/brand/delete", { confirm: true });
      f.reset();
      removeBox.hidden = true;
      status.textContent = "Brand voice deleted.";
    } catch (err) {
      msg.textContent = err.message;
    } finally {
      setBusy(false);
    }
  });

  // Saving stays off until loading ends, so it cannot wipe a saved profile.
  try {
    const { profile } = await api("/api/brand");
    for (const [name, value] of Object.entries(profile || {})) {
      if (f.elements[name]) f.elements[name].value = value || "";
    }
    button.disabled = false;
    removeBox.hidden = !profile;
  } catch (err) {
    msg.textContent = "Could not load your brand voice. Please refresh.";
  }
}

// Start page
loadMe().then(() => {
  if (document.body.dataset.page === "brand-voice") {
    brandVoice();
  }
  if (document.body.dataset.page === "dashboard") {
    dashboard();
    useBrandDefaults("#gen-form");
  }
  if (document.body.dataset.page === "content-studio") {
    contentStudio();
    useBrandDefaults("#content-form");
  }
  if (document.body.dataset.page === "seo-studio") {
    seoStudio();
    useBrandDefaults("#seo-form");
  }
});
