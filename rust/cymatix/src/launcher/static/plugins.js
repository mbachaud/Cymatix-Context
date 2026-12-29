/*
 * Cymatix Launcher — Plugins page.
 *
 * Lives in #plugins-view, outside #panels, so the dashboard's 2 s panel
 * poll never replaces it; this script owns its state and re-renders from
 * /api/plugin-manager/* only when the tab opens or an action finishes.
 * Catalog text comes from the network and is only ever set as textContent.
 */

(function () {
  "use strict";

  const view = document.getElementById("plugins-view");
  if (!view) return;

  const API = "/api/plugin-manager";
  const bridge = window.cymatix || null;
  const $ = (sel) => view.querySelector(sel);

  let state = null;
  let catalog = null;
  let busy = false;
  let signin = null; // { userCode, verifyUrl, timer, intervalMs }

  function el(tag, attrs, text) {
    const node = document.createElement(tag);
    Object.entries(attrs || {}).forEach(([k, v]) => {
      if (v === undefined || v === null || v === false) return;
      if (k === "className") node.className = v;
      else node.setAttribute(k, v === true ? "" : String(v));
    });
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function button(label, act, data) {
    const b = el("button", { type: "button", className: "btn btn--mini", "data-pm-act": act }, label);
    Object.entries(data || {}).forEach(([k, v]) => b.setAttribute("data-pm-" + k, v));
    if (busy) b.disabled = true;
    return b;
  }

  // An http(s) link that opens outside the app (Electron routes it to the
  // system browser; a plain browser opens a new tab).
  function externalLink(label, href) {
    const safe = /^https?:\/\//i.test(href || "") ? href : "#";
    return el("a", { href: safe, target: "_blank", rel: "noopener noreferrer", className: "btn btn--mini" }, label);
  }

  function setStatus(msg) {
    const s = $("[data-pm-status]");
    if (s) s.textContent = msg || "";
  }

  async function call(method, path) {
    const headers = method === "GET" ? {} : { "X-Cymatix-Action": "1" };
    const resp = await fetch(API + path, { method, headers, credentials: "same-origin" });
    let body = null;
    try { body = await resp.json(); } catch (_e) { body = null; }
    return { ok: resp.ok, status: resp.status, body: body || {} };
  }

  // ── rendering ──────────────────────────────────────────────────────

  function renderRestart() {
    const box = $("[data-pm-restart]");
    if (!box) return;
    box.hidden = !(state && state.restart_required);
    const hasBridge = Boolean(bridge && bridge.restartEngine);
    view.querySelectorAll("[data-pm-needs-bridge]").forEach((n) => { n.hidden = !hasBridge; });
    view.querySelectorAll("[data-pm-no-bridge]").forEach((n) => { n.hidden = hasBridge; });
  }

  function renderAccount() {
    const box = $("[data-pm-account]");
    if (!box || !state) return;
    box.replaceChildren();
    const acct = state.account || {};
    if (acct.error) {
      box.append(el("p", { className: "muted" }, "Sign-in is unavailable: " + acct.error));
      return;
    }
    if (!acct.keyring) {
      box.append(el("p", { className: "muted" }, acct.keyring_error || "No OS keyring is available, so you cannot sign in."));
      return;
    }
    if (acct.signed_in) {
      box.append(el("p", null, "Signed in as " + (acct.email || "your Cymatix account") + "."));
      box.append(button("Sign out", "signout"));
      return;
    }
    const pending = signin || (acct.pending ? { userCode: acct.pending.userCode, verifyUrl: acct.pending.verifyUrl } : null);
    if (pending) {
      box.append(el("p", null, "Approve this sign-in in your browser. Your code:"));
      box.append(el("p", { className: "plugins-code" }, pending.userCode));
      const row = el("div", { className: "plugins-actions" });
      row.append(externalLink("Open the sign-in page", pending.verifyUrl), button("Cancel", "signin-cancel"));
      box.append(row);
      box.append(el("p", { className: "muted path-value" }, pending.verifyUrl));
      return;
    }
    box.append(el("p", { className: "muted" },
      "Cymatix works fully without an account. Sign in to install add-ons that need one, such as Cymatix Pro."));
    box.append(button("Sign in to Cymatix", "signin"));
  }

  const SOURCE_LABEL = { entry_point: "pip", directory: "plugin folder" };
  const PENDING_LABEL = {
    install: "installed, restart to load", update: "updated, restart to load",
    uninstall: "removed, restart to unload", enable: "enabled, restart to load",
    disable: "disabled, restart to unload",
  };

  function renderInstalled() {
    const box = $("[data-pm-installed]");
    if (!box || !state) return;
    box.replaceChildren();
    const rows = state.installed || [];
    if (!state.plugins_enabled) {
      box.append(el("p", { className: "muted" }, "Plugins are turned off ([plugins] enabled = false)."));
    }
    if (!rows.length) {
      box.append(el("p", { className: "muted" }, "No plugins installed. Cymatix works fully without any."));
    }
    rows.forEach((r) => {
      const row = el("div", { className: "plugins-row", "data-plugin": r.name });
      const head = el("div", { className: "plugins-row__head" });
      head.append(el("strong", null, r.name), el("span", { className: "muted" }, " " + r.version));
      head.append(el("span", { className: "plugins-badge" }, SOURCE_LABEL[r.source] || r.source));
      head.append(el("span", { className: "plugins-badge" }, r.signed ? "signed" : "unsigned"));
      head.append(el("span", { className: "plugins-badge plugins-badge--" + r.status }, r.status));
      row.append(head);
      if (r.pending) row.append(el("p", { className: "plugins-pending" }, PENDING_LABEL[r.pending] || r.pending));
      else if (r.reason) row.append(el("p", { className: "muted" }, r.reason));
      const actions = el("div", { className: "plugins-actions" });
      actions.append(r.enabled
        ? button("Disable", "disable", { name: r.name })
        : button("Enable", "enable", { name: r.name }));
      if (r.source === "directory") {
        if (r.uninstallable) actions.append(button("Uninstall", "uninstall", { name: r.name }));
      } else {
        actions.append(el("span", { className: "muted" }, "Installed with pip; remove it with pip."));
      }
      (r.panels || []).forEach((p) => actions.append(button("Open " + p.title, "open-panel", { panel: p.id })));
      row.append(actions);
      box.append(row);
    });
    const paths = $("[data-pm-paths]");
    if (paths) {
      paths.textContent = "Plugin folder: " + (state.plugin_dir || "not set") +
        " · settings: " + (state.config_path || "cymatix.toml");
    }
  }

  function renderAvailable() {
    const box = $("[data-pm-available]");
    if (!box) return;
    box.replaceChildren();
    if (!catalog) {
      box.append(el("p", { className: "muted" }, "Loading the catalog…"));
      return;
    }
    if (catalog.error) {
      box.append(el("p", { className: "muted" }, "The plugin catalog is unavailable: " + catalog.error));
      return;
    }
    if (state && state.trusted_publishers === 0) {
      box.append(el("p", { className: "muted" },
        "This build trusts no plugin publisher yet, so every download will fail verification and be refused."));
    }
    const items = catalog.plugins || [];
    if (!items.length) box.append(el("p", { className: "muted" }, "No plugins are listed right now."));
    items.forEach((p) => {
      const row = el("div", { className: "plugins-row", "data-plugin": p.name });
      const head = el("div", { className: "plugins-row__head" });
      head.append(el("strong", null, p.title), el("span", { className: "muted" }, " " + p.version));
      if (p.requires) head.append(el("span", { className: "plugins-badge" }, p.requires === "pro" ? "Pro" : p.requires));
      row.append(head);
      if (p.summary) row.append(el("p", { className: "muted" }, p.summary));
      const actions = el("div", { className: "plugins-actions" });
      switch (p.action) {
        case "install": actions.append(button("Install", "install", { name: p.name })); break;
        case "update": actions.append(button("Update to " + p.version, "install", { name: p.name })); break;
        case "installed": actions.append(el("span", { className: "muted" }, "Installed")); break;
        case "installed_pip": actions.append(el("span", { className: "muted" }, "Installed with pip")); break;
        case "sign_in": actions.append(button("Sign in to install", "signin")); break;
        case "get_pro":
          actions.append(externalLink("Get Pro", catalog.pricing_url || (state && state.pricing_url)));
          actions.append(button("Check again", "install", { name: p.name }));
          break;
        case "no_program":
          actions.append(el("span", { className: "muted" }, "Not available for this computer"));
          break;
        case "needs_core":
          actions.append(el("span", { className: "muted" }, "Needs Cymatix " + p.min_core + " or newer"));
          break;
        default: break;
      }
      row.append(actions);
      box.append(row);
    });
  }

  function render() {
    renderRestart();
    renderAccount();
    renderInstalled();
    renderAvailable();
  }

  // ── data ───────────────────────────────────────────────────────────

  async function loadState() {
    try {
      const r = await call("GET", "/state");
      if (r.ok) state = r.body;
    } catch (_e) {
      setStatus("Could not reach Cymatix.");
    }
  }

  async function loadCatalog(refresh) {
    try {
      const r = await call("GET", "/catalog" + (refresh ? "?refresh=1" : ""));
      catalog = r.ok ? r.body : { error: "HTTP " + r.status, plugins: [] };
    } catch (_e) {
      catalog = { error: "could not reach Cymatix", plugins: [] };
    }
  }

  async function refreshAll(refreshCatalog) {
    await loadState();
    // A sign-in started before this page loaded (reload, restart of the
    // window): keep polling for it.
    const pend = state && state.account && state.account.pending;
    if (pend && !signin) {
      signin = { userCode: pend.userCode, verifyUrl: pend.verifyUrl, intervalMs: 2000, timer: null };
      scheduleSigninPoll();
    }
    render();
    await loadCatalog(refreshCatalog);
    render();
  }

  // ── sign-in ────────────────────────────────────────────────────────

  function stopSigninPoll() {
    if (signin && signin.timer) clearTimeout(signin.timer);
    signin = null;
  }

  function scheduleSigninPoll() {
    if (!signin) return;
    signin.timer = setTimeout(pollSignin, signin.intervalMs);
  }

  async function pollSignin() {
    if (!signin) return;
    let r;
    try {
      r = await call("POST", "/account/signin/poll");
    } catch (_e) {
      scheduleSigninPoll();
      return;
    }
    const st = r.body.status;
    if (st === "pending") { scheduleSigninPoll(); return; }
    stopSigninPoll();
    if (st === "approved") setStatus("Signed in" + (r.body.email ? " as " + r.body.email : "") + ".");
    else if (st === "expired") setStatus("The sign-in request expired. Try again.");
    else if (st === "denied") setStatus("The sign-in was declined.");
    else setStatus(r.body.message || "Sign-in failed.");
    await refreshAll(false);
  }

  async function startSignin() {
    stopSigninPoll();
    setStatus("Starting sign-in…");
    const r = await call("POST", "/account/signin/start");
    if (!r.ok) {
      setStatus(r.body.message || "Could not start sign-in (HTTP " + r.status + ").");
      return;
    }
    signin = {
      userCode: r.body.userCode,
      verifyUrl: r.body.verifyUrl,
      intervalMs: Math.max(2000, (Number(r.body.interval) || 0) * 1000),
      timer: null,
    };
    setStatus("");
    renderAccount();
    // Electron opens this in the system browser; a browser may block the
    // pop-up after an await, so the link and code stay on the page too.
    try { window.open(signin.verifyUrl, "_blank", "noopener,noreferrer"); } catch (_e) { /* link stays */ }
    scheduleSigninPoll();
  }

  // ── actions ────────────────────────────────────────────────────────

  async function act(action, name) {
    const r = await call("POST", "/plugins/" + encodeURIComponent(name) + "/" + action);
    if (r.ok) {
      const verb = { install: "Installed", enable: "Enabled", disable: "Disabled", uninstall: "Uninstalled" }[action];
      setStatus(verb + " " + name + (r.body.version ? " " + r.body.version : "") + ". Restart to apply.");
    } else if (r.body.error === "no_entitlement") {
      setStatus("Your account does not include " + name + ". Get Pro, then choose Check again.");
    } else {
      setStatus(r.body.message || r.body.error || ("Failed (HTTP " + r.status + ")."));
    }
    await refreshAll(false);
  }

  function openPanel(id) {
    const overview = document.querySelector("[data-tab='overview']");
    if (overview) overview.click();
    setTimeout(() => {
      const target = document.getElementById(id);
      if (target && target.scrollIntoView) target.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 50);
  }

  view.addEventListener("click", async (ev) => {
    const target = ev.target instanceof Element ? ev.target.closest("[data-pm-act]") : null;
    if (!target || busy) return;
    const action = target.getAttribute("data-pm-act");
    const name = target.getAttribute("data-pm-name") || "";
    if (action === "open-panel") { openPanel(target.getAttribute("data-pm-panel") || ""); return; }
    if (action === "restart") {
      if (bridge && bridge.restartEngine) {
        setStatus("Restarting Cymatix…");
        bridge.restartEngine().catch((err) => setStatus("Could not restart: " + err));
      }
      return;
    }
    if (action === "uninstall" && !window.confirm("Uninstall " + name + "?")) return;
    if (action === "signout" && !window.confirm("Sign out of your Cymatix account on this computer?")) return;
    busy = true;
    render();
    try {
      if (action === "signin") await startSignin();
      else if (action === "signin-cancel") {
        stopSigninPoll();
        await call("POST", "/account/signin/cancel");
        await refreshAll(false);
      } else if (action === "signout") {
        stopSigninPoll();
        const r = await call("POST", "/account/signout");
        setStatus(r.ok ? "Signed out." : (r.body.message || "Could not sign out."));
        await refreshAll(false);
      } else if (action === "refresh-catalog") {
        catalog = null;
        render();
        await refreshAll(true);
      } else if (["install", "enable", "disable", "uninstall"].indexOf(action) !== -1) {
        if (action === "install") setStatus("Downloading and verifying " + name + "…");
        await act(action, name);
      }
    } catch (_e) {
      setStatus("Could not reach Cymatix.");
    } finally {
      busy = false;
      render();
    }
  });

  let loadedOnce = false;
  function onShown() {
    refreshAll(false);
    loadedOnce = true;
  }
  document.addEventListener("cymatix:tab-changed", (ev) => {
    if (ev.detail && ev.detail.tab === "plugins") onShown();
  });
  // launcher.js may have restored the tab before this script ran.
  if (!view.hidden && !loadedOnce) onShown();
})();
