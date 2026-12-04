/*
 * Cymatix Launcher — EnterpriseRAG-Bench Harness controller.
 *
 * Drives the Benchmark tab inside the Launcher / Desktop (Electron & Tauri)
 * dashboard via /api/bench/* with X-Cymatix-Action: 1 CSRF protection and
 * fetch() + ReadableStream SSE so launcher cookie/bearer auth works cleanly.
 */

(function () {
  "use strict";

  const view = document.getElementById("bench-view");
  if (!view) return;

  const el = (id) => document.getElementById(id);

  const btnBaseline = el("bench-btn-baseline");
  const btnConfigure = el("bench-btn-configure");
  const btnConnected = el("bench-btn-connected");
  const btnCancel = el("bench-btn-cancel");
  const cfgWrap = el("bench-cfg-wrap");
  const connWrap = el("bench-conn-wrap");
  const cfgPanel = el("bench-cfg-panel");
  const cfgClose = el("bench-cfg-close");
  const badge = el("bench-badge");
  const alertBox = el("bench-alert");
  const progressLabel = el("bench-progress-label");
  const progressCount = el("bench-progress-count");
  const barFill = el("bench-bar-fill");
  const logBox = el("bench-log");
  const compareCard = el("bench-compare-card");
  const compareBody = el("bench-compare-body");

  const ACTION_HEADERS = {
    "Content-Type": "application/json",
    "X-Cymatix-Action": "1",
  };

  let sseController = null;
  let logLines = [];
  let suitesCatalog = [];
  const BENCH_TAB_KEY = "cymatix-bench-tab-visible";

  function applyBenchTabVisibility(visible) {
    const show = visible !== false;
    if (document.body) {
      document.body.dataset.benchHidden = show ? "false" : "true";
    }
    document.querySelectorAll("[data-action='bench-tab-toggle']").forEach((box) => {
      if (box instanceof HTMLInputElement) box.checked = show;
    });
    if (!show && !view.hidden) {
      const overviewBtn = document.querySelector("[data-tab='overview']");
      if (overviewBtn && typeof overviewBtn.click === "function") overviewBtn.click();
    }
    try {
      if (window.localStorage) window.localStorage.setItem(BENCH_TAB_KEY, show ? "true" : "false");
    } catch (_err) {
      // Storage optional.
    }
  }

  let initialBenchVisible = true;
  try {
    if (window.localStorage && window.localStorage.getItem(BENCH_TAB_KEY) === "false") {
      initialBenchVisible = false;
    }
  } catch (_err) {
    // Ignore storage failures.
  }
  applyBenchTabVisibility(initialBenchVisible);

  document.addEventListener("change", (ev) => {
    const target = ev.target;
    if (target instanceof HTMLInputElement && target.getAttribute("data-action") === "bench-tab-toggle") {
      applyBenchTabVisibility(target.checked);
    }
  });

  function renderSuites(suites) {
    const sel = el("bench-suite");
    if (!sel || !Array.isArray(suites) || !suites.length) return;
    suitesCatalog = suites;
    const prev = sel.value;
    sel.innerHTML = "";
    for (const s of suites) {
      const opt = document.createElement("option");
      opt.value = s.id;
      const avail = s.available_locally ? "ready" : "needs dataset";
      opt.textContent = `[${s.category}] ${s.name} (~${s.approx_queries}q · ${avail})`;
      sel.appendChild(opt);
    }
    if (prev && suites.some((s) => s.id === prev)) {
      sel.value = prev;
    } else {
      const firstReady = suites.find((s) => s.available_locally) || suites[0];
      if (firstReady) sel.value = firstReady.id;
    }
    syncSuiteMeta(false);
  }

  function syncSuiteMeta(overwritePaths) {
    const sel = el("bench-suite");
    const meta = el("bench-suite-meta");
    if (!sel) return;
    const s = suitesCatalog.find((x) => x.id === sel.value);
    if (!s) return;
    if (meta) {
      const badgeTxt = s.available_locally ? "local dataset ready" : "download from GitHub to run locally";
      meta.innerHTML = `${escapeHtml(s.description)} — <a href="${escapeHtml(s.source_url)}" target="_blank" rel="noopener">${escapeHtml(s.source_repo)}</a> (${badgeTxt})`;
    }
    if (overwritePaths) {
      if (el("bench-queries-path")) el("bench-queries-path").value = s.default_queries_path || "";
      if (el("bench-gold-path")) el("bench-gold-path").value = s.default_gold_path || "";
    }
  }

  function appendLog(line) {
    const ts = new Date().toLocaleTimeString();
    logLines.push(`[${ts}] ${line}`);
    if (logLines.length > 80) logLines = logLines.slice(-80);
    if (logBox) {
      logBox.textContent = logLines.join("\n");
      logBox.scrollTop = logBox.scrollHeight;
    }
  }

  function showAlert(msg, kind) {
    if (!alertBox) return;
    if (!msg) {
      alertBox.hidden = true;
      alertBox.textContent = "";
      return;
    }
    alertBox.hidden = false;
    alertBox.className = `bench-alert bench-alert--${kind || "info"}`;
    alertBox.textContent = msg;
  }

  function fmtMs(v) {
    return typeof v === "number" && v > 0 ? `${v.toFixed(1)} ms` : "—";
  }

  function fmtPct(v) {
    return typeof v === "number" ? `${(v * 100).toFixed(1)}%` : "—";
  }

  function selectedLane() {
    const sel = el("bench-lane");
    return sel && sel.value ? sel.value : null;
  }

  function buildRunPayload() {
    const suiteSel = el("bench-suite");
    const qPath = (el("bench-queries-path")?.value || "").trim();
    const gPath = (el("bench-gold-path")?.value || "").trim();
    const maxQRaw = (el("bench-max-queries")?.value || "").trim();
    const payload = { lane: selectedLane() };
    if (suiteSel && suiteSel.value) payload.suite_id = suiteSel.value;
    if (qPath) payload.queries_path = qPath;
    if (gPath) payload.gold_path = gPath;
    if (maxQRaw) {
      const n = parseInt(maxQRaw, 10);
      if (Number.isFinite(n) && n > 0) payload.max_queries = n;
    }
    return payload;
  }

  function parseHeadersInput(id) {
    const raw = (el(id)?.value || "").trim();
    if (!raw) return {};
    try {
      const parsed = JSON.parse(raw);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        return parsed;
      }
    } catch (_err) {
      throw new Error(`Invalid JSON in custom headers (${id})`);
    }
    throw new Error(`Custom headers (${id}) must be a JSON object`);
  }

  function readSlot(prefix) {
    const model = (el(`${prefix}-model`)?.value || "").trim();
    if (!model) {
      throw new Error(`Model ID is required for ${prefix === "red" ? "Reducer" : "Responder"} slot`);
    }
    const rawAuth = el(`${prefix}-auth-mode`).value;
    return {
      auth_mode: rawAuth === "provider_key" ? "api_key" : rawAuth,
      provider: el(`${prefix}-provider`).value,
      endpoint_url: (el(`${prefix}-url`)?.value || "").trim(),
      model: model,
      credential: (el(`${prefix}-cred`)?.value || "").trim(),
      credential_env: (el(`${prefix}-cred-env`)?.value || "").trim(),
      extra_headers: parseHeadersInput(`${prefix}-headers`),
    };
  }

  function hydrateSlotMeta(prefix, summary) {
    if (!summary) return;
    if (el(`${prefix}-auth-mode`) && summary.auth_mode) {
      el(`${prefix}-auth-mode`).value = summary.auth_mode === "api_key" ? "provider_key" : summary.auth_mode;
    }
    if (el(`${prefix}-provider`) && summary.provider) el(`${prefix}-provider`).value = summary.provider;
    if (el(`${prefix}-url`) && !el(`${prefix}-url`).value && summary.endpoint_url) {
      el(`${prefix}-url`).value = summary.endpoint_url;
    }
    if (el(`${prefix}-model`) && !el(`${prefix}-model`).value && summary.model) {
      el(`${prefix}-model`).value = summary.model;
    }
    if (el(`${prefix}-cred-env`) && !el(`${prefix}-cred-env`).value && summary.credential_env) {
      el(`${prefix}-cred-env`).value = summary.credential_env;
    }
    const hintEl = el(`${prefix}-verify-status`);
    if (hintEl && summary.credential_configured && !hintEl.textContent) {
      hintEl.textContent = `Configured (${summary.credential_hint || "key set"})`;
    }
  }

  function renderComparison(baseline, connected) {
    if (!compareCard || !compareBody) return;
    if (!baseline && !connected) {
      compareCard.hidden = true;
      return;
    }
    compareCard.hidden = false;
    const rows = [];
    if (baseline) {
      rows.push(
        `<div class="bench-compare-col">
          <h3>1st-Pass Baseline (Zero-LLM)</h3>
          <dl>
            <dt>Run ID</dt><dd class="mono">${escapeHtml(baseline.run_id)}</dd>
            <dt>Queries</dt><dd>${baseline.queries_completed} / ${baseline.queries_total}</dd>
            <dt>Retrieval p50 / p95</dt><dd>${fmtMs(baseline.p50_ms)} / ${fmtMs(baseline.p95_ms)}</dd>
            <dt>Recall</dt><dd>${fmtPct(baseline.recall)}</dd>
            <dt>Total time</dt><dd>${baseline.total_s}s</dd>
            <dt>Engine SHA</dt><dd class="mono">${escapeHtml(baseline.engine_sha || "local")}</dd>
          </dl>
        </div>`
      );
    }
    if (connected) {
      const deltaStr =
        typeof connected.recall_delta === "number"
          ? `${connected.recall_delta >= 0 ? "+" : ""}${(connected.recall_delta * 100).toFixed(1)}%`
          : "—";
      rows.push(
        `<div class="bench-compare-col">
          <h3>Connected (Reducer + Responder)</h3>
          <dl>
            <dt>Run ID</dt><dd class="mono">${escapeHtml(connected.run_id)}</dd>
            <dt>Queries / Errors</dt><dd>${connected.queries_completed}/${connected.queries_total} (${connected.errors} err, ${connected.reducer_fallbacks} fallbacks)</dd>
            <dt>Recall (Delta vs Baseline)</dt><dd>${fmtPct(connected.recall_reduced)} (${deltaStr})</dd>
            <dt>Stage p50 (Ret / Red / Ans)</dt><dd>${fmtMs(connected.retrieval_p50_ms)} / ${fmtMs(connected.reducer_p50_ms)} / ${fmtMs(connected.responder_p50_ms)}</dd>
            <dt>Tokens (Prompt / Compl)</dt><dd>${connected.total_prompt_tokens} / ${connected.total_completion_tokens}</dd>
            <dt>Predictions</dt><dd class="mono">${escapeHtml(connected.predictions_path || "—")}</dd>
          </dl>
        </div>`
      );
    }
    compareBody.innerHTML = rows.join("");
  }

  function escapeHtml(s) {
    return String(s ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function applyStatus(st) {
    const running = Boolean(st.running);
    const baselineReady = Boolean(st.baseline_ready);
    const connectorsReady = Boolean(st.connectors_configured);

    if (btnBaseline) btnBaseline.disabled = running;
    if (btnCancel) btnCancel.hidden = !running;

    if (btnConfigure && cfgWrap) {
      const canCfg = baselineReady && !running;
      btnConfigure.disabled = !canCfg;
      cfgWrap.dataset.locked = baselineReady ? "false" : "true";
      cfgWrap.dataset.tooltip = st.baseline_stale_reason || "Need baseline to configure";
      if (!baselineReady && cfgPanel) cfgPanel.hidden = true;
    }

    if (btnConnected && connWrap) {
      const canRunConn = baselineReady && connectorsReady && !running;
      btnConnected.disabled = !canRunConn;
      connWrap.dataset.locked = baselineReady && connectorsReady ? "false" : "true";
      if (!baselineReady) {
        connWrap.dataset.tooltip = st.baseline_stale_reason || "Need baseline to configure";
      } else if (!connectorsReady) {
        connWrap.dataset.tooltip = "Configure reducer & responder connectors first";
      }
    }

    if (badge) {
      if (running) {
        badge.className = "bench-badge bench-badge--running";
        badge.textContent = `Running (${st.active_run?.mode || "bench"})`;
      } else if (baselineReady && connectorsReady) {
        badge.className = "bench-badge bench-badge--ready";
        badge.textContent = "Baseline + Connectors ready";
      } else if (baselineReady) {
        badge.className = "bench-badge bench-badge--unlocked";
        badge.textContent = "Baseline locked — Configure unlocked";
      } else {
        badge.className = "bench-badge bench-badge--locked";
        badge.textContent = st.baseline_stale_reason || "Baseline required";
      }
    }

    if (st.lane_error) {
      showAlert(st.lane_error, "warn");
    }

    if (st.baseline) {
      el("m-ret-p50").textContent = fmtMs(st.baseline.p50_ms);
      el("m-ret-p95").textContent = fmtMs(st.baseline.p95_ms);
      el("m-recall").textContent = fmtPct(st.baseline.recall);
    }
    if (st.last_connected) {
      el("m-red-p50").textContent = fmtMs(st.last_connected.reducer_p50_ms);
      el("m-ans-p50").textContent = fmtMs(st.last_connected.responder_p50_ms);
      el("m-errors").textContent = String(st.last_connected.errors ?? 0);
    }
    if (st.connectors) {
      hydrateSlotMeta("red", st.connectors.reducer_slot);
      hydrateSlotMeta("ans", st.connectors.responder_slot);
    }
    if (st.suites && !suitesCatalog.length) {
      renderSuites(st.suites);
    }
    if (st.active_run) {
      updateProgressFromEvent(st.active_run);
    }
    renderComparison(st.baseline, st.last_connected);
  }

  function updateProgressFromEvent(ev) {
    const done = ev.queries_completed ?? 0;
    const total = ev.queries_total ?? 0;
    const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;
    if (progressCount) progressCount.textContent = `${done} / ${total}`;
    if (barFill) barFill.style.width = `${pct}%`;
    if (typeof ev.p50_ms === "number") el("m-ret-p50").textContent = fmtMs(ev.p50_ms);
    if (typeof ev.p95_ms === "number") el("m-ret-p95").textContent = fmtMs(ev.p95_ms);
    if (typeof ev.retrieval_p50_ms === "number") el("m-ret-p50").textContent = fmtMs(ev.retrieval_p50_ms);
    if (typeof ev.reducer_p50_ms === "number") el("m-red-p50").textContent = fmtMs(ev.reducer_p50_ms);
    if (typeof ev.responder_p50_ms === "number") el("m-ans-p50").textContent = fmtMs(ev.responder_p50_ms);
    if (typeof ev.recall === "number") el("m-recall").textContent = fmtPct(ev.recall);
    if (typeof ev.recall_reduced === "number") el("m-recall").textContent = fmtPct(ev.recall_reduced);
    if (typeof ev.errors === "number") el("m-errors").textContent = String(ev.errors);
  }

  async function refreshStatus() {
    const lane = selectedLane();
    const qs = lane ? `?lane=${encodeURIComponent(lane)}` : "";
    try {
      const resp = await fetch(`/api/bench/status${qs}`);
      if (!resp.ok) return;
      const st = await resp.json();
      applyStatus(st);
    } catch (_err) {
      // Launcher might be restarting.
    }
  }

  function handleSseEvent(ev) {
    if (!ev || !ev.type) return;
    if (ev.type === "snapshot") {
      if (ev.active_run) updateProgressFromEvent(ev.active_run);
      return;
    }
    if (ev.type === "start") {
      if (progressLabel) progressLabel.textContent = `Running ${ev.mode} (${ev.run_id})…`;
      updateProgressFromEvent(ev);
      appendLog(`Started ${ev.mode} run ${ev.run_id} (${ev.queries_total} queries)`);
      refreshStatus();
    } else if (ev.type === "progress") {
      if (progressLabel) progressLabel.textContent = `Running ${ev.mode}… ${ev.queries_completed}/${ev.queries_total}`;
      updateProgressFromEvent(ev);
      if (ev.mode === "baseline") {
        appendLog(`Q ${ev.queries_completed}/${ev.queries_total}: ${fmtMs(ev.last_latency_ms)} (${ev.last_docs} docs)`);
      } else {
        const errPart = ev.last_error ? ` ERR: ${ev.last_error}` : ` HTTP ${ev.last_status || 200}`;
        appendLog(`Q ${ev.queries_completed}/${ev.queries_total}:${errPart}`);
      }
    } else if (ev.type === "complete") {
      if (progressLabel) progressLabel.textContent = `Completed ${ev.mode} run (${ev.run_id}).`;
      if (barFill) barFill.style.width = "100%";
      appendLog(`Completed ${ev.mode} run ${ev.run_id}`);
      showAlert(`Completed ${ev.mode} benchmark (${ev.run_id}).`, "ok");
      refreshStatus();
    } else if (ev.type === "cancelled") {
      if (progressLabel) progressLabel.textContent = `Cancelled ${ev.mode} run.`;
      appendLog(`Cancelled ${ev.mode} run at ${ev.queries_completed} queries`);
      refreshStatus();
    } else if (ev.type === "error") {
      if (progressLabel) progressLabel.textContent = `Run failed: ${ev.error}`;
      appendLog(`ERROR (${ev.mode}): ${ev.error}`);
      showAlert(ev.error || "Benchmark run failed", "error");
      refreshStatus();
    }
  }

  async function startEventStream() {
    if (sseController) return;
    sseController = new AbortController();
    try {
      const resp = await fetch("/api/bench/events", { signal: sseController.signal });
      if (!resp.ok || !resp.body) {
        sseController = null;
        return;
      }
      const reader = resp.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const parts = buf.split("\n\n");
        buf = parts.pop() || "";
        for (const chunk of parts) {
          for (const line of chunk.split("\n")) {
            if (line.startsWith("data: ")) {
              try {
                handleSseEvent(JSON.parse(line.slice(6)));
              } catch (_err) {
                // Ignore malformed frame.
              }
            }
          }
        }
      }
    } catch (_err) {
      // Closed or aborted.
    } finally {
      sseController = null;
      if (!view.hidden) {
        setTimeout(startEventStream, 2000);
      }
    }
  }

  async function postJson(url, body) {
    const resp = await fetch(url, {
      method: "POST",
      headers: ACTION_HEADERS,
      body: JSON.stringify(body),
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  async function testSingleSlot(prefix) {
    const statusEl = el(`${prefix}-verify-status`);
    try {
      const slot = readSlot(prefix);
      if (statusEl) statusEl.textContent = "Testing connector…";
      const res = await postJson("/api/bench/verify-connector", {
        slot: slot,
        lane: selectedLane(),
      });
      if (res.ok) {
        const hdrCount = Object.keys(res.routing_headers || {}).length;
        if (statusEl) {
          statusEl.textContent = `OK (HTTP ${res.status_code}, ${res.latency_ms} ms, ${hdrCount} routing headers)`;
        }
        appendLog(`Verified ${prefix} connector (${res.provider}/${res.model}) in ${res.latency_ms} ms`);
      } else {
        if (statusEl) statusEl.textContent = `FAILED: ${res.error || "unreachable"}`;
        appendLog(`Connector check failed (${prefix}): ${res.error}`);
      }
    } catch (err) {
      if (statusEl) statusEl.textContent = `ERROR: ${err.message}`;
    }
  }

  if (btnBaseline) {
    btnBaseline.addEventListener("click", async () => {
      showAlert("", "info");
      try {
        await postJson("/api/bench/run-baseline", buildRunPayload());
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "error");
      }
    });
  }

  if (btnConfigure) {
    btnConfigure.addEventListener("click", () => {
      if (!cfgPanel) return;
      cfgPanel.hidden = !cfgPanel.hidden;
    });
  }

  if (cfgClose) {
    cfgClose.addEventListener("click", () => {
      if (cfgPanel) cfgPanel.hidden = true;
    });
  }

  if (el("btn-test-red")) {
    el("btn-test-red").addEventListener("click", () => testSingleSlot("red"));
  }
  if (el("btn-test-ans")) {
    el("btn-test-ans").addEventListener("click", () => testSingleSlot("ans"));
  }

  if (el("bench-btn-save-cfg")) {
    el("bench-btn-save-cfg").addEventListener("click", async () => {
      showAlert("", "info");
      try {
        const cfg = {
          reducer_slot: readSlot("red"),
          responder_slot: readSlot("ans"),
          verify_before_save: Boolean(el("bench-verify-on-save")?.checked),
          persist_secrets: Boolean(el("bench-persist-secrets")?.checked),
        };
        const res = await postJson("/api/bench/configure", {
          config: cfg,
          lane: selectedLane(),
        });
        if (res.saved) {
          showAlert("Connectors verified & saved. Ready for connected benchmark.", "ok");
          if (cfgPanel) cfgPanel.hidden = true;
          await refreshStatus();
        } else {
          const redErr = res.verification?.reducer?.error || "ok";
          const ansErr = res.verification?.responder?.error || "ok";
          showAlert(`Connector verification failed — Reducer: ${redErr} | Responder: ${ansErr}`, "error");
        }
      } catch (err) {
        showAlert(err.message, "error");
      }
    });
  }

  if (btnConnected) {
    btnConnected.addEventListener("click", async () => {
      showAlert("", "info");
      try {
        await postJson("/api/bench/run-connected", buildRunPayload());
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "error");
      }
    });
  }

  if (btnCancel) {
    btnCancel.addEventListener("click", async () => {
      try {
        await postJson("/api/bench/cancel", {});
        await refreshStatus();
      } catch (err) {
        showAlert(err.message, "error");
      }
    });
  }

  if (el("bench-lane")) {
    el("bench-lane").addEventListener("change", refreshStatus);
  }
  if (el("bench-suite")) {
    el("bench-suite").addEventListener("change", () => syncSuiteMeta(true));
  }

  // Activate SSE & refresh whenever the Benchmark tab becomes visible.
  document.addEventListener("cymatix:tab-changed", (ev) => {
    if (ev.detail && ev.detail.tab === "benchmark") {
      refreshStatus();
      startEventStream();
    }
  });

  if (!view.hidden) {
    refreshStatus();
    startEventStream();
  }
})();
