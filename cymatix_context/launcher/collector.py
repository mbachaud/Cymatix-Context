"""
State collector — builds the `/api/state` payload the dashboard renders.

Aggregates data from:
    - Supervisor (cymatix process liveness, pid, uptime)
    - Cymatix HTTP endpoints: /stats, /sessions, /health
    - Ollama: /api/ps (optional, soft-fails if unreachable)

All HTTP calls use short timeouts. Any upstream failure produces a
"data not available" null in the corresponding field rather than
raising — the dashboard is expected to hide panels whose data is empty.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import httpx

from ..cli import cymatix_status as status_module
from ..cli.cymatix_status import (
    SELF_TARGET_ACTION,
    ProbeResult,
    collect_status,
    guided_ready,
    map_launcher_state,
)
from ..integrations.host_profiles import HOST_PROFILES
from .graph_summary import GraphSummaryCache
from .status_cache import GENERIC_NEXT_ACTION, StatusCache, unavailable_snapshot
from .supervisor import CymatixSupervisor
from .host_labels import compose_label, host_pretty, vendor_pretty

log = logging.getLogger("cymatix.launcher.collector")


def _coerce_value(value: Any) -> str:
    """Render a config value as a stable string for the dashboard.

    Booleans become "on"/"off", floats keep three decimals, everything
    else falls back to repr-style stringification.
    """
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return f"{value:.3f}".rstrip("0").rstrip(".") or "0"
    if value is None:
        return "—"
    return str(value)


# A flag that reads one of these is switched off; enums and numbers
# (fusion_mode, expression_tokens, ...) are always in effect, so they never fold.
_INACTIVE_VALUES = frozenset({"off", "false", "disabled", "none", "", "—"})

# Fallback tooltip text for /admin/components entries that arrive without a
# description of their own. The server's text wins when it sends one.
_COMPONENT_GLOSSARY = {
    "ribosome": "Compressor: shortens retrieved chunks before they are delivered. Off by default.",
    "sema": "Semantic encoder (MiniLM): similarity boosts at ingest and query time.",
    "cpu_tagger": "Ingest-time tagger: assigns keywords and entities to each chunk, on CPU.",
    "splade": "Sparse term-expansion encoder. Opt-in; off by default.",
    "dense_bgem3": "BGE-M3 dense embeddings for semantic recall. Opt-in; off by default.",
    "entity_graph": "Entity index: links chunks that mention the same entity.",
    "headroom": "Headroom proxy integration: routes upstream requests through Headroom.",
}


def _switchboard_summary(settings: List[Dict[str, Any]]) -> str:
    """One-line chip summary for the dashboard: 'rrf · dense:on · rerank:off · ...'."""
    pick = {s["label"]: s["value"] for s in settings}
    chips = [
        pick.get("fusion_mode", "?"),
        f"dense:{pick.get('dense_embedding_enabled', '?')}",
        f"splade:{pick.get('splade_enabled', '?')}",
        f"rerank:{pick.get('rerank_enabled', '?')}",
        f"decoder:{pick.get('decoder_mode', '?')}",
    ]
    return " · ".join(chips)


def _build_tooltip(participant: Dict[str, Any]) -> Dict[str, str]:
    """Compose the tooltip field bundle from a participant dict.

    Each label is either the value the agent announced, verbatim, or an
    explicit placeholder that hints at the cause:
      - model_label: "Not announced" when model_id is NULL
      - ide_label:   "Not detected" when ide_detected is NULL
      - agent_kind_label: "Not set"  when agent_kind is NULL
    The ide_detection_via line tells the operator how (or whether) the
    IDE value was obtained: "env:VSCODE_PID", "agent_override",
    "no_match", "explicit:CYMATIX_MCP_HOST".

    ide_label fallback chain (in order):
      1. ide_detected — populated by the adapter at register time, or by
         an agent's ide_override via cymatix_announce. Authoritative when present.
      2. mcp_host — PR #26's column. Sessions registered after PR #26 but
         before this change will have ide_detected=NULL but mcp_host set
         from CYMATIX_MCP_HOST env. Fall back so those sessions' chips
         still render correctly until they re-register.
      3. "Not detected" — explicit placeholder when neither column
         carries a value, so the tooltip surfaces the gap rather than
         hiding the row.

    There is no equivalent fallback chain for model_id (the column is
    new in this change; there is no prior column to fall back to).
    """
    return {
        "model_label": participant.get("model_id") or "Not announced",
        "ide_label": (
            host_pretty(participant.get("ide_detected"))
            or host_pretty(participant.get("mcp_host"))   # PR #26 backward-compat fallback
            or "Not detected"
        ),
        "agent_kind_label": vendor_pretty(participant.get("agent_kind")) or "Not set",
        "ide_detection_via": participant.get("ide_detection_via") or "no_match",
    }


# --- host status projection ------------------------------------------
#
# `cymatix-status` already answers "is this machine's host wired up to
# cymatix", and answers it carefully: separate transport and health, a
# tristate readiness, an explicit `ambiguous` selection. The launcher
# panel shows that answer and nothing else.
#
# Nothing here reads the report loosely. The report is a Python dict from
# the CLI collector, so a future field, a native config string or an
# error message could otherwise walk straight into the page. Everything
# below is an allowlist: a field that is not named, an enum value that is
# not approved, a guidance string that is not in the approved vocabulary
# never reaches the browser, the JSON route, the cache or the log.

HOST_STATUS_SCHEMA_VERSION = "host-status-1"

NEXT_ACTION_MAX_CHARS = 500

_HOST_SELECTIONS = frozenset(profile.id for profile in HOST_PROFILES) | {
    "unknown",
    "ambiguous",
}
_HOST_PROFILE_LABELS = frozenset(profile.display_name for profile in HOST_PROFILES)
_SERVER_TRANSPORTS = frozenset({"reachable", "unreachable"})
_SERVER_HEALTHS = frozenset({"healthy", "unhealthy", "unknown"})
_SERVER_SOURCES = frozenset({"configured", "default", "explicit"})
_MCP_CONFIGURATIONS = frozenset({"canonical", "noncanonical", "missing", "invalid"})
_MCP_LIVE_STATES = frozenset({"connected", "disconnected", "unknown"})
_ACTIVATIONS = frozenset({"enabled", "disabled", "unknown"})
_INSTALLATIONS = frozenset({"present", "missing"})

# Every string `cymatix_status._next_action` can produce for this
# invocation (auto discovery, no explicit server URL, no launcher URL).
# Guidance outside this set is replaced, not escaped: escaping a string
# that should never have been rendered still renders it.
# `test_launcher_status_panel.py` drives `_next_action` over its whole
# input matrix and fails if upstream wording drifts out of this set.
APPROVED_NEXT_ACTIONS = frozenset({
    "Pass --host or add one canonical cymatix-context MCP entry.",
    "Multiple host configs contain cymatix-context; pass --host explicitly.",
    "Update the selected host MCP URL to the diagnostic endpoint, or rerun "
    "--server-url with the matching configured URL; a different endpoint "
    "cannot prove host readiness.",
    "Add or repair the canonical cymatix-context MCP entry for this host.",
    "Pass a valid absolute HTTP(S) --server-url without credentials, query, or fragment.",
    "Configured MCP server URL is not loopback; pass --server-url explicitly "
    "to opt in to remote status probing.",
    "Automatic server URL is not loopback; pass --server-url explicitly "
    "to opt in to remote status probing.",
    "Enable the cymatix-context MCP entry in the selected host config.",
    "Confirm the selected host has enabled the cymatix-context MCP entry.",
    "Start or repair the Cymatix server configured for this MCP entry.",
    "Install or restore the shared cymatix-context skill.",
    "Enable the installed cymatix-context skill.",
    "Confirm the selected host has enabled the cymatix-context skill.",
    "Restart or refresh the host MCP session to establish a live connection.",
    "Configure an unambiguous MCP handle and host, then verify the active session registry.",
    "Use cymatix_context for repo questions.",
    SELF_TARGET_ACTION,
})

# Returned by the validators when a value fails the schema. `None` is a
# real approved value for the readiness fields, so it cannot double as
# the rejection signal.
_INVALID = object()


def _enum_value(value: Any, allowed: frozenset) -> Any:
    return value if isinstance(value, str) and value in allowed else _INVALID


def _tristate(value: Any) -> Any:
    """Accept exactly True, False or None. 1 and 0 are not booleans."""

    if value is None or isinstance(value, bool):
        return value
    return _INVALID


def _group(report: Any, key: str) -> Any:
    group = report.get(key)
    return group if isinstance(group, Mapping) else None


def approved_next_action(value: Any) -> str:
    """Approved guidance, or the fixed generic instruction."""

    if (
        isinstance(value, str)
        and len(value) <= NEXT_ACTION_MAX_CHARS
        and value in APPROVED_NEXT_ACTIONS
    ):
        return value
    return GENERIC_NEXT_ACTION


def _projected_host(group: Any) -> Any:
    if group is None:
        return _INVALID
    selection = _enum_value(group.get("selection"), _HOST_SELECTIONS)
    profile = group.get("profile")
    if profile is not None and (
        not isinstance(profile, str) or profile not in _HOST_PROFILE_LABELS
    ):
        return _INVALID
    if selection is _INVALID:
        return _INVALID
    return {"selection": selection, "profile": profile}


def _projected_server(group: Any) -> Any:
    if group is None:
        return _INVALID
    transport = _enum_value(group.get("transport"), _SERVER_TRANSPORTS)
    health = _enum_value(group.get("health"), _SERVER_HEALTHS)
    source = _enum_value(group.get("source"), _SERVER_SOURCES)
    match = _tristate(group.get("configured_url_match"))
    if _INVALID in (transport, health, source, match):
        return _INVALID
    return {
        "transport": transport,
        "health": health,
        "source": source,
        "configured_url_match": match,
    }


def _projected_mcp(group: Any) -> Any:
    if group is None:
        return _INVALID
    configuration = _enum_value(group.get("configuration"), _MCP_CONFIGURATIONS)
    activation = _enum_value(group.get("activation"), _ACTIVATIONS)
    live = _enum_value(group.get("live"), _MCP_LIVE_STATES)
    if _INVALID in (configuration, activation, live):
        return _INVALID
    return {"configuration": configuration, "activation": activation, "live": live}


def _projected_skill(group: Any) -> Any:
    if group is None:
        return _INVALID
    installation = _enum_value(group.get("installation"), _INSTALLATIONS)
    activation = _enum_value(group.get("activation"), _ACTIVATIONS)
    if _INVALID in (installation, activation):
        return _INVALID
    return {"installation": installation, "activation": activation}


def project_host_status(report: Any) -> Optional[Dict[str, Any]]:
    """Project one `collect_status` report onto the approved fields.

    Returns None for any report that does not satisfy the schema. An
    invalid report becomes a failed refresh, never invented evidence.

    Dropped, not rendered: inspected paths, the MCP and skill config
    paths, every `detail`, the server URL, its raw payload, its parse
    error and its error text. None of them is approved for the browser,
    and truncating or escaping an arbitrary string is not redaction.
    """

    if not isinstance(report, Mapping):
        return None
    host = _projected_host(_group(report, "host"))
    server = _projected_server(_group(report, "server"))
    mcp = _projected_mcp(_group(report, "mcp"))
    skill = _projected_skill(_group(report, "skill"))
    configured = _tristate(report.get("configured_ready"))
    guided = _tristate(report.get("guided_ready"))
    if _INVALID in (host, server, mcp, skill, configured, guided):
        return None

    # Compose, do not re invent: the same helper the CLI uses, over the
    # collected configured value and unchanged skill evidence. A report
    # whose own guided value disagrees is not a report we can present.
    derived = guided_ready(configured, skill["installation"], skill["activation"])
    if derived is not guided:
        log.warning("Host status report failed its guided readiness check")
        return None

    return {
        "host": host,
        "server": server,
        "mcp": mcp,
        "skill": skill,
        "configured_ready": configured,
        "guided_ready": guided,
        "next_action": approved_next_action(report.get("next_action")),
    }


def supervisor_launcher_evidence(running: Any, observed_at: Optional[str]) -> Dict[str, Any]:
    """Launcher state from the supervised child, stamped when sampled.

    This is the self poll prevention half of the panel: the host
    observation runs with `launcher_url=None`, so nothing calls back into
    the endpoint that is collecting it, and the launcher dimension comes
    from the supervisor snapshot this collection already took.

    It is supervised child liveness, not page reachability and not host
    readiness. Unusable evidence reads `unreachable`, never `stopped`.
    """

    liveness = running if isinstance(running, bool) else None
    probe = ProbeResult("reachable", {"cymatix": {"running": liveness}}, None, None)
    return {
        "state": map_launcher_state(probe),
        "source": "supervisor",
        "observed_at": observed_at,
    }


def default_status_context(*, workspace: Path, home: Path) -> str:
    """Private identity of the execution context an observation belongs to.

    Hashed by the cache and never serialised. Keyed by the fixed
    execution workspace and home, the auto selection policy, the
    implicit loopback target policy and the schema version; not by
    genome path, selected host alone or anything from the browser.
    """

    return "|".join((
        "workspace", str(workspace),
        "home", str(home),
        "selection", "auto",
        "target", "implicit-loopback-default",
        "schema", HOST_STATUS_SCHEMA_VERSION,
    ))


def launcher_origin() -> str:
    """The launcher's configured address, for the self poll refusal.

    This is `CYMATIX_LAUNCHER_URL` as it was when the status module was
    imported, else the default. A launcher bound elsewhere without
    that variable still denies the default address, not its real one.
    """

    return status_module.DEFAULT_LAUNCHER_URL


def default_status_reader(
    *, workspace: Path, home: Path, origin: Optional[str] = None,
) -> Callable[[], Dict[str, Any]]:
    """A reader that collects host status for one fixed local context.

    Self poll prevention is two rules, not one. `launcher_url=None`
    disables the launcher state probe, and `denied_origin` refuses any
    discovered or default server target that resolves to this
    launcher's configured address: loopback is not the test, because
    the launcher is loopback too. No explicit server URL is ever
    passed, so a discovered remote URL cannot be promoted into an
    explicit opt in.
    """

    denied = origin if origin is not None else launcher_origin()

    def read() -> Dict[str, Any]:
        return collect_status(
            host="auto",
            server_url=None,
            launcher_url=None,
            mcp_config=None,
            skill_dir=None,
            start_dir=workspace,
            home_dir=home,
            denied_origin=denied,
        )

    return read


def build_status_cache(
    *, workspace: Optional[Path] = None, home: Optional[Path] = None,
) -> StatusCache:
    """The cache the launcher uses when the caller injects none."""

    try:
        resolved_workspace = Path(workspace) if workspace is not None else Path.cwd()
    except OSError:
        resolved_workspace = Path(".")
    try:
        resolved_home = Path(home) if home is not None else Path.home()
    except (OSError, RuntimeError):
        resolved_home = Path(".")
    context = default_status_context(workspace=resolved_workspace, home=resolved_home)
    return StatusCache(
        reader=default_status_reader(workspace=resolved_workspace, home=resolved_home),
        projector=project_host_status,
        context_factory=lambda: context,
    )


class StateCollector:
    """Builds the launcher-side state snapshot by polling cymatix + ollama."""

    def __init__(
        self,
        supervisor: CymatixSupervisor,
        ollama_base_url: str = "http://127.0.0.1:11434",
        http_timeout: float = 4.0,
        update_checker: Optional[Any] = None,
        graph_summary_cache: Optional[GraphSummaryCache] = None,
        status_cache: Optional[StatusCache] = None,
    ) -> None:
        self.supervisor = supervisor
        self.ollama_base_url = ollama_base_url.rstrip("/")
        self.http_timeout = http_timeout
        self.update_checker = update_checker
        self.graph_summary_cache = graph_summary_cache or GraphSummaryCache()
        # Inject this in a test: the default reader discovers native host
        # configuration and probes the local server.
        self.status_cache = status_cache or build_status_cache()

    def collect(self) -> Dict[str, Any]:
        """Return the full launcher state dict. Never raises."""
        cymatix_state = self._collect_cymatix_process()
        # Stamp the supervised child sample where it was sampled, not
        # where it is serialised, and never reuse an older stamp. This
        # sits inside the guard for the same reason the snapshot read
        # does: `collect` never raises, and the cache is injectable.
        try:
            supervisor_observed_at = self.status_cache.wall_now()
        except Exception as exc:
            log.warning("Host status clock unavailable: %s", type(exc).__name__)
            supervisor_observed_at = None
        state: Dict[str, Any] = {"cymatix": cymatix_state}
        if self.update_checker is not None:
            state["update"] = self.update_checker.check().as_dict()

        # The switchboard + database panels are useful even when cymatix is
        # stopped — they describe the *next* run's planned configuration.
        # Pipeline/runs panels need a live cymatix so they stay gated below.
        state["switchboard"] = self._switchboard_panel()
        state["database"] = self._database_panel()

        # The graph summary counts rows in the genome file, so it is
        # meaningful with cymatix stopped and belongs above the early
        # return too.
        summary = self._graph_summary_panel(state["database"])
        if summary is not None:
            state["graph_summary"] = summary

        # Host readiness describes this machine's MCP wiring, so it is
        # exactly as meaningful with the child stopped. It goes above the
        # early return, and it is additive: no existing key changes.
        state["host_status"] = self._host_status_panel(
            cymatix_state, supervisor_observed_at,
        )

        if not cymatix_state["running"]:
            return state

        base = f"http://{self.supervisor.cymatix_host}:{self.supervisor.cymatix_port}"
        client = httpx.Client(base_url=base, timeout=self.http_timeout)
        health_seen = False
        endpoint_seen = False
        try:
            stats = self._safe_get_json(client, "/stats")
            if stats:
                endpoint_seen = True
                self._copy_cymatix_version(state["cymatix"], stats)
                state["genes"] = self._genes_panel(stats)

            sessions = self._safe_get_json(client, "/sessions", params={"status": "all"})
            if sessions and sessions.get("participants"):
                endpoint_seen = True
                participants = sessions["participants"]
                state["parties"] = self._parties_panel(participants)
                state["participants"] = self._participants_panel(participants)
                disconnected_agents = self._disconnected_agents_panel(participants)
                if disconnected_agents:
                    state["disconnected_agents"] = disconnected_agents
                state["all_agents"] = self._all_agents_panel(participants)

            health = self._safe_get_json(client, "/health")
            if health:
                health_seen = True
                endpoint_seen = True
                self._copy_cymatix_version(state["cymatix"], health)
                state["cymatix"]["ribosome"] = health.get("ribosome")
                checks = health.get("checks", {}) or {}
                state["cymatix"]["availability"] = (
                    "available" if health.get("status") == "ok" else "degraded"
                )
                if health.get("status") == "ok":
                    state["cymatix"]["next_action"] = (
                        "Cymatix is healthy. Query it through MCP or the OpenAI-compatible endpoint."
                    )
                elif checks.get("upstream_ready") is False:
                    state["cymatix"]["next_action"] = (
                        "Start or fix the upstream model server, then use Restart if Cymatix stays degraded."
                    )
                elif checks.get("genome_ready") is False:
                    state["cymatix"]["next_action"] = (
                        "Inspect the local genome database, then use Restart if Cymatix stays degraded."
                    )
                else:
                    state["cymatix"]["next_action"] = (
                        "Cymatix responded unexpectedly. Restart it from the launcher UI."
                    )
                state["cymatix"]["health_message"] = health.get("message")

            components = self._safe_get_json(client, "/admin/components")
            if components and components.get("components"):
                endpoint_seen = True
                tools = self._tools_panel(components)
                if tools:
                    state["tools"] = tools

            tokens = self._safe_get_json(client, "/metrics/tokens")
            if tokens and (tokens.get("session") or tokens.get("lifetime")):
                endpoint_seen = True
                state["tokens"] = self._tokens_panel(tokens)

            # Backfill the database panel with live information from the
            # running cymatix (the on-disk-discovery path can drift from the
            # process that's actually open). Adds an `active` block in the
            # panel so the dashboard can show "selected vs running".
            live_genome = self._safe_get_json(client, "/admin/genome")
            if live_genome:
                endpoint_seen = True
                state["database"]["live"] = self._live_genome(live_genome)

            # Pipeline viewer events. The ring is only present on a cymatix
            # that includes the launcher-companion code; an older cymatix
            # answers 404 and we skip the panel quietly.
            pipeline = self._safe_get_json(
                client, "/debug/pipeline/recent", params={"limit": 128},
            )
            if pipeline and pipeline.get("events") is not None:
                endpoint_seen = True
                state["pipeline"] = self._pipeline_panel(pipeline)
                delivery = self._delivery_panel(pipeline)
                if delivery is not None:
                    state["delivery"] = delivery
        finally:
            client.close()

        if not health_seen and endpoint_seen:
            state["cymatix"]["availability"] = "available"
            state["cymatix"]["next_action"] = (
                "Cymatix is responding; the launcher health endpoint has "
                "not answered yet (cold start, or an older build)."
            )
        elif not health_seen:
            state["cymatix"]["availability"] = "degraded"
            state["cymatix"]["next_action"] = (
                "The Cymatix process exists but did not answer its health endpoints. "
                "Restart it from the launcher UI."
            )

        models = self._collect_models()
        if models:
            state["models"] = models

        return state

    # -- host status ----------------------------------------------------

    def _host_status_panel(
        self, cymatix_state: Dict[str, Any], observed_at: Optional[str],
    ) -> Dict[str, Any]:
        """The approved host status snapshot plus the supervisor overlay.

        The cache decides whether this poll pays for a refresh and how
        long this caller may wait for one; a snapshot always comes back,
        marked `fresh`, `stale` or `unavailable`. The overlay replaces
        only the launcher dimension, so a freshly observed stopped child
        can sit next to stale host evidence without either lying.
        """
        try:
            snapshot = self.status_cache.get()
        except Exception as exc:
            # The type name only. The exception can carry a config path
            # or a probe URL, and the panel drops both by design.
            log.warning("Host status snapshot unavailable: %s", type(exc).__name__)
            snapshot = unavailable_snapshot()
        snapshot["launcher"] = supervisor_launcher_evidence(
            cymatix_state.get("running"), observed_at,
        )
        return snapshot

    def _copy_cymatix_version(self, cymatix: Dict[str, Any], payload: Dict[str, Any]) -> None:
        version = payload.get("version") or payload.get("cymatix_version")
        if isinstance(version, str) and version.strip():
            cymatix["version"] = version.strip()

    # ── cymatix process ──────────────────────────────────────────────

    def _collect_cymatix_process(self) -> Dict[str, Any]:
        running = self.supervisor.is_running()
        out: Dict[str, Any] = {
            "running": running,
            "port": self.supervisor.cymatix_port,
            "host": self.supervisor.cymatix_host,
            "availability": "available" if running else "unavailable",
        }
        if running:
            out["pid"] = self.supervisor.get_pid()
            out["uptime_s"] = round(self.supervisor.get_uptime_s() or 0, 1)
            st = self.supervisor.store.state
            out["last_restart_reason"] = st.last_restart_reason
            out["last_restart_at"] = st.last_restart_at
            out["next_action"] = "Wait for the health probe or use Restart if Cymatix looks stuck."
        else:
            # When cymatix is down, surface an orphan warning if one is
            # detected on the configured port — it's almost certainly
            # the user's real problem.
            try:
                orphan_pid = self.supervisor.find_orphan_cymatix()
                if orphan_pid is not None:
                    out["orphan_pid"] = orphan_pid
            except Exception:
                log.debug("Orphan scan failed", exc_info=True)
            out["next_action"] = "Click Start to launch Cymatix."

        # Last error — present whether cymatix is up or down.
        last_error = self.supervisor.get_last_error()
        if last_error is not None:
            out["last_error"] = last_error

        # Paths — static information the user wants visible for debugging.
        try:
            state_path = self.supervisor.store.path
            out["paths"] = {
                "state_file": str(state_path),
                "cymatix_log": str(self.supervisor.cymatix_log_path),
            }
        except Exception:
            pass

        return out

    # ── documents ──────────────────────────────────────────────────────

    def _genes_panel(self, stats: Dict[str, Any]) -> Dict[str, Any]:
        return {
            "total": stats.get("total_genes", 0),
            "raw_chars": stats.get("total_chars_raw", 0),
            "compressed_chars": stats.get("total_chars_compressed", 0),
            "compression_ratio": round(stats.get("compression_ratio", 1.0), 2),
        }

    # ── parties + participants ────────────────────────────────────

    def _parties_panel(self, participants: List[Dict[str, Any]]) -> Dict[str, Any]:
        party_ids = sorted({p["party_id"] for p in participants})
        return {
            "count": len(party_ids),
            "party_ids": party_ids,
        }

    def _participants_panel(self, participants: List[Dict[str, Any]]) -> Dict[str, Any]:
        # Main panel is identity-oriented: collapse duplicate rows that share
        # the same operator-visible identity and show how many live sessions
        # are hiding underneath that identity.
        grouped: Dict[tuple, Dict[str, Any]] = {}
        for participant in participants:
            key = self._identity_key(participant)
            group = grouped.get(key)
            if group is None:
                group = {
                    "handle": participant["handle"],
                    "party_id": participant["party_id"],
                    "workspace": participant.get("workspace"),
                    "identifier": self._identity_label(participant),
                    "status": participant["status"],
                    "last_seen_s_ago": participant["last_seen_s_ago"],
                    "session_count": 0,
                    "active_session_count": 0,
                    "host_label": compose_label(
                        participant.get("agent_kind"),
                        participant.get("mcp_host"),
                    ),
                    "tooltip": _build_tooltip(participant),
                }
                grouped[key] = group

            group["session_count"] += 1
            if participant.get("status") == "active":
                group["active_session_count"] += 1
            if self._status_rank(participant.get("status")) < self._status_rank(group["status"]):
                group["status"] = participant["status"]
            if participant.get("last_seen_s_ago", 0) < group["last_seen_s_ago"]:
                group["last_seen_s_ago"] = participant["last_seen_s_ago"]

        active_entries = [
            entry for entry in grouped.values()
            if entry.get("status") == "active"
        ]
        entries = sorted(active_entries, key=lambda x: x["last_seen_s_ago"])
        return {
            "count": len(entries),
            "identity_total_count": len(grouped),
            "total_count": len(participants),
            "entries": entries,
        }

    def _all_agents_panel(self, participants: List[Dict[str, Any]]) -> Dict[str, Any]:
        entries = []
        for participant in sorted(
            participants,
            key=lambda item: (
                self._status_rank(item.get("status")),
                item.get("last_seen_s_ago", 0),
            ),
        ):
            participant_id = str(participant.get("participant_id", ""))
            entries.append(
                {
                    "handle": participant.get("handle"),
                    "party_id": participant.get("party_id"),
                    "workspace": participant.get("workspace"),
                    "status": participant.get("status"),
                    "last_seen_s_ago": participant["last_seen_s_ago"],
                    "participant_id": participant_id,
                    "participant_id_short": participant_id[:8],
                    "identifier": self._identity_label(participant),
                    "host_label": compose_label(
                        participant.get("agent_kind"),
                        participant.get("mcp_host"),
                    ),
                    "tooltip": _build_tooltip(participant),
                }
            )
        return {
            "count": len(entries),
            "active_count": sum(1 for item in entries if item["status"] == "active"),
            "entries": entries,
        }

    def _disconnected_agents_panel(self, participants: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        entries = []
        for participant in sorted(
            participants,
            key=lambda item: (
                self._status_rank(item.get("status")),
                item.get("last_seen_s_ago", 0),
            ),
        ):
            status = str(participant.get("status") or "").strip().lower()
            if status == "active":
                continue
            participant_id = str(participant.get("participant_id", ""))
            entries.append(
                {
                    "handle": participant.get("handle"),
                    "party_id": participant.get("party_id"),
                    "workspace": participant.get("workspace"),
                    "status": status or "unknown",
                    "last_seen_s_ago": participant.get("last_seen_s_ago", 0),
                    "participant_id": participant_id,
                    "participant_id_short": participant_id[:8],
                    "identifier": self._identity_label(participant),
                    "host_label": compose_label(
                        participant.get("agent_kind"),
                        participant.get("mcp_host"),
                    ),
                    "tooltip": _build_tooltip(participant),
                }
            )
        if not entries:
            return None
        return {
            "count": len(entries),
            "entries": entries,
        }

    def _identity_key(self, participant: Dict[str, Any]) -> tuple:
        return (
            str(participant.get("party_id", "")).strip().lower(),
            str(participant.get("handle", "")).strip().lower(),
            str(participant.get("workspace") or "").strip().lower(),
        )

    def _identity_label(self, participant: Dict[str, Any]) -> str:
        workspace = participant.get("workspace")
        if workspace:
            return f"{participant['party_id']} · {workspace}"
        return str(participant.get("party_id", ""))

    def _status_rank(self, status: Optional[str]) -> int:
        order = {
            "active": 0,
            "idle": 1,
            "stale": 2,
            "gone": 3,
        }
        return order.get(str(status or "").strip().lower(), 99)

    # ── tokens ─────────────────────────────────────────────────────

    def _tokens_panel(self, tokens: Dict[str, Any]) -> Dict[str, Any]:
        """Project /metrics/tokens into the launcher panel shape.

        Combines exact + estimated buckets into a single 'total' so the
        panel doesn't need to know about the distinction. Both raw
        buckets are still passed through for callers who care.
        """
        session = tokens.get("session", {}) or {}
        lifetime = tokens.get("lifetime", {}) or {}

        def _combined_total(bucket: Dict[str, Any]) -> int:
            return int(bucket.get("total", 0)) + int(bucket.get("estimated_total", 0))

        return {
            "session": {
                "total": _combined_total(session),
                "exact": int(session.get("total", 0)),
                "estimated": int(session.get("estimated_total", 0)),
            },
            "lifetime": {
                "total": _combined_total(lifetime),
                "exact": int(lifetime.get("total", 0)),
                "estimated": int(lifetime.get("estimated_total", 0)),
            },
        }

    # ── models ─────────────────────────────────────────────────────

    def _tools_panel(self, components: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """Project /admin/components into the launcher components panel.

        The launcher already has dedicated Cymatix health and model panels.
        Hide the compressor here so Ollama/model activity does not get
        mistaken for a separate operator-facing tool.
        """
        all_components = components.get("components", [])
        entries = [
            component
            for component in all_components
            if self._is_operator_tool(component)
        ]
        entries = [self._with_description(c) for c in entries]
        if not entries:
            return None
        source_count = int(components.get("count", len(all_components)) or 0)
        return {
            "count": len(entries),
            "source_count": source_count,
            "hidden_count": max(0, source_count - len(entries)),
            "entries": entries,
            "last_activity_s_ago": components.get("last_activity_s_ago"),
        }

    @staticmethod
    def _is_active_value(coerced: str) -> bool:
        return coerced not in _INACTIVE_VALUES

    @staticmethod
    def _with_description(component: Dict[str, Any]) -> Dict[str, Any]:
        """Tooltip text: the server's own description, else the glossary."""
        if component.get("description"):
            return component
        text = _COMPONENT_GLOSSARY.get(str(component.get("name", "")).strip().lower())
        return {**component, "description": text} if text else component

    def _is_operator_tool(self, component: Dict[str, Any]) -> bool:
        name = str(component.get("name", "")).strip().lower()
        return name != "ribosome"

    def _collect_models(self) -> Optional[Dict[str, Any]]:
        """Pull currently-loaded models from Ollama. Soft-fails."""
        try:
            resp = httpx.get(
                f"{self.ollama_base_url}/api/ps",
                timeout=self.http_timeout,
            )
            if resp.status_code != 200:
                return None
            data = resp.json()
            loaded = []
            for m in data.get("models", []):
                name = m.get("name", "unknown")
                size = m.get("size", 0)
                loaded.append({
                    "name": name,
                    "size_mb": round(size / (1024 * 1024), 1) if size else None,
                    "source": "ollama",
                })
            if not loaded:
                return None
            return {"loaded": loaded}
        except Exception:
            log.debug("Ollama /api/ps unreachable", exc_info=True)
            return None

    # ── switchboard ────────────────────────────────────────────────

    def _switchboard_panel(self) -> Dict[str, Any]:
        """Snapshot the operationally-interesting retrieval/pipeline knobs.

        Reads `cymatix_context.config.load_config()` directly. Both the
        launcher and the supervised cymatix child resolve the same
        `cymatix.toml` from the same working directory, so this snapshot
        matches the live process. On any load failure the panel reports
        the error so the operator sees the gap.
        """
        try:
            from cymatix_context.config import load_config
            cfg = load_config()
        except Exception as exc:
            log.warning("Switchboard: load_config failed (%s)", exc)
            return {"error": str(exc), "settings": []}

        def _entry(label: str, value: Any, group: str, desc: str = "") -> Dict[str, Any]:
            return {
                "label": label,
                "value": _coerce_value(value),
                "group": group,
                "description": desc,
                "active": StateCollector._is_active_value(_coerce_value(value)),
            }

        retrieval = cfg.retrieval
        budget = cfg.budget
        ingestion = cfg.ingestion
        classifier = getattr(cfg, "classifier", None)
        ribosome = cfg.ribosome

        settings: List[Dict[str, Any]] = [
            _entry("fusion_mode", retrieval.fusion_mode, "retrieval",
                   "additive | rrf — how per-tier scores combine"),
            _entry("dense_embedding_enabled", retrieval.dense_embedding_enabled,
                   "retrieval", "BGE-M3 dense recall participates in ranking"),
            _entry("ann_similarity_threshold", retrieval.ann_similarity_threshold,
                   "retrieval", "Minimum cosine for a dense hit to count"),
            _entry("pki_enabled", retrieval.pki_enabled, "retrieval",
                   "Tier-0 path_key_index read gate"),
            _entry("splade_enabled", ingestion.splade_enabled, "ingestion",
                   "SPLADE sparse expansion at index time"),
            # Issue #341 Task 7: was ingestion.rerank_enabled (the dead
            # post-cap blend branch); the live knob is the [retrieval]
            # pre-cap cross-encoder seam landed in Tasks 5-6.
            _entry("rerank_enabled", retrieval.rerank_enabled, "retrieval",
                   "Cross-encoder rerank on candidates"),
            _entry("decoder_mode", budget.decoder_mode, "budget",
                   "full | condensed | minimal | none — decoder prompt size"),
            _entry("expression_tokens", budget.expression_tokens, "budget",
                   "Retrieved-context token cap per turn"),
            _entry("max_genes_per_turn", budget.max_genes_per_turn, "budget",
                   "Hard ceiling on documents returned per query"),
            _entry("session_delivery_enabled", budget.session_delivery_enabled,
                   "budget", "Elide already-delivered docs from session"),
            _entry("classifier_enabled",
                   getattr(classifier, "enabled", True) if classifier else True,
                   "classifier",
                   "Rule-based query classifier picks decoder mode"),
            _entry("ribosome_backend", ribosome.effective_backend, "ribosome",
                   "litellm | deberta | disabled"),
        ]

        return {
            "settings": settings,
            "summary": _switchboard_summary(settings),
        }

    # ── database (genome registry) ─────────────────────────────────

    def _database_panel(self) -> Dict[str, Any]:
        """Inventory of available genomes + which one is currently selected.

        Reads the on-disk registry. The dashboard pairs this with the
        live `/admin/genome` response (added in `collect`) to surface
        any drift between "what's selected" and "what's actually open".
        """
        try:
            from .genome_registry import (
                active_genome_path,
                discover_genomes,
                is_active,
            )
        except Exception as exc:
            log.warning("Database panel: registry import failed (%s)", exc)
            return {"error": str(exc), "entries": []}

        try:
            entries = discover_genomes()
            # Published as resolved, NOT case-folded: this string is opened
            # with sqlite downstream, and on a case-sensitive filesystem a
            # lowercased path names a file that does not exist. `is_active`
            # below still compares case-insensitively, which is what the
            # Windows "F:/Genomes" vs "f:/genomes" case needs.
            active = str(active_genome_path())
        except Exception as exc:
            log.warning("Database panel: discovery failed (%s)", exc, exc_info=True)
            return {"error": str(exc), "entries": []}

        from dataclasses import asdict
        from ..config import SyncConfig
        from ..store_settings import apply_to_sync_config, load_settings
        from .genome_registry import format_bytes, volume_usage
        try:
            from ..config import load_config
            global_sync = load_config().sync
        except Exception:
            global_sync = SyncConfig()

        out_entries = []
        active_volume = None
        for info in entries:
            row = info.as_dict()
            row["is_active"] = is_active(info)
            vol = volume_usage(info.path)
            if vol is not None:
                row["volume"] = vol
                if row["is_active"] and active_volume is None:
                    active_volume = vol
            # Per-store sidecar, read fresh each poll (the registry cache
            # is keyed on the .db file, which the sidecar does not touch).
            settings = load_settings(info.path)
            row["settings"] = asdict(settings)
            effective_sync = apply_to_sync_config(global_sync or SyncConfig(), settings)
            # What the store actually runs with: its own sync block wins,
            # else the global [sync] section.
            if settings.sync_enabled is not None:
                row["sync"] = {
                    "enabled": settings.sync_enabled and not settings.frozen,
                    "roots": settings.sync_roots,
                    "source": "store",
                    "include": list(effective_sync.include),
                    "exclude": list(effective_sync.exclude),
                    "max_file_bytes": int(effective_sync.max_file_bytes),
                    "max_file_human": format_bytes(int(effective_sync.max_file_bytes)),
                }
            else:
                row["sync"] = {
                    "enabled": bool(global_sync and global_sync.enabled) and not settings.frozen,
                    "roots": list(global_sync.roots) if global_sync else [],
                    "source": "global",
                    "include": list(effective_sync.include),
                    "exclude": list(effective_sync.exclude),
                    "max_file_bytes": int(effective_sync.max_file_bytes),
                    "max_file_human": format_bytes(int(effective_sync.max_file_bytes)),
                }
            out_entries.append(row)

        if active_volume is None and active:
            active_volume = volume_usage(Path(active))

        return {
            "active_path": active,
            "entries": out_entries,
            "count": len(out_entries),
            "volume": active_volume,
        }

    # ── graph summary ──────────────────────────────────────────────

    def _graph_summary_panel(
        self, database_panel: Dict[str, Any],
    ) -> Optional[Dict[str, Any]]:
        """Layer counts for the active genome, or None to omit the panel.

        None when the registry could not be read, and when the active path
        does not exist yet: `active_genome_path` falls back to a repo-root
        `genome.db` whether or not it is there, so a fresh install would
        otherwise log a warning on every poll.
        """
        active_path = database_panel.get("active_path")
        if not active_path or not os.path.exists(active_path):
            return None
        try:
            return self.graph_summary_cache.get(active_path)
        except Exception as exc:
            log.warning("Graph summary panel failed (%s)", exc, exc_info=True)
            return None

    def _live_genome(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Project /admin/genome into the database panel's `live` block."""
        return {
            "path": payload.get("path"),
            "configured_path": payload.get("configured_path"),
            "env_override": payload.get("env_override"),
            "size_bytes": payload.get("size_bytes"),
            "total_genes": payload.get("total_genes"),
            "error": payload.get("error"),
        }

    # ── pipeline viewer ────────────────────────────────────────────

    # Ring stages that run INSIDE another timed stage (perf slice 1:
    # delivery_lookup/delivery_log are nested in assemble). Their ms is
    # already inside the parent's ms — counting them in total_ms would
    # double-book exactly the region the perf campaign is shrinking.
    _NESTED_STAGES = frozenset({"delivery_lookup", "delivery_log"})

    def _pipeline_panel(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Group raw stage events into per-request rows for the panel.

        Each row carries the request id, total ms across observed
        top-level stages (nested sub-stages are shown in the breakdown
        but excluded from the total), and a per-stage timing breakdown.
        Sorted newest first.
        """
        events = payload.get("events", []) or []
        grouped: Dict[str, Dict[str, Any]] = {}
        for ev in events:
            rid = ev.get("request_id") or "?"
            stage = ev.get("stage") or "?"
            ms = float(ev.get("ms") or 0.0)
            ts = float(ev.get("ts") or 0.0)
            row = grouped.setdefault(rid, {
                "request_id": rid,
                "stages": {},
                "ts": ts,
                "total_ms": 0.0,
                "delivered_chunks": None,
                "delivered_chars": None,
            })
            if stage == "assemble":
                row["delivered_chunks"] = ev.get("delivered_chunks")
                row["delivered_chars"] = ev.get("delivered_chars")
            row["stages"][stage] = round(row["stages"].get(stage, 0.0) + ms, 3)
            if stage not in StateCollector._NESTED_STAGES:
                row["total_ms"] = round(row["total_ms"] + ms, 3)
            if ts > row["ts"]:
                row["ts"] = ts

        runs = sorted(grouped.values(), key=lambda r: r["ts"], reverse=True)
        return {
            "runs": runs[:20],
            "event_count": len(events),
            "ring_max": int(payload.get("ring_max") or 0),
        }

    # Stages that make up the packet the caller waits for. tail_writes,
    # cwola and persist run after the answer is built, so they are not
    # packet latency.
    _PACKET_STAGES = frozenset(
        {"classify", "extract", "express", "rerank", "splice", "assemble"}
    )

    def _delivery_panel(self, payload: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """What recent packets delivered and how long they took.

        Built from the pipeline ring: one sample per request that reached
        the assemble stage. Latency is retrieval + assembly (the packet
        stages). The delivered counts come from the assemble entry; an
        older engine that does not send them leaves ``chunks`` / ``chars``
        as None while latency still reports. None when no packet is in
        the ring.
        """
        by_req: Dict[str, Dict[str, Any]] = {}
        for ev in payload.get("events", []) or []:
            rid = ev.get("request_id") or "?"
            row = by_req.setdefault(rid, {"ts": 0.0, "ms": 0.0, "done": False,
                                          "started": False,
                                          "chunks": None, "chars": None})
            stage = ev.get("stage")
            row["ts"] = max(row["ts"], float(ev.get("ts") or 0.0))
            if stage in StateCollector._PACKET_STAGES:
                row["ms"] += float(ev.get("ms") or 0.0)
            if stage == "classify":
                row["started"] = True
            if stage == "assemble":
                row["done"] = True
                row["chunks"] = ev.get("delivered_chunks")
                row["chars"] = ev.get("delivered_chars")
        # A packet counts once its first stage is in the ring (a request whose
        # early stages rolled off would understate latency). One that never
        # reached assemble was a miss or abstain: it delivered nothing. The
        # newest such request may still be running, so it is held back.
        ordered = sorted((r for r in by_req.values() if r["started"]), key=lambda r: r["ts"])
        if ordered and not ordered[-1]["done"]:
            ordered = ordered[:-1]
        samples = ordered
        if not samples:
            return None
        for r in samples:
            if not r["done"]:
                r["chunks"], r["chars"] = 0, 0

        def _pair(key: str) -> Optional[Dict[str, Any]]:
            vals = [r[key] for r in samples if isinstance(r[key], (int, float))]
            if not vals:
                return None
            return {"last": vals[-1], "avg": round(sum(vals) / len(vals), 1)}

        times = sorted(r["ms"] for r in samples)
        rank = max(1, -(-95 * len(times) // 100))      # nearest rank, ceil(0.95 n)
        return {
            "samples": len(samples),
            "chunks": _pair("chunks"),
            "chars": _pair("chars"),
            "latency_ms": {
                "last": round(samples[-1]["ms"], 1),
                "avg": round(sum(times) / len(times), 1),
                "p95": round(times[rank - 1], 1),
            },
        }

    # ── helpers ────────────────────────────────────────────────────

    def _safe_get_json(
        self,
        client: httpx.Client,
        path: str,
        params: Optional[Dict[str, Any]] = None,
    ) -> Optional[Dict[str, Any]]:
        try:
            resp = client.get(path, params=params)
            if resp.status_code != 200:
                return None
            return resp.json()
        except Exception:
            log.debug("GET %s failed", path, exc_info=True)
            return None
