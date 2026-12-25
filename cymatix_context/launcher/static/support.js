/*
 * Cymatix Launcher — Support tab (only in `cymatix-rs launcher`).
 *
 * Asks /api/support/* for a bug report and for the packet trace. The report is
 * handed to the browser as a download; nothing is sent anywhere. All text is
 * set as textContent.
 */

(function () {
  "use strict";

  const view = document.getElementById("support-view");
  if (!view) return;

  const $ = (name) => view.querySelector("[data-support-" + name + "]");
  let busy = false;

  function line(text, className) {
    const p = document.createElement("p");
    p.textContent = text;
    if (className) p.className = className;
    return p;
  }

  async function call(method, path, body) {
    const options = { method, credentials: "same-origin", headers: {} };
    if (method !== "GET") {
      options.headers = { "X-Cymatix-Action": "1", "Content-Type": "application/json" };
      options.body = JSON.stringify(body);
    }
    const resp = await fetch("/api/support" + path, options);
    let answer = {};
    try { answer = await resp.json(); } catch (_e) { /* no JSON */ }
    if (!resp.ok) throw new Error(answer.message || answer.error || "HTTP " + resp.status);
    return answer;
  }

  // ── the trace ──────────────────────────────────────────────────────

  function inWords(recording, level) {
    if (!recording) return "off: nothing is recorded";
    return level === "full"
      ? "full: questions and texts of documents are recorded"
      : "on: ids, keyed hashes, ranks and times are recorded, never a text";
  }

  function serverInWords(server) {
    if (!server) return "It is not running.";
    if (server.has_other_settings) return "It runs with other settings.";
    if (server.is_python) return "It is the Python version, which goes by the settings it was started with.";
    return "It has the trace " + inWords(server.recording, server.level) + ".";
  }

  async function showTrace() {
    const box = $("trace");
    try {
      const now = await call("GET", "/trace");
      const size = (now.bytes / 1048576).toFixed(1);
      box.replaceChildren(
        line("The trace is " + inWords(now.recording, now.level) + "."),
        line("The server: " + serverInWords(now.server), "muted"),
        line(now.files + " files, " + size + " MB in " + now.folder, "muted path-value"),
        line("Settings: " + now.settings, "muted path-value")
      );
      const is = !now.recording ? "off" : now.level === "full" ? "full" : "on";
      view.querySelectorAll("[data-support-to]").forEach((b) => {
        b.setAttribute("aria-pressed", String(b.getAttribute("data-support-to") === is));
      });
    } catch (err) {
      box.replaceChildren(line("The trace cannot be shown: " + err.message, "muted"));
    }
  }

  async function turn(to) {
    if (to === "full" && !window.confirm(
      "Record questions and the texts of documents in a file on this computer?\n\n" +
      "Switching it off later does not delete what was written.")) return;
    const status = $("trace-status");
    status.textContent = "Changing the settings…";
    try {
      const done = await call("POST", "/trace", { to });
      status.textContent = done.server;
    } catch (err) {
      status.textContent = err.message;
    }
    await showTrace();
  }

  // ── the report ─────────────────────────────────────────────────────

  function download(name, text) {
    const url = URL.createObjectURL(new Blob([text], { type: "application/json" }));
    const link = document.createElement("a");
    link.href = url;
    link.download = name;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 60000);
  }

  async function report() {
    const asked = { packet_id: $("packet").value };
    if ($("private").checked) {
      asked.private = true;
      ["question", "answer", "expected"].forEach((name) => { asked[name] = $(name).value; });
    }
    const box = $("result");
    box.replaceChildren(line("Looking at the settings, the store and the logs…", "muted"));
    try {
      const made = await call("POST", "/report", asked);
      download(made.file_name, made.text);
      const list = document.createElement("ul");
      made.summary.forEach((part) => {
        const item = document.createElement("li");
        item.textContent = part;
        list.append(item);
      });
      const again = document.createElement("button");
      again.type = "button";
      again.className = "btn btn--mini";
      again.textContent = "Download again";
      again.addEventListener("click", () => download(made.file_name, made.text));
      const read = document.createElement("details");
      const title = document.createElement("summary");
      title.textContent = "Read what is in it";
      const text = document.createElement("pre");
      text.className = "support-text";
      text.textContent = made.text;
      read.append(title, text);
      box.replaceChildren(
        line(made.file_name),
        line(made.private
          ? "It is PRIVATE: do not post it in public."
          : "It is safe to share: attach it to the issue.", made.private ? "support-warning" : ""),
        list,
        ...made.notes.map((note) => line("Note: " + note, "muted")),
        again,
        read
      );
    } catch (err) {
      box.replaceChildren(line("No report was made: " + err.message, "support-warning"));
    }
  }

  $("private").addEventListener("change", () => {
    $("private-fields").hidden = !$("private").checked;
  });

  view.addEventListener("click", async (ev) => {
    const button = ev.target instanceof Element ? ev.target.closest("[data-support-act]") : null;
    if (!button || busy) return;
    busy = true;
    const buttons = view.querySelectorAll("[data-support-act]");
    buttons.forEach((b) => { b.disabled = true; });
    try {
      if (button.getAttribute("data-support-act") === "report") await report();
      else await turn(button.getAttribute("data-support-to"));
    } finally {
      busy = false;
      buttons.forEach((b) => { b.disabled = false; });
    }
  });

  document.addEventListener("cymatix:tab-changed", (ev) => {
    if (ev.detail && ev.detail.tab === "support") showTrace();
  });
  // launcher.js may have restored the tab before this script ran.
  if (!view.hidden) showTrace();
})();
