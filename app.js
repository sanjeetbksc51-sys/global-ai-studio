
const $ = (s, r = document) => r.querySelector(s);

async function api(path, body) {
  const r = await fetch(path, {
    method: body === undefined ? "GET" : "POST",
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    body: body === undefined ? undefined : JSON.stringify(body)
  });

  let d = {};
  try {
    d = await r.json();
  } catch (e) {}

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

  f.addEventListener("submit", async e => {
    e.preventDefault();

    const msg = $(".msg", f);
    const btn = $("button[type=submit]", f);

    if (msg) {
      msg.textContent = "";
      msg.className = "msg";
    }

    if (btn) btn.disabled = true;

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
      if (btn) btn.disabled = false;
    }
  });
}

const fd = (data, keys) =>
  Object.fromEntries(keys.map(k => [k, data.get(k) || ""]));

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
      `${u.used} of ${u.limit} free posts used. Resets ${u.resets}.`;
  }

  if (bar) {
    const percent = u.limit > 0
      ? Math.min(100, (u.used / u.limit) * 100)
      : 0;

    bar.style.width = percent + "%";
  }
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

// Start page
loadMe().then(() => {
  if (document.body.dataset.page === "dashboard") {
    dashboard();
  }
  if (document.body.dataset.page === "content-studio") {
    contentStudio();
  }
});
