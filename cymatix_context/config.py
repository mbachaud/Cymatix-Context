"""
Config — Runtime signal environment.

Loads cymatix.toml and exposes typed configuration for all modules.
Falls back to sensible defaults if no config file exists.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import warnings
from dataclasses import asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional

log = logging.getLogger(__name__)

import tomllib  # stdlib since 3.11; requires-python >= 3.11


@dataclass
class RibosomeConfig:
    enabled: bool = False              # Master switch; false = ignore compressor config/runtime
    # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass):
    # the shipped toml pins the light pack/replicate fallback model instead of
    # "auto" (compressor auto-detect). Inert while enabled=False.
    model: str = "gemma4:e2b"
    base_url: str = "http://localhost:11434"
    timeout: float = 120.0  # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — bulk ingestion headroom
    keep_alive: str = "30m"     # How long Ollama keeps the compressor model loaded
    warmup: bool = False        # Pre-load model on server start. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    backend: str = "none"       # disabled-state placeholder; only "deberta" or "litellm" are honored when enabled. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    claude_model: str = "claude-haiku-4-5-20251001"   # Claude model when backend="claude"
    claude_base_url: str = ""   # Proxy URL (e.g. Headroom at http://127.0.0.1:8787); "" = direct
    litellm_model: str = "gemini/gemini-2.5-flash"    # LiteLLM model string when backend="litellm"
    rerank_model_path: str = "training/models/rerank"
    splice_model_path: str = "training/models/splice"
    splice_threshold: float = 0.5
    nli_model_path: str = "training/models/nli"
    nli_splice_bonus: float = 0.15       # Prob bonus for entailment-linked fragments
    nli_splice_penalty: float = 0.15     # Prob penalty for alternation-linked fragments
    device: str = "auto"        # "auto", "cpu", "cuda"
    # Step 0 query-intent expansion fires ONE LLM call per novel query
    # (LRU-cached) upstream of the 12-tone retrieval stack. Flip to false
    # for a strictly LLM-free /context pipeline — the 12 tiers below still
    # run on raw query text + synonym map. See context_manager
    # _expand_query_intent.
    # default aligned with shipped cymatix.toml (2026-06-12 default-honesty
    # pass): false keeps /context strictly LLM-free (the design default —
    # docs/MISSION.md); flip on for ~2-3pp on ambiguous queries at one
    # ribosome call per novel query.
    query_expansion_enabled: bool = False
    # Step 2 sub-query decomposition: decomposes broad queries into 2-4
    # point-fact sub-queries via one LLM call. Only fires for multi_hop/default
    # classifier classes. Dark-shipped (default off).
    query_decomposition_enabled: bool = False

    # ── Cost classification (W2-B) ─────────────────────────────────
    # Derived classification of the chosen backend's cost profile. Used
    # by /health and by a server-startup WARNING so operators are never
    # surprised by paid-API compressor calls. Add new backends to the
    # appropriate tuple.
    # Only "litellm" and "deberta" survive ``effective_backend``; every other
    # value (legacy "ollama", "claude") resolves to "disabled".
    _LOCAL_BACKENDS = ("deberta",)
    # litellm is paid OR local depending on the underlying model string;
    # classified separately by ``cost_class`` (see below).

    @property
    def normalized_backend(self) -> str:
        return str(self.backend or "").strip().lower()

    @property
    def effective_backend(self) -> str:
        """Return the backend Cymatix should actually run.

        Compressor is opt-in. Legacy/default backends like ``ollama`` are kept
        in config for future reference but intentionally ignored unless a
        supported backend is selected explicitly.
        """
        if not self.enabled:
            return "disabled"
        if self.normalized_backend in ("litellm", "deberta"):
            return self.normalized_backend
        return "disabled"

    @property
    def cost_class(self) -> str:
        """Return one of ``disabled`` | ``local`` | ``api+free`` | ``api+paid``.

        - ``disabled``= compressor is intentionally inactive.
        - ``local``   = runs on the operator's machine (DeBERTa, or LiteLLM
                        routed to a local ``ollama/`` model).
        - ``api+free``= remote API with no metered cost (none today).
        - ``api+paid``= remote API that bills per call (LiteLLM routed to a
                        paid model string).

        litellm with a model that starts with ``ollama/`` is treated as
        local (the call goes to the local Ollama). Any other litellm
        model string is treated as paid.
        """
        b = self.effective_backend
        if b == "disabled":
            return "disabled"
        if b in self._LOCAL_BACKENDS:
            return "local"
        if b == "litellm":
            return "local" if self.litellm_model.startswith("ollama/") else "api+paid"
        return "api+paid"  # unknown backend defaults to paid for safety

    @property
    def active_model(self) -> str:
        """Return the model string actually in use, given the backend."""
        b = self.effective_backend
        if b == "disabled":
            return "disabled"
        if b == "litellm":
            return self.litellm_model
        return self.model


@dataclass
class BudgetConfig:
    ribosome_tokens: int = 3000
    expression_tokens: int = 7000  # Default promotion is separate from companion implementation.
    full_text_delivery: bool = False  # Opt in to complete stored bodies and same-source companions.
    companion_chunks: int = 4  # Additional same-source chunks; 0 disables supplements.
    context_max_chars: int = 100000  # Serialized evidence ceiling, including wrappers.
    max_genes_per_turn: int = 12  # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    max_fingerprints_per_turn: int = 40
    splice_aggressiveness: float = 0.3  # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    decoder_mode: str = "condensed"  # "full"|"condensed"|"minimal"|"none". Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    # #417: opt-in canonical assembly tags, decoder text and response keys.
    # Legacy preserves released bytes; promotion requires paired wire gates.
    wire_format: str = "legacy"  # "legacy" | "canonical"
    # Issue #207 item 6: operator override for the compressor/ribosome-model
    # capability classification (context_manager.resolve_model_capability_class)
    # -- NOT the same table as decoder_mode above. Maps a model-name substring
    # (case-insensitive) to one of "moe" / "small" / "large"; checked before
    # the hand-calibrated MOE_MODEL_FAMILIES / SMALL_MODEL_PATTERNS tables and
    # the generic ":NNb" parameter-size fallback those tables now have. Empty
    # by default: byte-identical to pre-#207 behavior.
    decoder_mode_overrides: Dict[str, str] = field(default_factory=dict)
    # Sprint 1 legibility pack (AI-consumer roadmap): emit a one-line
    # metadata header per document in expressed_context — fired tiers,
    # confidence marker, short gene_id, compression ratio. See
    # cymatix_context/legibility.py. Default on; flip off to restore the
    # pre-Sprint-1 plain-dividers format (useful for bench A/B).
    legibility_enabled: bool = True
    # Stage 5 (2026-05-08): char-budget for the small_moe JSON answer slate.
    # Counts the rendered string the model actually sees, INCLUDING the
    # <cymatix:slate>...</cymatix:slate> wrapper, JSON braces, quotes, commas,
    # and per-KV separators. Spec §5 default is 1500. Generic and frontier
    # branches do not consult this knob.
    slate_char_budget: int = 1500
    # Sprint 2 session working-set register: track delivered documents per
    # session, elide repeats with a pointer stub so the consumer doesn't
    # pay full token cost for content it already holds. Enabled 2026-04-19
    # (saves ~40% tokens on multi-turn conversations); only fires when the
    # caller supplies a session_id. See session_delivery.py.
    # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    session_delivery_enabled: bool = True
    # Control-tag neutralization (2026-08-08 audit). When on, the
    # assembly loop escapes content-sourced "<cymatix:" to "&lt;cymatix:"
    # so a document cannot forge the genuine control tags
    # (<cymatix:no_match/>, <cymatix:slate>) that downstream agents
    # adopting CYMATIX_NO_MATCH_FRAGMENT trust. The genuine no-match tag
    # is emitted on a separate parts-empty branch and is never escaped.
    # Closes tag-forgery only — general indirect prompt injection via
    # document text remains (inherent to context injection).
    # 2026-08-19: default flipped to true (#351 decision 2). The escape
    # runs at ASSEMBLY time (after retrieval/fusion/rank publication), so
    # retrieval metrics are unchangeable by construction; the 141-needle
    # 100k-carve A/B receipt measured the delivered basis AND assembled
    # window bytes identical across arms (141/141 windows byte-identical,
    # genuine abstain tags untouched) — receipt:
    # benchmarks/dogfood/erb/receipts/neutralize_ab_100k.json. Set false
    # to opt out (documents legitimately containing literal "<cymatix:"
    # then ship verbatim).
    neutralize_control_tags: bool = True
    # W2.4 (2026-08-28): delivered-seat floor, guarding BOTH seat-losing
    # mechanisms. (1) The classifier's per-rule assembly cap (2/5/6/8,
    # retrieval/query_classifier.py) cuts the candidate list BEFORE splice
    # — the measured crater cat-(b) mechanism (w1c receipts:
    # splice_n_candidates == delivered_count on every such needle; gold at
    # map rank 9-12 above the cap never gets a seat); the floor lifts that
    # cap to at least N (model-class caps like small_moe=4 are a model-
    # capability concern and stay untouched). (2) The Stage-5 budget
    # trimmer's whole-document eviction; at the floor the trimmer switches
    # to shrinking the LARGEST parts (tail-truncation, header-preserving,
    # marked " ...[budget-trimmed]") until the prompt fits — and if every
    # part is at the truncation char floor and the prompt still overflows,
    # eviction resumes below the floor: the token budget always wins last.
    # 0 = both mechanisms byte-identical legacy. Wave-1's 235/235
    # coupling attribution unlocked cap raises (phase-plan L1.2); this is
    # the knob-gated form.
    # GRADUATED 12 (2026-08-30, [w24-floor-flip]): receipt-gated on three
    # corpora with zero paired delivered losses — ERB 829k .630→.668
    # (+18/−0, w24 arm receipt), EnronQA v2 .820→.856 (+18/−0), EnronQA
    # padded 597k .776→.792 (+8/−0); ranking bases (r@12/fr@12) untouched
    # in every cell. Rows: BASELINES 2026-08-30-v091-gate-sweep +
    # 2026-08-27-ranking-under-width-wave1; revert = git revert of the
    # [w24-floor-flip] commit.
    # When tier_seat_floor_enabled is true, this also floors TIGHT/FOCUSED
    # tier cuts, subject to available eligible candidates and token limits.
    min_delivered_docs: int = 12
    # #430: extend min_delivered_docs to TIGHT/FOCUSED tier cuts while
    # preserving tier labels. DEFAULT ON since 2026-12-02 (#469 gate, commit
    # subject-tagged [seat-floor-flip]): paired ERB 947k ladders gained
    # delivered needles with zero losses on four beds (board .668->.681
    # +6/-0; lean spaCy +7/-0; full/lean rules-tagger +11/-0), recall@12
    # unchanged, ~5% more characters per packet. BASELINES row
    # 2026-12-02-seat-floor-flip; false = legacy 6-seat FOCUSED cut.
    tier_seat_floor_enabled: bool = True
    # Opt-in dynamic r@1..2 tight-packet pruning using zero-LLM know_fast
    # coverage + rank-1/2 score separation (targets <1.0 invalid extra docs
    # per query on judges that penalize extra context, e.g. ERB). Env
    # CYMATIX_TIGHT_PACKET=1 also enables.
    tight_packet_enabled: bool = False
    # Grain-size ladder: TIGHT / FOCUSED cuts in characters instead of
    # documents (keep ranked candidates while their content fits). 0 =
    # legacy 3 / 6 seats. 4500 / 9000 reproduce what the legacy cuts ship
    # on 4000-char beds (2026-10-15 BEIR grain ladder); opt-in, unreceipted.
    tier_tight_chars: int = 0
    tier_focused_chars: int = 0
    # Grain-size ladder: the classifier's per-class assembly cap (2/5/6/8
    # seats) becomes seats x classifier_cap_ref_chars content chars, never
    # fewer than the legacy seats. 0 = legacy seat cap. Opt-in, unreceipted
    # (ERB c580 no-floor arms delivered exactly 8 chunks on 268/470 needles).
    classifier_cap_ref_chars: int = 0
    abstain_enabled: bool = True       # NEW — see docs/specs/2026-05-02-abstain-tier-design.md
    # Foveated-splice (BROAD tier only). Off by default for the measurement
    # period — see docs/specs/2026-05-03-foveated-splice-design.md §6.3 and
    # docs/plans/2026-05-05-foveated-splice.md. Flip to True only after the
    # phased α-sweep bench (§9) identifies a winning configuration.
    foveated_enabled: bool = False
    # Power-law exponent for c_i = max(c_min, c_max · i^(-α)). α=0.5 = gentle
    # decay, α=1.0 = harmonic-ish, α=2.0 = aggressive top-bias.
    foveated_alpha: float = 1.0
    # Rank-N floor compression ratio. Pinned at 0.15 by spec §4.1.
    foveated_c_min: float = 0.15
    # Per-document char-budget multiplier. Each document's target_chars =
    # int(c_i · foveated_base_chars). Default 1000 matches the current
    # uniform behavior at c_i = 1.0. The Step 4 compression loop in
    # context_manager.py uses 1000 today; keeping this configurable lets
    # bench cells (and a future on-by-default ship) tune the top-1 ceiling
    # without touching code.
    foveated_base_chars: int = 1000
    # Splice-floor fix (J-space council kill-switch #1, 2026-07-06).
    # Per-document char target for the Step-4 splice loop (non-foveated
    # path). 0 (default) = budget-proportional auto:
    # int(expression_tokens · 4 chars/token · 0.9) // n_candidates,
    # floored at the legacy 1000 — so no document ever gets less room
    # than the old uniform cap, and the expression budget is actually
    # used (12 × 1000 chars ≈ 3000 tokens vs the default 7000). Any
    # positive value pins a fixed target; 1000 restores the exact
    # legacy query-agnostic floor. See context_manager.
    # _compute_splice_target and encoding/splice_trim.
    # _query_aware_trim (truncation keeps query-term lines either way).
    splice_target_chars: int = 0
    # -- Issue #207 item 4: budget-tier constants -> knobs (default-inert). -
    # The four fields below expose the hard-coded tier constants in
    # pipeline/tier_logic.py. Defaults reproduce the prior literals
    # byte-for-byte. All were calibrated on owner-corpus probes at the
    # additive/BM25 score scale; exposing them does NOT recalibrate them
    # (recalibration rides the #287 abstain-calibration work).
    tier_tight_ratio: float = 3.0  # Issue #207 item 4: top/mean ratio at-or-above which retrieval enters TIGHT tier (top 3 docs). Prior literal 3.0 in pipeline/tier_logic.py.
    tier_focused_ratio: float = 1.8  # Issue #207 item 4: top/mean ratio at-or-above which retrieval enters FOCUSED tier (top 6 docs). Prior literal 1.8 in pipeline/tier_logic.py.
    tier_hard_floor_frac: float = 0.15  # Issue #207 item 4: score-gate hard floor — drop candidates scoring below this fraction of the top score (they move to the shadow pool at 0.5x weight). Prior literal 0.15 in pipeline/tier_logic.py.
    tier_lagrange_frac: float = 0.7  # Issue #207 item 4: Lagrange pull-back threshold — a shadow-pool doc needs standalone score >= this fraction of the winners' floor (plus <20% co-activation overlap) to be pulled back. Prior literal 0.7 in pipeline/tier_logic.py.

    def __post_init__(self) -> None:
        if self.companion_chunks < 0 or self.companion_chunks > 32:
            raise ValueError("[budget] companion_chunks must be between 0 and 32")
        if self.context_max_chars < 1:
            raise ValueError("[budget] context_max_chars must be positive")
        if self.wire_format not in ("legacy", "canonical"):
            raise ValueError("[budget] wire_format must be 'legacy' or 'canonical'")
        # W2.4: fail loud at load, not silently at assembly time.
        if self.min_delivered_docs < 0:
            raise ValueError(
                "[budget] min_delivered_docs must be >= 0 "
                f"(0 = legacy eviction-only trim), got {self.min_delivered_docs!r}"
            )
        if self.classifier_cap_ref_chars < 0:
            raise ValueError("[budget] classifier_cap_ref_chars must be >= 0 (0 = legacy seat cap)")
        if self.tier_tight_chars < 0 or self.tier_focused_chars < 0:
            raise ValueError("[budget] tier_tight_chars / tier_focused_chars must be >= 0 (0 = legacy seats)")


@dataclass
class GenomeConfig:
    path: str = "genomes/main/genome.db"  # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — genomes/ is the phase-2 sharding root; CLAUDE.md documents this as THE default
    compact_interval: float = 3600.0    # Seconds between source-change checks
    cold_start_threshold: int = 10      # Fix 3: documents needed before history stripping
    replicas: List[str] = field(default_factory=list)  # Read-only clone paths
    replica_sync_interval: int = 100    # Sync replicas every N inserts
    synchronous: str = "NORMAL"         # Writer PRAGMA synchronous (OFF|NORMAL|FULL|EXTRA). WAL-safe NORMAL skips the per-commit fsync SQLite's FULL default pays — #372
    cover_index_autobuild: bool = True  # Build the genes covering indexes (idx_genes_id_chromatin, idx_genes_authority) in a background thread after a writable open of a 50k+ row store that lacks either (own connection; ~38 s + ~106 s at 947k, holds the write lock). false = never auto-build (operators can run scripts/migrate_genes_cover_index.py). Env CYMATIX_COVER_INDEX_AUTOBUILD=0 also disables.


@dataclass
class ServerConfig:
    host: str = "127.0.0.1"
    port: int = 11437
    upstream: str = "http://localhost:11434"
    # Dev/configuration mode (v0.7.0): run a SECOND cymatix instance on a
    # side port bound to a bench genome, so a primary chat stays attached
    # to the main genome while a subagent drives the bench-harness against
    # the bench port. Default OFF — a final deployment leaves this off and
    # gets exactly one server. The launcher reads these at boot; flip in
    # cymatix.toml or via --bench / CYMATIX_BENCH_ENABLED=1.
    bench_enabled: bool = False
    bench_port: int = 11439
    bench_genome_path: str = "genomes/bench/bench.genome.db"
    upstream_timeout: float = 180.0     # Timeout for proxied requests to Ollama. Bumped from 120s on 2026-05-02 — observed Proxy 500s on slow gemma4:e4b GPQA queries at ~125s; 180s gives long-tail generation room without letting truly stuck requests hang. Override per-deployment via [server] in cymatix.toml.
    admin_token: str = ""               # Opt-in bearer token for the admin surface (/admin/*, /ingest, /consolidate). Default "" = no auth — byte-identical to pre-knob behavior. When set, those routes demand "Authorization: Bearer <token>" and 401 otherwise. Loopback bind is NOT auth: any same-host process can reach the port (2026-08-08 audit).
    swap_db_roots: List[str] = field(default_factory=list)  # Opt-in allowlist of directory roots /admin/swap-db may open. Default [] = unrestricted (today's behavior). When non-empty, a swap target resolving (os.path.realpath) outside every root is rejected 403 via os.path.commonpath; a root on a different drive never matches (2026-08-08 audit).
    require_auth: bool = False          # Fail-closed server auth toggle. When true, every route except /health requires a valid credential (plugin auth or admin_token), and non-loopback bind without auth refuses startup.
    max_request_bytes: int = 0          # Hard HTTP request body limit in bytes (0 = unlimited). Requests exceeding this limit are rejected with 413.
    rate_limit_rpm: int = 0             # Sliding-window per-principal/IP HTTP rate limit in requests per minute (0 = disabled). Exceeding returns 429 with Retry-After.
    cors_allowed_origins: List[str] = field(default_factory=list)  # Explicit CORS allowed origins ([] = no CORS middleware).
    trusted_hosts: List[str] = field(default_factory=list)         # Explicit Host-header allowlist ([] = unrestricted).
    trust_proxy_headers: bool = False   # Honor X-Forwarded-For / X-Forwarded-Proto / proxy identity headers when running behind a trusted TLS reverse proxy.


@dataclass
class SyncConfig:
    """[sync] — in-process delta sync of tracked source folders.

    A background pass walks ``roots``, ingests new files, re-ingests changed
    ones and tombstones (HETEROCHROMATIN, content kept) the chunks a change
    or deletion made stale. Runs inside the server; see
    ``cymatix_context/sync/``.
    """
    enabled: bool = False               # Opt-in. Off = no worker, no tracking table writes; /sync/status reports {"enabled": false}.
    roots: List[str] = field(default_factory=list)  # Folders to track, walked recursively. Relative paths resolve against the server's working directory. A root that is missing at pass time is skipped (never read as "everything deleted").
    include: List[str] = field(default_factory=lambda: [".txt", ".md", ".rst", ".py", ".ts", ".js", ".json", ".toml", ".yml", ".yaml"])  # File extensions to track (same default set as `cymatix ingest`). Code extensions are ingested with content_type="code".
    exclude: List[str] = field(default_factory=lambda: [".git", "node_modules", ".venv", "venv", "__pycache__", "genomes", ".claude", "dist", "build"])  # Directory names skipped anywhere under a root.
    interval_s: float = 30.0            # Seconds between passes. POST /sync/rescan runs one immediately.
    max_delete_fraction: float = 0.2    # Mass-delete guard: if more than this fraction of tracked files vanish in one pass, the pass tombstones nothing and records a guard trip (unmounted drive, typo'd root).
    max_files_per_pass: int = 200       # Ingest budget per pass (new + changed files); the rest wait for the next pass. Throttles cold starts.
    max_file_bytes: int = 2_000_000     # Files larger than this are skipped (counted in `skipped`).


@dataclass
class PluginsConfig:
    """[plugins] — optional add-ons discovered at startup.

    Add-ons come from installed packages (entry-point group
    ``cymatix.plugins``) and from a per-user plugin directory. Core is fully
    functional with none installed.
    """
    enabled: bool = True                # False = no discovery at all; nothing is imported.
    disabled: List[str] = field(default_factory=list)  # Plugin names to skip (reported as skipped, never imported past discovery).
    required: List[str] = field(default_factory=list)  # Plugin names the server does not start without, for plugins that control access: deleting one's folder must not open the server.
    dir: str = ""                       # Plugin directory override. "" = <user data dir>/cymatix/plugins.
    account_base: str = "https://cymatix.tech"  # Account service for the launcher's Plugins page: optional sign-in, plugin catalog and bundle downloads. https only (plain http only to localhost). Core never calls it unless the Plugins page is used.


@dataclass
class LaneConfig:
    """One ``[[lanes]]`` entry: an extra cymatix instance the launcher
    supervises on its own port against its own knowledge store.

    The primary ``stable`` lane is always synthesized from ``[server] port``
    + ``[genome] path`` and ``bench`` from the legacy ``[server] bench_*``
    knobs, so this array only lists additional lanes. Resolution and
    validation live in ``cymatix_context/lanes.py``.
    """
    name: str                           # Lane id: lowercase letters, digits, "-" / "_". Names the child's log/state files and its CYMATIX_LANE env. "stable" is reserved for the primary lane; declaring "bench" replaces the lane synthesized from [server] bench_*.
    port: int                           # HTTP port for this lane's server. Must be unique across lanes and not 11438 (launcher UI), 11440 (encoder daemon, #376) or 8787 (Headroom).
    genome_path: str                    # Knowledge store for this lane. Must sit in its own directory (metrics.json is written next to the genome). Relative paths resolve against the launcher's working directory, then are passed to the child as an absolute CYMATIX_GENOME_PATH.
    role: str = "custom"                # Informational: "stable" / "bench" / "staging" / "custom". Shown on the dashboard; no behavior is keyed on it.
    python_executable: str = ""         # Interpreter for this lane's child. "" = the launcher's own interpreter. Point at another venv to serve a different engine build.
    engine_path: str = ""               # Optional source tree (e.g. a git worktree) to serve instead of the installed package: prepended to the child's PYTHONPATH and used as its working directory. "" = installed package.
    program: str = ""                   # EXPERIMENTAL. Another server program for this lane, e.g. a built cymatix-rs: runs `<program> serve --store ... --host ... --port ...` (plus --config when config_path is set) instead of Python. Relative paths resolve against the launcher's working directory. Cannot be combined with python_executable or engine_path, and the primary lane cannot have one. "" = the Python server.
    config_path: str = ""               # Optional cymatix.toml for this lane (exported as CYMATIX_CONFIG). "" = the child reads cymatix.toml from its working directory.
    autostart: bool = True              # Start this lane when the launcher starts (ignored under --no-autostart).
    genome_source: str = ""             # "snapshot:<lane>" = serve a consistent copy of that lane's store (SQLite backup API), taken when genome_path does not exist yet and on POST /api/control/lanes/<name>/snapshot. Use it for staging engines so a newer build never writes to another lane's live store. "" = genome_path is used as-is.


@dataclass
class TelemetryConfig:
    """[telemetry] — OpenTelemetry export defaults for the backend.

    Mirrors the CYMATIX_OTEL_* env vars read by ``telemetry/otel.py``.
    Precedence at setup time is env > this section > dataclass default —
    the resolution happens in ``otel.resolve_telemetry_settings()``, NOT
    here, so ``load_config`` stays env-free for telemetry and the
    default-honesty comparator (tests/test_config_default_honesty.py)
    never sees env-dependent values.

    ``enabled`` defaults false: a bare backend (no launcher, no stack)
    must not dial a dead collector. The launcher closes the out-of-the-
    box gap the other way — when it starts (or adopts) the observability
    stack it exports CYMATIX_OTEL_ENABLED=1 into the cymatix child's env
    (launcher/app.py ``_export_otel_env_for_backend``), which wins over
    this default by design.
    """
    enabled: bool = False               # Master switch (CYMATIX_OTEL_ENABLED)
    endpoint: str = "localhost:4317"    # OTLP gRPC (CYMATIX_OTEL_ENDPOINT)
    insecure: bool = True               # Plain gRPC, dev-local (CYMATIX_OTEL_INSECURE)
    sampler_ratio: float = 1.0          # Trace sampler 0.0-1.0 (CYMATIX_OTEL_SAMPLER_RATIO)
    redact_query: bool = True           # Hash query strings in spans (CYMATIX_OTEL_REDACT_QUERY)
    logs_enabled: bool = True           # Ship Python logs to OTel/Loki (CYMATIX_OTEL_LOGS_ENABLED)
    logs_level: str = "INFO"            # Min level forwarded (CYMATIX_OTEL_LOGS_LEVEL)


@dataclass
class TraceConfig:
    """[trace] — packet trace (issue #493, schema v0).

    Like [telemetry], env > toml > default is resolved at use time in
    ``telemetry/trace.py`` (``resolve_trace_settings``), so ``load_config``
    stays env-free. ON by default since 2026-10-18 at the "metadata" level
    (keyed HMAC hashes and ids only, no raw query or chunk text; measured
    ~0.3 ms/request p50 in docs/specs/packet-trace-v0.md). Set
    ``enabled = false`` or CYMATIX_TRACE_ENABLED=0 to write nothing
    (``packet_id`` is still minted and returned).
    """
    enabled: bool = True                # Master switch (CYMATIX_TRACE_ENABLED)
    level: str = "metadata"             # "off" | "metadata" | "full" (CYMATIX_TRACE_LEVEL)
    path: str = ""                      # Trace dir (CYMATIX_TRACE_PATH). "" = <genome dir>/traces
    hash_chain: bool = False            # Each record carries sha256 of the previous line
    sampler_ratio: float = 1.0          # Fraction of requests traced, 0.0-1.0
    rotate_bytes: int = 64 * 1024 * 1024  # Rotate packets.jsonl past this size


# Issue #341 (rerank wiring): shared literal for the default cross-encoder
# rerank model ID. Referenced by both the pre-existing Phase 3 ingest-time
# knob (IngestionConfig.rerank_model, right below) and the new [retrieval]
# query-time rerank knob (RetrievalConfig.rerank_model, further down) so a
# future model bump can't silently apply to only one of the two seams.
DEFAULT_RERANK_MODEL: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"


@dataclass
class IngestionConfig:
    """Controls which backend encodes raw content into documents."""
    # default aligned with shipped cymatix.toml (2026-06-12 default-honesty
    # pass): "cpu" (CpuTagger). The load_config coherence guard already
    # auto-flipped "ollama" to "cpu" whenever the ribosome was disabled (the
    # default), so "cpu" is what installs actually ran.
    backend: str = "cpu"            # "ollama" | "cpu" | "hybrid"
    # Fast-path CPU tagger implementation: "rules" (default, regex/word-list
    # stand-in in tagger_rules.py — ~32x faster than spaCy, no spaCy model
    # required) or "spacy" (legacy statistical NER/noun-chunk pipeline,
    # requires cymatix-context[cpu] + en_core_web_sm). CYMATIX_TAGGER_IMPL
    # env var overrides this value.
    tagger_impl: str = "rules"      # "rules" | "spacy"
    # Defer non-essential secondary SQLite indexes (storage/bulk.py) during
    # bulk multi-file ingests and rebuild once at the end (~2.75x faster
    # writer at depth). CYMATIX_DEFER_INDEXES=0 disables.
    defer_indexes: bool = True
    # Auto-build native Rust sidecars (<db>.tagidx + <db>.tantivy) after
    # CLI/bulk ingest when cymatix_native is available. Gracefully no-ops
    # without the native extension or on :memory: stores.
    # CYMATIX_BUILD_SIDECARS=0 disables.
    build_sidecars_on_ingest: bool = True
    # The server rebuilds sidecars that already exist (it never creates one)
    # in a background thread after the store has had no document writes for
    # this many seconds. 0 = never; build_sidecars_on_ingest = false also
    # turns it off.
    sidecar_refresh_quiet_s: float = 30.0
    # Default worker count for multi-file `cymatix ingest`: 0 = auto-size
    # from CPU count (parallel.auto_workers()), 1 = serial, N > 1 = N workers.
    # Single-file ingests always stay in-process.
    ingest_workers: int = 0
    # REMOVED (#593): SPLADE sparse expansion (ingest-time index and the
    # query-time tier) is gone (default off since 2026-08-16; n=469 receipts
    # measured it null-to-negative,
    # docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md). Still
    # parsed so old configs load; true warns once that it is ignored. The
    # SPLADE tuning knobs were deleted outright. Last tree with them: tag
    # tombstone/encoders-v0.13.1.
    splade_enabled: bool = False
    rerank_model: str = DEFAULT_RERANK_MODEL  # legacy: feeds DeBERTaRibosome only; the retrieval cross-encoder reads [retrieval] rerank_model. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    # colbert_enabled REMOVED (#219 slice 5, 2026-08-19): parsed since the
    # Phase-4 scaffold but ZERO readers ever shipped — a silent no-op knob.
    # The loader warns-and-ignores unknown keys, so configs still carrying it
    # get a startup warning, not a failure.
    entity_graph: bool = True       # Phase 5: entity-based co-activation links (ingest-time edges). Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    # Posting-count hub cutoff for ingest-time entity auto-linking (the
    # relation=5 COVER edges). > 0 drops entities with more than this many
    # entity_graph postings from the probe set before the per-insert GROUP BY
    # — bounds the O(hub-posting-list) sweep that made ingest O(N^2) on the
    # enronqa_padded bed (89.5% of writer wall time, 148.9 ms/insert vs
    # 7.4 ms without the two MIME hubs; benchmarks/dogfood/receipts/
    # ingest_decay_enronqa_2026-08-30.json). Default 200 since 2026-08-31
    # (#411 flip, PKI_NOISE_CUTOFF precedent) — both flip conditions
    # receipted: retrieval null on the v2/v2c cutoff twins (gene-id sets
    # identical, 0/500 delivered flips both arms) and the post-tagger-v2
    # re-probe (entity_hub_cutoff_reprobe_85k_taggerv2_2026-08-31.json:
    # natural hubs persist — enron 16,048 postings — 0.22% of entities
    # hold 30.1% of postings at 200; link call 4.15 -> 0.42 ms at 85k).
    # 0 = disabled = legacy unbounded probe set.
    entity_autolink_hub_cutoff: int = 200
    # REMOVED (#593): the inline BGE-M3 dense write at ingest is gone
    # (default off since 2026-08-19, #371). Still parsed so old configs load;
    # true warns once that it is ignored. Last tree with it: tag
    # tombstone/encoders-v0.13.1.
    dense_embed_on_ingest: bool = False
    # REMOVED (#593): the 20D SEMA (MiniLM) embedding at ingest and its
    # Tier-4 sema_boost / sema_cold re-rank are gone (default off since
    # 2026-08-19, #371: the 829k read-gate cell was a wash, +1 delivered
    # needle, PR #399/#400). Still parsed so old configs load; true warns
    # once that it is ignored. Stored genes.embedding vectors in old stores
    # still read back onto Gene.embedding (TCM uses them); nothing writes
    # new ones. Last tree with it: tag tombstone/encoders-v0.13.1.
    sema_embed_on_ingest: bool = False
    # WS2 (symbol graph): at ingest, index symbol definitions and emit
    # referencing-chunk -> defining-chunk SYMBOL_REF edges (code only).
    # Resolution is intra-file (high precision). Off = WS1-only chunking, at
    # zero extraction cost (the flag gates the symbol parse itself, not just
    # emission — WS2 review FIX-3).
    #
    # Default False — INTENTIONAL DARK-SHIP (2026-07-20). The ContextBench
    # held-out re-run cleared the merge gate (packet +2.8pp line / +3.8pp
    # sym; docs/benchmarks/2026-07-20-armc-contextbench-heldout.md), so this
    # deviates deliberately from decision rule 2's "merge default-on":
    # SIKE 2026-07-19 showed a prose-bed regression with the current
    # code-query gating, so default-on waits on the symbol_expansion_cap
    # sweep {4,16} + code-gating validation. Flipping the default is #231's
    # follow-up, not this PR's.
    symbol_graph: bool = False
    # Issue #207 (de-hardcoding wave 2, items 1-3). Defaults reproduce the prior
    # hardwired literals byte-for-byte; air-gap / mirror deployments repoint the
    # model IDs at a local mirror, and recall-ceiling tuning raises the caps.
    # (Item 1, the SEMA model ID, went with SEMA in #593.)
    #   item 2 — citation shortener anchors (were literal 'sources'/'Projects' in
    #   context_manager): last occurrence of each, in list order, is the strip
    #   point. Add your ingest roots here for correct <GENE src=...> shortening.
    citation_path_anchors: List[str] = field(
        default_factory=lambda: ["sources", "Projects"]
    )
    # Issue #207 item 5: deny-list extensibility. The built-in structural
    # deny list is the documented constant knowledge_store.DENY_PATTERNS
    # (+ LOCALE_DENY_PATTERN for non-English locale/ demotion, gated by
    # locale_demotion_enabled below). deny_list_extra entries are regex
    # fragments ORed onto the built-in list at KnowledgeStore construction
    # (same re.IGNORECASE, directory-boundary-anchored semantics — e.g.
    # r"[\\/]internal_only[\\/]"). Empty by default: byte-identical to the
    # prior hardwired behavior.
    deny_list_extra: List[str] = field(default_factory=list)
    # Non-English software locale/ directories (locale/de/, locale/ja/, ...)
    # are demoted to HETEROCHROMATIN at ingest by default (high-volume,
    # low-signal for typical English-primary retrieval workloads). Flip to
    # False for deployments that DO want non-English locale content ingested
    # at full tier. Default True reproduces the prior always-on behavior.
    locale_demotion_enabled: bool = True


@dataclass
class ContextConfig:
    """Retrieval-time behavior for context_manager."""
    # REMOVED (#593, with SEMA): the opt-in cold tier searched heterochromatin
    # documents by SEMA vector, so it went with the SEMA codec. Still parsed
    # so old configs load; true warns once that it is ignored. The
    # cold_tier_min_hot_genes / _k / _min_cosine tuning keys are deleted.
    # Last tree with it: tag tombstone/encoders-v0.13.1.
    cold_tier_enabled: bool = False
    fingerprint_mode_profile: str = "balanced"  # "fast" | "balanced" | "quality"
    # Issue #482: what decides an item's freshness. "clock" = age since last verification (legacy; a static store goes stale ~15 days after ingest). "source" = ask the source: unchanged on disk = verified, changed = needs refresh, not on this disk = unknown (not stale).
    freshness_basis: str = "clock"


@dataclass
class CymaticsConfig:
    """Frequency-domain re_rank + splice (CPU math replaces LLM calls)."""
    enabled: bool = True                # Master switch
    # n_bins / splice_threshold_scale / use_embeddings REMOVED (#219 slice 5,
    # 2026-08-19): all three were parsed with ZERO runtime readers — silent
    # no-op knobs (the spectrum resolution is the module constant
    # scoring/cymatics.N_BINS; the splice threshold derives from
    # [budget] splice_aggressiveness; no embedding path ever read
    # use_embeddings). The loader warns-and-ignores unknown keys, so configs
    # still carrying them get a startup warning, not a failure.
    peak_width: Optional[float] = None  # Explicit Gaussian peak-width override; unset (None) derives from [budget] splice_aggressiveness (1.55 at shipped 0.3) — #357
    harmonic_links: bool = True         # Compute weighted co-activation edges
    distance_metric: str = "cosine"     # "cosine" (weighted dot) | "w1" (Werman 1986 circular Wasserstein-1)


@dataclass
class SessionConfig:
    """CWoLa label-logger session/party defaults.

    Without these, clients that don't pass ``session_id`` / ``party_id`` in
    the /context POST body get logged with NULL in cwola_log, which causes
    sweep_buckets to treat every row as Bucket A (no re-query detectable
    without a session). The synthetic fallback generates a deterministic
    session_id from (client_ip, time_window), so bursts of traffic from the
    same operator get grouped into coherent sessions for bucket assignment.

    See docs/future/STATISTICAL_FUSION.md §C2 for the CWoLa framework.
    """
    default_party_id: str = "default"         # Party of an anonymous request that omits party_id ("default" = local device party)
    synthetic_session_window_s: int = 300     # 5 min — close-in-time same-IP requests become one session
    synthetic_session_enabled: bool = True    # Flip to false to preserve prior "NULL = all A" behavior


@dataclass
class RetrievalConfig:
    """Tier 5.5 SR + theta ray_trace bias (Sprint 2)."""
    # EXPERIMENTAL, off by default (#219 slice 5) — Successor Representation
    # (Stachenfeld 2017): lazy on-demand SR rows via truncated power series
    # over the co-activation graph, adding a gamma-discounted
    # future-occupancy boost per candidate (wired: knowledge_store.query_genes
    # via retrieval/sr.py). Off because the evidence roadmap measured SR at
    # ZERO effect on retrieval outcomes while costing co-activation walks per
    # query (2026-06-12 default-honesty pass; the 2026-04-22 Stage-1 toml
    # flip to true was reverted to match). Graduates to default-on only with
    # a fresh isolation receipt showing a delivered-recall gain on a current
    # bed (delivered basis, both run orders — the 2026-08 receipt bar).
    sr_enabled: bool = False
    sr_gamma: float = 0.85              # Discount factor (5-10 hop horizon at 0.9)
    sr_k_steps: int = 4                 # Power-series truncation depth
    sr_weight: float = 1.5              # Per-document contribution multiplier
    sr_cap: float = 3.0                 # Max per-document SR boost (matches harmonic cap)
    # EXPERIMENTAL, off by default (#219 slice 5) — theta alternation
    # (Wang/Foster/Pfeiffer 2020): biases fore/aft ray_trace neighbor
    # sampling by the current TCM velocity vector (wired: threaded into the
    # ray-trace scorer from context_manager). Off because it requires a TCM
    # velocity input the default pipeline does not populate (Sprint 1 item 3
    # never landed), so flipping it today biases on a zero vector, and no
    # receipt has ever measured it. Graduates only after TCM velocity is
    # populated end-to-end AND an isolation receipt shows a delivered gain.
    ray_trace_theta: bool = False
    theta_weight: float = 1.0           # Softmax temperature on v·document dot product
    # EXPERIMENTAL, off by default (#219 slice 5) — Sprint 4 seeded
    # co-activation edges with Hebbian evidence decay: three-class edge
    # provenance (seeded / co_retrieved / cwola_validated), Laplace-smoothed
    # co_count vs miss_count per edge (wired: post-retrieval evidence update
    # in knowledge_store via retrieval/seeded_edges.py; seeds inserted by
    # scripts/backfill_seeded_edges.py). Off because flipping it starts
    # evidence WRITES on every retrieval (write amplification on read-heavy
    # serving) and no receipt has measured the edges improving delivered
    # recall. Flip to start evidence accumulation; graduates only with an
    # isolation receipt showing the edges earn their writes.
    seeded_edges_enabled: bool = False
    # WS3: cap on referenced definitions pulled in by symbol-graph expansion
    # (SYMBOL_REF). When more than `cap` candidates reference distinct defs, keep
    # the top-`cap` by structural-centrality PageRank. 0 disables symbol
    # expansion; <0 keeps all (unbounded — regresses budget-fill arms). Default
    # 8 recovers the WS2 fingerprint regression while preserving the packet gain.
    symbol_expansion_cap: int = 8
    # Tier 0.5 filename-anchor (2026-04-15 Dewey-pivot spike).
    # Dewey bench showed filename alone outperforms the full
    # project+module+filename bag by 24pp. Boosts documents whose
    # filename_stem matches a query term.
    filename_anchor_enabled: bool = True    # Stage-1 bench flip 2026-04-22: +12pp Dewey axis-2. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    filename_anchor_weight: float = 4.0     # Per-match boost (higher than Tier 1's 3.0)
    # BM25 shortlist post-filter (2026-04-22, research-review Pareto move 1).
    # When enabled, query_genes restricts its final ranking to documents that
    # cleared a BM25/FTS5 top-N pass — other tiers still accumulate scores,
    # but candidates BM25 would never surface are dropped before the sort.
    # Post-filter by design (isolates the ranking-set hypothesis from the
    # candidate-generation optimisation). Dark ship.
    bm25_shortlist_enabled: bool = True     # Keep on (2026-04-22 sprint): +1/8 ans_full, clean attribution. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    bm25_shortlist_size: int = 50           # BM25 top-N kept in the final ranking
    bm25_prefilter_enabled: bool = False
    bm25_prefilter_size: int = 200          # BM25 top-N fed into tier scoring
    # A4 / #205 candidate-pool-depth knob (2026-07-06). Overrides the Tier-3
    # FTS5 content-search fetch depth (legacy default: max_genes*4 = 48 at the
    # shipped max_genes=12). 0 = auto (legacy behavior). Widens ONLY the raw
    # candidate pool fed into tier scoring — the returned pool (max_genes*2)
    # and the delivery cap (max_genes) are unchanged, so a deeper pool cannot
    # trivially inflate gold_delivered. Lets the SIKE bedsweep isolate FTS
    # pool starvation (A4) from rank squeeze (B2) on the xl bed.
    fts5_candidate_depth: int = 0
    # Tier 5b: entity graph co-occurrence boost (Step 3C, 2026-05-08).
    # Documents sharing entity nodes with query terms get a score boost proportional
    # to entity overlap. Dark ship — flip to true for A/B.
    entity_graph_retrieval_enabled: bool = False
    # REMOVED (#593): BGE-M3 dense retrieval and the ANN gate are gone
    # (default off since 2026-08-15; four-scale isolation receipts measured
    # dense displacing gold at every scale,
    # docs/benchmarks/2026-08-14-encoder-isolation-scale-curve.md). Still
    # parsed so old configs load; true warns once that it is ignored. The
    # dense/ANN tuning knobs were deleted outright. Last tree with them: tag
    # tombstone/encoders-v0.13.1.
    dense_embedding_enabled: bool = False
    # Stage 3 (2026-05-08): Reciprocal Rank Fusion accumulator.
    # Spec: docs/specs/2026-05-08-stage-3-rrf-fusion.md.
    # v(N+1) flip (2026-07-06, J-space roadmap council): default is now
    # "rrf" — each tier writes both raw scores AND ranks the tier output
    # through the Fuser; the final sort uses fused scores. SIKE Run-2
    # measured rrf > additive +12pp gold_delivered on xl (0.74 vs 0.62;
    # docs/benchmarks/2026-07-06-sike-run2-fts-depth-fusion.md) — the
    # additive path mis-scales dense (×16 semantic arm) against the FTS
    # bm25 cap (6.0).
    # Issue #202: the per-tier weights below are rank post-multipliers.
    # The abstain gates run ratio-only
    # (pipeline/tier_logic.py skip_absolute_floors) because the absolute
    # floors were calibrated on additive scores.
    # Additive fusion was REMOVED in #593 PR F (RRF has been the default
    # since 2026-07-06; SIKE Run-2: +12pp gold_delivered). fusion_mode is
    # still parsed so old configs load: "additive" warns once and is
    # ignored, any other value but "rrf" fails at load. Last tree with
    # additive fusion: tag tombstone/encoders-v0.13.1.
    fusion_mode: str = "rrf"
    # rrf_k GRADUATED 60 → 20 (2026-08-28, wave-1 ranking-under-width,
    # docs/archive/superpowers/plans/2026-08-27-ranking-under-width-wave1.md): with
    # the all-classes eps_band map below, delivered_gold 0.555 → 0.630 and
    # r@12 0.651 → 0.681 on the 829k-scale v09x bed (n=470, paired +18/−4,
    # zero question-type regressions; receipts benchmarks/dogfood/erb/
    # receipts/ladder_v09x_w1c_*_2026-08-28.json). Sharper head: gold wins
    # by tier-head spikes, noise by multi-tier-mid presence (k=240 mirror
    # lost symmetrically). 60 restores the Cormack 2009 default.
    rrf_k: int = 20
    # Issue #260 (2026-07-12): rank/confidence-gated RRF. At true corpus scale
    # (829K ERB blob) unconditional RRF let the dense arm's near-random deep-rank
    # signal (median gold rank 50,357 in a ~178K pool) demote a gold that lexical
    # ranked well — fused gd_id-given-pooled 0.156 (10/64) INVERTED below lexical
    # 0.333 (21/63) (docs/research/2026-07-11-overnight-bench-results.md P7').
    # The gate makes an arm's RRF contribution count only where its own evidence
    # is trustworthy: gate_top_m keeps only a tier's top-M ranks (scale-free,
    # honest across every arm); gate_min_score keeps only entries with raw arm
    # score >= floor. Ships INERT — with rrf_gate_enabled=False (or both sub-
    # levers at their 0 sentinels) fused scores are byte-identical to today. A
    # default flip is gated on a bench receipt (next window). Only bites arms
    # with a deep candidate pool (dense ~178K); lexical/tag pools (~50) are
    # naturally shallower than any sane M, so a uniform top_m leaves them intact.
    rrf_gate_enabled: bool = False          # master switch; False == byte-identical legacy RRF
    rrf_gate_top_m: int = 0                 # 0 = ungated; else a tier contributes RRF mass only for its top-M ranks
    # 0.0 = ungated; else a tier's entry contributes only when its raw arm score
    # >= this. NOTE: raw scores are non-commensurate across arms (FTS negative-bm25
    # vs BGE cosine vs tag {0,3}), so a single global float is only honest when the
    # operator knows the arm mix — prefer rrf_gate_top_m on a mixed-arm store
    # (issue #260 v1; a per-arm dict floor is deferred).
    rrf_gate_min_score: float = 0.0
    # W2.1 COVER-edge walk: REMOVED (#593 PR E). Killed by receipt in PR
    # #408 (walk mass went to hubs, not gold). cover_walk_enabled is still
    # parsed so old configs load; true warns once that it is ignored. The
    # cover_walk_* tuning keys are deleted. Last tree with it: tag
    # tombstone/encoders-v0.13.1.
    cover_walk_enabled: bool = False
    # Issue #255 (PR-2, 2026-07-10): post-fusion rerank combinator. Under
    # fusion_mode=="rrf" the four rerank classes (authority / sema_boost /
    # party_attr / access_rate) combine with the fused RRF score via this
    # operator. Default "additive" is byte-identical to the shipped
    # fused+rerank_additive block (DEFECT-1 carrier, audit §3) so this knob
    # ships inert; the alternatives are bench-gated on the 50-needle beds.
    # Design: docs/research/2026-07-09-scoring-combinator-exploration.md.
    #   "additive"   — final = fused + rerank (current behavior).
    #   "fused_tier" — each rerank class becomes a rank contribution
    #                  (tier_weight/(k+rank)); no exchange rate to hand-pick.
    #   "eps_band"   — rerank breaks ties only inside a relative fused-score
    #                  band of width rerank_band_delta (a ratio, scale-free).
    #   "eps_band_coverage" — eps_band whose in-band tie-break is distinct
    #                  query-term coverage (W2.2-narrow, PR #428; KILLED by
    #                  receipt at 947k, +0/-0 delivered — kept as an arm).
    #   "off"        — pure fused ranking (rerank ignored; floor arm).
    # The valid set is retrieval/rerank_combinators.py::VALID_COMBINATORS
    # (single source of truth). rerank_combinator_by_class values are
    # validated against it at config load (RetrievalConfig.__post_init__);
    # this global rerank_combinator is validated in KnowledgeStore.__init__.
    # The list above is documentation only.
    rerank_combinator: str = "additive"     # one of VALID_COMBINATORS: additive | fused_tier | eps_band | eps_band_coverage | off
    # eps_band relative tie-band width δ (ratio of the leader's fused score).
    rerank_band_delta: float = 0.05
    # fused_tier uniform per-class rank post-multiplier (single weight — a
    # per-class weight would re-introduce hand-picked exchange rates).
    rerank_tier_weight: float = 1.0
    # Issue #255 (classifier-gated combinator, 2026-07-12): per-query-class
    # rerank combinator override map {classifier_class: combinator_name}. The
    # stage-0 rule-based query classifier assigns each query a class
    # (arithmetic / factual / procedural / multi_hop / default); a populated
    # entry makes THAT class use its mapped combinator instead of the global
    # rerank_combinator above. An empty map => every query uses the global
    # combinator (byte-identical fallback). The design is per-class (not a
    # global flip) because the winning combinator is CORPUS-DEPENDENT: the
    # desk test found rerank additives are load-bearing on literal beds while
    # eps_band/off win the semantic 10k ERB bed (docs/research/2026-07-10-
    # rerank-combinator-desktest.md + the 2026-07-11 semantic-arm re-run).
    # GRADUATED 2026-07-16 on the knob-graduation receipt (PR #293,
    # docs/research/2026-07-16-knob-graduation-receipts.md /
    # issues/255#issuecomment-5005983077): {multi_hop: eps_band,
    # default: eps_band} vs the empty-map control replicated flat delivery
    # (gold_delivered byte-identical) with the median gold rank halved on
    # both semantic beds (10k 10→5, 50k 12→6); lift was confined to the
    # mapped classes and unmapped rows (xl literal, 37/50 needles) came back
    # byte-identical, so this is now the shipped default. Keys are validated
    # against the classifier class set and values against VALID_COMBINATORS
    # at load (RetrievalConfig.__post_init__); an unknown key or value is a
    # hard config error (fail loud at load, not silently at query time).
    # Classifier disabled => map ignored, global combinator used. Pass an
    # explicit empty dict ({}) in TOML to restore the pre-graduation
    # byte-identical global-combinator behavior.
    # RE-GRADUATED 2026-08-28 to ALL FIVE classes (wave-1 ranking-under-
    # width, docs/archive/superpowers/plans/2026-08-27-ranking-under-width-wave1.md):
    # extending eps_band to arithmetic/factual/procedural was +3/−1 r@12 /
    # +7/−2 delivered on the 829k v09x bed and stacks with rrf_k=20 (combo
    # receipts ladder_v09x_w1c_*_2026-08-28.json). The band also PROTECTS
    # paraphrastic gold: unbanded additives (w1_map_empty arm) dropped
    # semantic r@12 0.32 → 0.16. Classifier_off still bypasses the map
    # entirely (#255 coupling — attributed 235/235 by that same arm).
    rerank_combinator_by_class: Dict[str, str] = field(
        default_factory=lambda: {
            "arithmetic": "eps_band",
            "factual": "eps_band",
            "procedural": "eps_band",
            "multi_hop": "eps_band",
            "default": "eps_band",
        }
    )
    # Issue #255 / audit §4 item 5 (2026-07-10): post-fusion BLEND layer mode.
    # The blend layer (cymatics 0.5 / harmonic_bin 1.5 / TCM 0.3) mutates
    # ``genome.last_query_scores`` AFTER fusion, on whatever scale the map
    # carries (DEFECT class 2d, audit §2d) — a mild nudge on additive scores,
    # an overwrite on RRF scores — and it also contaminates the ``[know]``
    # logistic inputs, which read the mutated map. GRADUATED 2026-07-13 on the
    # serving-profile receipt (docs/research/2026-07-12-blend-serving-receipt.md):
    # scale_relative replicated flat-to-positive on 5/6 serving cells and best-
    # on-10k-semantic, so it is now the default; off was REJECTED for serving
    # (delivery inverts on all 6 serving cells despite zeroing inversions).
    # Design + exact scale_relative mapping: cymatix_context/scoring/blend.py.
    #   "legacy"         — absolute additive blend (pre-graduation default;
    #                      BYTE-IDENTICAL to the original inline block. Set
    #                      explicitly to restore the old behavior).
    #                      DEPRECATED-FOR-REMOVAL (2026-07-13 council 3/3
    #                      CONCUR): condition-gated, not calendar-gated —
    #                      see cymatix_context/scoring/blend.py module
    #                      docstring for the four removal conditions.
    #                      Explicit selection now logs a one-time warning
    #                      (__post_init__ below).
    #   "scale_relative" — each absolute blend bonus b becomes a bounded
    #                      multiplier (1 + b/S_REF, S_REF a documented module
    #                      constant in blend.py) of the candidate's own score
    #                      (order-preserving under uniform rescale). DEFAULT
    #                      since 2026-07-13 — see the receipt doc above.
    #   "off"            — skip the blend mutations of last_query_scores entirely
    #                      (pure fused ranking; the rerank/truncation side effect
    #                      still runs). Clears the desk-test off-cell inversion
    #                      floor (docs/research/2026-07-10-rerank-combinator-desktest.md §5)
    #                      but REJECTED for serving: delivery inverts on all 6
    #                      serving cells (see the receipt doc above).
    # "legacy" was REMOVED in #593 PR F: still parsed, warns once, and runs
    # scale_relative.
    blend_mode: str = "scale_relative"      # scale_relative (default) | off
    fts5_weight: float = 12.0               # BM25-dominant RRF default (Probe 3b 10-bed receipt: +3.7pp macro r@12)
    tag_exact_weight: float = 1.0           # reduced under BM25-dominant RRF
    tag_prefix_weight: float = 0.5          # reduced under BM25-dominant RRF
    # Issue #327 (2026-07-31 tagger A/B, docs/benchmarks/2026-07-31-tagger-
    # ab-tag-flood.md): Tier-1 scores a flat weight per matched tag with no
    # corpus-frequency discipline, so a tag on 25%+ of the corpus ('cymatix'
    # on 1,596/6,276 genes) floods the pool and drowns gold. When true, each
    # matched tag's contribution is scaled by selectivity log(N/df)/log(N)
    # (df=1 → 1.0, ubiquitous → ~0.0) — scale, don't drop. Default off
    # pending the A/B receipt; target set by the tagger-ablation Arm D
    # (density-only relief reached recall@12 0.833 vs flat-tag 0.667).
    tag_idf_enabled: bool = False
    # #327 second iteration (2026-07-31): IDF *scaling* measured NULL on
    # both beds — under RRF the flood is tier MEMBERSHIP, not score
    # magnitude (flood-tied genes stay tied when scaled uniformly). This
    # cap EXCLUDES a tag from Tier-1 when its df exceeds this fraction of
    # the corpus (0.0 = off). Tag-side drop is not covered by the query-
    # side "scale, don't drop" verdict — the tag is not query signal, it
    # is index noise above this coverage.
    tag_df_cap: float = 0.0
    lex_anchor_weight: float = 0.75         # idf coeff; reduced under BM25-dominant RRF
    harmonic_weight: float = 1.0            # per-link weight; cap = 3.0 × this (3.0)
    # #431: execute oversized harmonic pools using temporary candidate
    # storage. Off until paired measurements on a populated link bed pass.
    harmonic_batching_enabled: bool = False
    entity_graph_weight: float = 0.5        # per-row bonus; cap = 4.0 × this (2.0)
    # Tier-0 path_key_index (PKI) read gate: REMOVED (#593 PR E). Off by
    # default since 2026-08-17 (#370: -1 delivered needle at n=469).
    # pki_enabled is still parsed so old configs load; true warns once that
    # it is ignored. pki_weight is deleted, and ingest no longer writes
    # path_key_index rows (the table stays readable on old stores). Last
    # tree with it: tag tombstone/encoders-v0.13.1.
    pki_enabled: bool = False
    # Note: filename_anchor_weight, sr_weight reuse their existing knobs above.

    # ── Sharded-retrieval fetch depth + co-activation budget (#222/#223) ──
    # These bind ONLY on the sharded read path (ShardRouter); blob mode never
    # constructs a router, so they are inert there. Threaded to the router via
    # open_read_source -> ShardedGenomeAdapter -> ShardRouter. Defaults
    # reproduce the dark-shipped env-knob
    # behaviour byte-for-byte and keep the sharded merge identical to today.
    #
    # #222 per-shard fetch depth: the router fetches max_genes * multiplier
    #   candidates per shard before the cross-shard merge. multiplier=2.0 is
    #   the legacy flat 2× cut. scale_with_shards amplifies the multiplier by
    #   sqrt(n_shards) (clamped to 10×max_genes) so populous many-shard
    #   corpora oversample each shard deeply enough that a mid-shard gold
    #   survives to the merge. CYMATIX_SHARD_FETCH_FACTOR (int) overrides.
    shard_fetch_multiplier: float = 2.0
    shard_fetch_scale_with_shards: bool = False
    # #223 co-activation reserved budget: reserve up to N of the final
    #   2×max_genes output slots for newly graph-promoted (co-activated) docs
    #   so a link-discounted gold isn't truncated by lexical incumbents.
    #   0 = legacy (no reservation). CYMATIX_SHARD_COACT_RESERVE (int) overrides.
    #   coact_link_boost is the discount a linked doc enters at (× its source
    #   doc's corrected score); 0.5 == the shipped constant.
    coact_reserved_slots: int = 0
    coact_link_boost: float = 0.5
    # ── #121 doc-type boost mode (#264) ───────────────────────────────
    # Router-only. Controls how the README/CLAUDE/INDEX summary-doc lift
    # (#121) is applied on the cross-shard merge. DEFAULT-INERT: "additive"
    # reproduces the shipped fixed ×DOC_TYPE_BOOST (1.15) post-multiply on
    # the IDF-corrected score, byte-for-byte. The 1.15× multiplier was
    # calibrated on additive/BM25-scale per-shard margins; production
    # per-shard Genomes now score in RRF (fusion_mode="rrf"), which
    # compresses intra-shard margins to ~1.6% so the fixed multiplier
    # becomes decisive on nearly every candidate pair (#264). Two honest
    # RRF-native alternatives, both bench-gated behind this knob:
    #   "off"  — skip the boost entirely (the flip case resolves because
    #            the unboosted impl file already out-ranks the README).
    #   "rank" — apply the boost as a rank-domain tier input to the
    #            cross-shard Fuser (#264 candidate b) instead of a
    #            magnitude multiply; final merge sorts primarily by the
    #            rank-fused score so a summary doc can only reorder genuine
    #            rank near-ties, never leapfrog a doc that dominates the
    #            shard ranks. Scale-free under both fusion modes.
    # Inert on blob/single-shard paths (no ShardRouter constructed).
    doc_type_boost_mode: str = "additive"
    # #327: scale the +2.0 source-authority boost by how selective the
    # matching query term is across source paths. Off = today's behaviour
    # byte-for-byte, where a query naming the project boosts every gene in
    # it equally (measured: "cymatix" matches 88% of dogfood paths).
    authority_path_selectivity: bool = False

    # ── Issue #341 — query-time cross-encoder rerank wiring ────────────
    # Stage 3 of the 7-stage pipeline (CLAUDE.md): an optional CPU/GPU
    # cross-encoder re-scores the retrieved candidate pool before splice.
    # LIVE, not a seam stub: KnowledgeStore.query_docs (post-fusion) calls it
    # pre-cap and
    # count-preserving — the store hands back the same number of documents
    # on both arms, only the membership/order changes. Ships DEFAULT-OFF
    # (rerank_enabled False reproduces the pre-#341 pipeline byte-for-byte);
    # measured effect + cost live in
    # docs/benchmarks/2026-08-07-rerank-wiring-receipts.md.
    rerank_enabled: bool = True             # Master switch; true with model-free "coverage" rerank by default
    # Candidates fed through the reranker before the pool is cut back
    # to max_genes. Must be >= 1 (enforced in __post_init__) — rerank over
    # zero candidates is a config error, not a silent no-op.
    rerank_depth: int = 50
    rerank_model: str = "coverage"          # Model-free Rust/Python coverage rerank by default (no neural model loaded)
    # EXPERIMENTAL opt-in cross-encoder depth cascade (retrieval/xenc_cascade.py).
    # Empty list = off (the single-shot rerank_depth pass above, unchanged).
    # e.g. [24, 50, 200]: score fused ranks 1-24, widen to 25-50 and then 51-200
    # only while the best score is below rerank_cascade_tau; the deepest depth
    # replaces rerank_depth as the pool width. Ignored for rerank_model "coverage".
    rerank_cascade_depths: List[int] = field(default_factory=list)
    # In the scorer's own units: raw logits from the Rust rerank daemon
    # (3.6 = the #607 harness value for bge-reranker-v2-m3), sigmoid
    # probabilities from the in-process rerank_backend.
    rerank_cascade_tau: float = 3.6
    # Pair text the cross-encoder scores: "summary" = summary [domains]
    # (#341 form) or "query_window" = [source_id] + query-centred body snippet.
    rerank_pair_text: str = "summary"
    # Opt-in profile-specific parent-folder entity+period pre-filter for
    # filing/tabular corpora (e.g. FinanceBench: 0.133 -> 0.327 r@12).
    # Keep false for multi-folder email/chat/code corpora.
    filing_scope_enabled: bool = False
    # Long-query SQLite FTS5 escape when Tantivy sidecar is active: queries
    # with >= N BM25 terms read SQLite FTS5 (OR matching over genes_fts, whose
    # text is source_id + tags + content; default unicode61 tokenizer, NOT
    # Porter) instead of Tantivy. Default OFF since 2026-12-06: on the lean
    # ERB 947k bed it fired on 452/470 queries and took p50 150 -> 3,119 ms
    # (10 workers) for a net -3 delivered needles when off (+7/-10, 0.7319 ->
    # 0.7255). Opt in per corpus if a paired receipt shows it pays.
    long_query_fts5_min_terms: int = 10
    long_query_fts5_fallback: bool = False
    # Long multi-line queries (bug reports): the first line's BM25 score is
    # added again, times this, so the body does not drown the title out
    # (#620). 0 = off. One-line and short queries are never affected, nor is
    # a first line over 20 words or one spoken to the reader ("I will ...").
    query_title_weight: float = 3.0
    # Distinct search terms a query needs before its first line counts as a
    # title for query_title_weight.
    query_title_min_terms: int = 24
    # Tantivy sidecar schema (native ABI 10). "v2" (default since 2026-12-07) =
    # body_exact (unicode61) + body_stem (split + English Porter) + meta
    # (gene_id + source_id path parts). "v1" = the legacy single body field.
    # Read when a sidecar is BUILT (rebuild_sidecars / build_bm25_index); at
    # query time the schema comes from the index itself, so an existing v1
    # sidecar keeps serving v1 until it is rebuilt. The three boosts weight the
    # v2 fields at query time (0 drops a field) and are ignored by v1 sidecars.
    # v1 -> v2 at e=1.0 s=0.35 m=0.5 (escape off): delivered +160/-42 over
    # 7,039 needles on the 10-bed board (BASELINES 2026-12-07-tantivy-v2-board).
    # Equal weights e=s=m=1.0 since the per-bed boost sweep on the same beds:
    # delivered +122/-33 vs 0.35/0.5, no bed net-negative, lean ERB +9/-5; raw
    # search latency unchanged (BASELINES 2026-12-07-tantivy-v2-boosts). Meta
    # alone above 1.0 helps code/path beds but costs ERB (meta 2.0: -36).
    tantivy_schema: str = "v2"
    tantivy_exact_boost: float = 1.0
    tantivy_stem_boost: float = 1.0
    tantivy_meta_boost: float = 1.0
    # Per-query-class override, same resolution contract as
    # rerank_combinator_by_class above (see resolve_class_flag in
    # retrieval/rerank_combinators.py): an explicit class key wins, else
    # "default", else None (fall back to the global rerank_enabled).
    # Empty map (the default) is a no-op — every class uses the global
    # flag. Validated at load: an unknown class key or non-bool value
    # is a hard config error (fail loud at load, not silently at query time).
    rerank_enabled_by_class: Dict[str, bool] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # #264: validate the doc-type boost mode now so a typo in
        # [retrieval] doc_type_boost_mode fails fast at config load rather
        # than silently at merge time. The ShardRouter re-validates the
        # fanned kwarg for the direct-construction path.
        if self.doc_type_boost_mode not in ("additive", "rank", "off"):
            raise ValueError(
                "[retrieval] doc_type_boost_mode must be 'additive', 'rank' "
                f"or 'off', got {self.doc_type_boost_mode!r}"
            )

        # Issue #255 (classifier-gated combinator): fail loud at config load on
        # a typo'd class key or combinator name in rerank_combinator_by_class,
        # rather than silently at query time. Empty map (the default) is a
        # no-op, so untouched configs never enter this branch. Lazy imports
        # avoid an import cycle (config is imported very early).
        if self.rerank_combinator_by_class:
            from .retrieval.query_classifier import VALID_QUERY_CLASSES
            from .retrieval.rerank_combinators import VALID_COMBINATORS
            for _cls, _comb in self.rerank_combinator_by_class.items():
                if _cls not in VALID_QUERY_CLASSES:
                    raise ValueError(
                        "[retrieval] rerank_combinator_by_class: unknown query "
                        f"class {_cls!r} (expected one of {VALID_QUERY_CLASSES})"
                    )
                if _comb not in VALID_COMBINATORS:
                    raise ValueError(
                        "[retrieval] rerank_combinator_by_class["
                        f"{_cls!r}] = {_comb!r}: unknown combinator "
                        f"(expected one of {VALID_COMBINATORS})"
                    )


        # Issue #341: rerank_enabled_by_class validation — mirrors the
        # rerank_combinator_by_class block above (unknown class key fails
        # loud at load). Empty map (the default) is a no-op.
        if self.rerank_enabled_by_class:
            from .retrieval.query_classifier import VALID_QUERY_CLASSES
            for _cls, _flag in self.rerank_enabled_by_class.items():
                if _cls not in VALID_QUERY_CLASSES:
                    raise ValueError(
                        "[retrieval] rerank_enabled_by_class: unknown query "
                        f"class {_cls!r} (expected one of {VALID_QUERY_CLASSES})"
                    )
                if not isinstance(_flag, bool):
                    raise ValueError(
                        "[retrieval] rerank_enabled_by_class["
                        f"{_cls!r}] = {_flag!r}: value must be a bool"
                    )

        # Issue #341: rerank_depth is a candidate count — a rerank pass over
        # zero (or fewer) candidates is a config error, not a silent no-op.
        if self.rerank_depth < 1:
            raise ValueError(
                f"[retrieval] rerank_depth must be >= 1, got {self.rerank_depth}"
            )
        if self.tantivy_schema not in ("v1", "v2"):
            raise ValueError(
                f"[retrieval] tantivy_schema must be \"v1\" or \"v2\", got {self.tantivy_schema!r}"
            )
        for _name in ("tantivy_exact_boost", "tantivy_stem_boost", "tantivy_meta_boost",
                      "query_title_weight"):
            if float(getattr(self, _name)) < 0.0:
                raise ValueError(f"[retrieval] {_name} must be >= 0, got {getattr(self, _name)}")
        _cd = list(self.rerank_cascade_depths or [])
        if any(int(d) < 1 for d in _cd) or any(b <= a for a, b in zip(_cd, _cd[1:])):
            raise ValueError(
                "[retrieval] rerank_cascade_depths must be strictly increasing "
                f"positive ints, got {self.rerank_cascade_depths!r}"
            )
        from .retrieval.xenc_cascade import PAIR_TEXT_MODES
        if self.rerank_pair_text not in PAIR_TEXT_MODES:
            raise ValueError(
                f"[retrieval] rerank_pair_text must be one of {PAIR_TEXT_MODES}, "
                f"got {self.rerank_pair_text!r}"
            )

        # #593 PR F: "additive" is a removed value (warns once at load and
        # is ignored); anything else but "rrf" is a config error.
        if self.fusion_mode not in ("rrf", "additive"):
            raise ValueError(
                f"[retrieval] fusion_mode must be 'rrf', got {self.fusion_mode!r}"
            )


@dataclass
class AbstainClassFloors:
    """Stage 4 per-classifier confidence floors.

    Replaces the global ``TIGHT_SCORE_FLOOR=5.0`` / ``FOCUSED_SCORE_FLOOR=2.5``
    / ``FOCUSED_SCORE_FLOOR_FOR_ABSTAIN=2.5`` constants in
    ``context_manager.py:946-989`` with per-class values calibrated from
    ``located_n1000.json`` score distributions.

    Spec: docs/specs/2026-05-08-stage-4-threshold-calibration.md §4 + §6.
    """
    # p85 of MISS scores — anything strictly below this is abstain.
    abstain_top: float = 2.5
    # p25 of HIT scores — at-or-above this enters FOCUSED tier (with ratio gate).
    focused_top: float = 2.5
    # p60 of HIT scores — at-or-above this enters TIGHT tier (with ratio gate).
    tight_top: float = 5.0
    # Per-class foveated splice power-law exponent. Replaces
    # ``budget.foveated_alpha`` when ``[abstain].mode = "per_classifier"``.
    foveated_alpha: float = 1.0


@dataclass
class AbstainConfig:
    """Stage 4 abstain/floor configuration block.

    ``mode``:
      - ``"global"`` (default) preserves Stage-3 behavior byte-for-byte —
        the hard-coded floors in ``context_manager.py`` apply unchanged.
      - ``"per_classifier"`` consults ``per_class[cls]`` (with ``default``
        fallback). Loader RAISES ``ConfigError`` if any required block is
        missing.

    Issue #207 item 4 (default-inert): ``ratio_threshold`` /
    ``ratio_threshold_rrf_norm`` expose the previously hard-coded ABSTAIN
    ratio gates in ``pipeline/tier_logic.py``. NOTE: the abstain *absolute*
    floors (``AbstainClassFloors``) were additive-calibrated and are bypassed
    under RRF fusion — the ratio gate runs alone there (issue #115). Exposing
    these thresholds as knobs does NOT recalibrate them; recalibration is
    #287's scope.
    """
    mode: str = "global"
    ratio_threshold: float = 1.8  # Issue #207 item 4: ABSTAIN ratio gate under additive fusion (legacy top/mean ratio). Prior literal ABSTAIN_RATIO_THRESHOLD=1.8 in pipeline/tier_logic.py. Additive-calibrated; exposing it does not recalibrate it (#287).
    ratio_threshold_rrf_norm: float = 1.5  # Issue #207 item 4: ABSTAIN ratio gate under RRF fusion (baseline-subtracted norm ratio, issue #115). Prior literal ABSTAIN_RATIO_THRESHOLD_RRF_NORM=1.5 in pipeline/tier_logic.py. Under RRF the absolute floors are bypassed and this gate runs alone.
    per_class: Dict[str, AbstainClassFloors] = field(default_factory=dict)

    def floors_for(self, cls: Optional[str]) -> AbstainClassFloors:
        """Per-spec lookup with ``default`` fallback.

        Returns the global-equivalent floors when ``mode == "global"``.
        """
        if self.mode == "global":
            # Identity floors — context_manager uses its hard-coded constants
            # in this branch and never consults this object except for telemetry.
            return AbstainClassFloors()
        if cls and cls in self.per_class:
            return self.per_class[cls]
        if "default" in self.per_class:
            return self.per_class["default"]
        # Last-resort identity — should not happen if loader validation passed.
        return AbstainClassFloors()


@dataclass
class ClassifierConfig:
    """Upstream rule-based query classifier / injection router.

    When enabled, contributes a decoder-mode hint and an assembly-stage
    document-count cap to build_context(). See
    docs/specs/2026-04-29-query-classifier-injection-router-design.md.
    """
    enabled: bool = True


# Ship-time [know] defaults (Stage 6 spec §3 + Stage 7 b5). These literals
# MUST stay equal to scoring/know_calibration.py's DEFAULT_* constants —
# tests/test_config_default_honesty.py cross-checks the two modules so they
# cannot drift apart again.
_KNOW_DEFAULT_BETAS: tuple = (-2.0, 2.0, 1.5, 0.7, 1.8, 1.5)
_KNOW_DEFAULT_S_REF: float = 1.0
_KNOW_DEFAULT_G_REF: float = 0.5
_KNOW_DEFAULT_EMIT_FLOOR: float = 0.55
_KNOW_DEFAULT_STALE_AFTER_DAYS: int = 30
# Feature count of the [know] logistic (betas = intercept + one per feature).
_KNOW_N_FEATURES: int = len(_KNOW_DEFAULT_BETAS) - 1
# Input names in beta order (== scoring.know_calibration.FEATURE_NAMES).
_KNOW_FEATURE_NAMES: tuple = (
    "top_score", "score_gap", "lexical_dense_agree", "coordinate_confidence", "freshness_min",
)


@dataclass
class KnowConfig:
    """[know] — Stage 6/7 KnowBlock confidence logistic + staleness window.

    Folded into the config system on 2026-06-12 (default-honesty pass):
    these keys were previously parsed OUT-OF-BAND by
    ``scoring/know_calibration.py``'s shadow loader, so /health, docs and
    the loader disagreed about what the real knobs were (CLAUDE.md
    advertised non-existent ``confidence_floor`` / ``margin_threshold``).
    Field names/defaults == the shadow loader's ship-time values
    (spec docs/specs/2026-05-08-stage-6-know-miss-blocks.md §3, §11).

    ``scoring.know_calibration.load_calibration_from_toml`` now delegates
    here; ``calibration_from_config`` converts this block into the frozen
    ``KnowCalibration`` bundle the logistic consumes.
    """
    # Probability floor below which no KnowBlock is emitted (falls through
    # to MissBlock(reason="sparse")).
    emit_floor: float = _KNOW_DEFAULT_EMIT_FLOOR
    # tanh feature-scale references for top_score / score_gap.
    s_ref: float = _KNOW_DEFAULT_S_REF
    g_ref: float = _KNOW_DEFAULT_G_REF
    # (b0, b1..b5) — intercept + 5 feature coefficients (Stage 7 added b5
    # for freshness_min). Malformed/odd-length lists soft-fail to defaults
    # at load time so a bad calibration write can never break retrieval.
    betas: List[float] = field(default_factory=lambda: list(_KNOW_DEFAULT_BETAS))
    # Written by scripts/calibrate_know_confidence.py; None = uncalibrated.
    calibrated_at: Optional[str] = None
    calibrated_on_n: Optional[int] = None
    # Stage 4 (spec §9, issue #63): age in days after which the /context
    # response flags ``calibration_stale``.
    stale_after_days: int = _KNOW_DEFAULT_STALE_AFTER_DAYS
    # Issue #482: per-feature value (b1..b5 order, feature space) used when an input is unavailable — no dense lane, nothing delivered, freshness unknown; normally the calibration-set means. None = legacy: unavailable inputs contribute nothing.
    neutral: Optional[List[float]] = None
    # Issue #482: the inputs available when the betas were fit (names from top_score, score_gap, lexical_dense_agree, coordinate_confidence, freshness_min). Inputs outside it, or that the enabled lanes cannot produce, count as unavailable, and /context warns calibration_profile_mismatch. None = fit profile not recorded.
    fitted_inputs: Optional[List[str]] = None
    # Issue #482: which formula produces know confidence. "legacy" = the betas above. "lanes" = dense-free logistic over what every query has (score shape, coordinate_confidence, lane agreement; scoring/know_lanes.py) using lanes_intercept + lanes_betas. The gates before confidence (abstain, freshness, supersession) are the same either way.
    model: str = "legacy"
    # Issue #482: intercept of the "lanes" model (written by scripts/fit_know_lanes.py).
    lanes_intercept: float = 0.0
    # Issue #482: {feature name: beta} for the "lanes" model; names from scoring/know_lanes.FEATURE_NAMES, absent names weigh 0 (written by scripts/fit_know_lanes.py).
    lanes_betas: Dict[str, float] = field(default_factory=dict)
    # Issue #482: per-store Platt rescale of the "lanes" logit, z' = a*z + b (written by scripts/calibrate_know_store.py from this store's own labelled queries). 1.0 / 0.0 = identity.
    lanes_platt_a: float = 1.0
    # Issue #482: per-store Platt offset for the "lanes" logit (see lanes_platt_a).
    lanes_platt_b: float = 0.0
    # Issue #482: HF cross-encoder whose fused top-1/top-2 scores feed the "lanes" model's ce_top1/ce_margin features (e.g. "cross-encoder/ms-marco-MiniLM-L-6-v2", scored through the shared rerank backend). "" = off: no CE call per query. Needs betas fit with scripts/fit_know_lanes.py --features ce.
    lanes_ce_model: str = ""


@dataclass
class PLRConfig:
    """Stacked PLR query-confidence head (STATISTICAL_FUSION.md §C3).

    Attaches a `plr_confidence` log-odds signal to /context/packet responses
    when a trained artifact is on disk. Bench-gated on 2026-05-12 (#74) and
    enabled by default since the 2026-06-12 default-honesty pass (aligned
    with shipped cymatix.toml); soft-fails to "PLR unavailable" when no
    artifact exists, so a fresh install pays nothing.

    The current artifact is a **query-quality head** (same score for all documents
    in a retrieval) rather than the per-(q,g) ranker the spec originally
    described. See `cymatix_context/fusion_plr.py` docstring and
    STATISTICAL_FUSION.md §C3 addendum for the trade-off.
    """
    enabled: bool = True  # default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass) — bench-gated #74; soft-no-op without artifact
    model_path: str = "training/models/stacked_plr.joblib"
    # SHA256 of the artifact — when set, load refuses to proceed unless the
    # file's digest matches. Empty string = trust the sidecar .sha256 next
    # to the artifact (written by the trainer). Set a pinned hex digest in
    # cymatix.toml if you want explicit operator-level pinning. Wired
    # through the server's get_fuser call since #219 slice 5 — before that
    # it was parsed but never passed, so a configured pin silently did
    # nothing (only the sidecar path was live).
    expected_sha256: str = ""
    # Threshold the fuser's `prob_B` is compared against to emit a coarse
    # "likely-to-re-query" boolean alongside the log-odds. 0.5 is the
    # symmetric default; tune only with bench evidence.
    high_risk_threshold: float = 0.5


@dataclass
class SystemOneConfig:
    """Optional System One packet judge (EXPERIMENTAL, default off).

    A "System One" model answers typed questions with calibrated
    probabilities instead of generated text; TypeSafe's Jev is the reference
    provider. When enabled, /context/packet gains an additive ``system_one``
    block: the probability that the packet states the answer (one question-
    type call + one packet call), and, with ``rerank_items``, a per-item
    answers probability that reorders items inside each evidence bucket
    (one call per item). It never drops items and never changes the
    know/miss contract. Receipts: ERB 947k packet know/miss AUROC 0.900
    without cymatix rankings in the request, gold MRR 0.69 -> 0.91 under
    the rerank (docs/benchmarks/2026-10-23-jev-system-one-packet-judge.md).

    Enabling it sends the query and the packet's item text to the provider.
    The key is read from the ``api_key_env`` environment variable, never
    from TOML.
    """
    # Master switch. Off = no provider calls and no `system_one` block.
    enabled: bool = False
    # Provider endpoint taking POST {model, state, questions}.
    url: str = "https://api.typesafe.ai/v1/systemone"
    # Provider model id; the response's resolved version is echoed in the block.
    model: str = "jev-latest"
    # Name of the environment variable holding the provider key (never the key).
    api_key_env: str = "TYPESAFE_API_KEY"
    # Per-request HTTP timeout, seconds.
    timeout_s: float = 30.0
    # Pacing floor between provider requests (conservative workload budget).
    min_interval_s: float = 0.3
    # answers_p >= know_threshold -> verdict "know". 0.5 measured accuracy
    # 0.80 on ERB 947k; 0.7 trades recall for precision (see the receipts).
    know_threshold: float = 0.5
    # Per-item calls reorder items inside verified / stale_risk by answers_p.
    rerank_items: bool = False
    # Per-item text cap sent to the provider (Jev's per-question budget is
    # ~150k chars across the packet).
    max_item_chars: int = 8000

    def __post_init__(self) -> None:
        if not 0.0 <= self.know_threshold <= 1.0:
            raise ValueError("[system_one] know_threshold must be in [0, 1]")
        if self.timeout_s <= 0:
            raise ValueError("[system_one] timeout_s must be positive")
        if self.max_item_chars < 1:
            raise ValueError("[system_one] max_item_chars must be positive")


@dataclass
class HeadroomConfig:
    """Headroom proxy lifecycle controls — launcher only.

    Headroom is a separate process (headroom-ai[proxy]) that serves a
    compression proxy + dashboard at `http://{host}:{port}/dashboard`.
    When ``autostart`` is true, the launcher spawns it as a child and
    surfaces it in the tray menu. When it's already running on
    ``port``, the launcher **adopts** the existing process rather than
    spawning a duplicate — the adopted process survives launcher Quit.

    ``enabled`` controls the proxy lifecycle (start / adopt the process).
    ``route_upstream`` controls whether cymatix's chat upstream is
    rewritten to dial this proxy. Separate concerns: you may want the
    proxy + dashboard running without the chat redirect, or vice versa.
    ``enabled`` defaults on (2026-06-12 default-honesty pass, aligned with
    shipped cymatix.toml) — the launcher adopts/spawns the proxy and no-ops
    when the [codec] extra isn't installed. ``route_upstream`` stays off
    so a fresh install never silently rewrites the upstream to a proxy
    that isn't actually running. The
    ``CYMATIX_HEADROOM_ROUTE_UPSTREAM_AUTO`` env var (truthy → force on,
    falsy → force off, unset → defer to config) continues to work as a
    per-launch override.
    """
    enabled: bool = True                # Master switch; false = do nothing. Default aligned with shipped cymatix.toml (2026-06-12 default-honesty pass)
    autostart: bool = True              # When enabled: adopt if running, spawn if not
    host: str = "127.0.0.1"
    port: int = 8787
    mode: str = "token"                 # "token" | "cache" (passed to --mode)
    dashboard_path: str = "/dashboard"  # Appended to http://{host}:{port}
    route_upstream: bool = False        # When true: launcher points cymatix's chat upstream at this proxy


@dataclass
class EncoderDaemonConfig:
    """[encoder_daemon] — remote cross-encoder rerank server (#593 keeps this).

    ``url`` (env ``CYMATIX_ENCODER_URL`` wins) points the cross-encoder
    rerank seam (``[retrieval] rerank_enabled``, ``backends/rerank_backend``)
    at a server for ``POST /encode/rerank``, such as
    ``native/rerank-daemon`` (#602). Empty (the default) scores rerank
    in-process. The Python ``cymatix_context.encoder_daemon`` and the dense,
    SPLADE and SEMA remote paths were removed (#593; last tree with them:
    tag ``tombstone/encoders-v0.13.1``), so nothing else reads this url.
    Timeouts and the retry cooldown are env-tunable constants in
    ``backends/encoder_client.py``.
    """

    url: str = ""


@dataclass
class Hardware:
    """[hardware] config — see docs/specs/2026-05-04-hardware-detection-design.md.

    device: ``auto`` | ``cuda`` | ``rocm`` | ``mps`` | ``cpu``. Wired into
    ``hardware.init_from_config()`` at server startup.

    batch_sizes: per-model overrides applied on top of the auto-detected
    table. Empty dict means "use the table". The TOML literal string
    ``"auto"`` is also accepted and equivalent to ``{}``.

    low_vram_threshold_gb: under this VRAM tier the operator may want
    fp8 / quantized variants. Surfaced for downstream consumers; not
    used by the picker itself.
    """
    device: str = "auto"
    # 2026-08-04 per-layer device pins (CUDA A/B enablement): each encoder
    # layer can be pinned independently — GPU for fast benchmarking, CPU for
    # the cheaper-to-operate profile. "auto" inherits the global `device`
    # resolution. rerank_device is consumed when the pre-cap cross-encoder
    # rerank lands. (sema_device went with SEMA in #593.)
    rerank_device: str = "auto"
    batch_sizes: Dict[str, int] = field(default_factory=dict)
    low_vram_threshold_gb: float = 4.0
    # #219 slice 2: when true (default), heavy encoders (DeBERTa
    # rerank/splice) are armed lazily and load on FIRST USE; when
    # false, restore the pre-slice eager warmup at manager init for
    # operators who want first-query latency paid at boot. spaCy was
    # already first-use-lazy and ignores this knob.
    lazy_encoders: bool = True


@dataclass
class VaultTracesConfig:
    """Per-trace TTL/rollup knobs — see [vault.traces] in cymatix.toml."""

    enabled: bool = True
    retention_hours: int = 48
    max_retention_hours_hard: int = 720  # 30 days; 0 disables
    max_count: int = 10_000  # v1.1: not yet enforced
    rollup_enabled: bool = True
    rollup_shard: str = "hour"  # "hour" | "daily"
    prune_interval_minutes: int = 60
    trigger_only: bool = False  # v1.1: not yet enforced


@dataclass
class VaultConfig:
    """Obsidian vault export settings — off by default (enabled = False)."""

    enabled: bool = False
    path: str = "~/.cymatix/vault"
    party_id: str = ""  # empty = use server's primary party
    fan_out_threshold: int = 5000
    redact_body: bool = False
    stale_threshold: float = 0.5
    traces: VaultTracesConfig = field(default_factory=VaultTracesConfig)


@dataclass
class CymatixConfig:
    ribosome: RibosomeConfig = field(default_factory=RibosomeConfig)
    budget: BudgetConfig = field(default_factory=BudgetConfig)
    genome: GenomeConfig = field(default_factory=GenomeConfig)
    server: ServerConfig = field(default_factory=ServerConfig)
    telemetry: TelemetryConfig = field(default_factory=TelemetryConfig)
    trace: TraceConfig = field(default_factory=TraceConfig)
    ingestion: IngestionConfig = field(default_factory=IngestionConfig)
    context: ContextConfig = field(default_factory=ContextConfig)
    cymatics: CymaticsConfig = field(default_factory=CymaticsConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    # Stage 4 (2026-05-08) per-classifier confidence floors.
    abstain: AbstainConfig = field(default_factory=AbstainConfig)
    session: SessionConfig = field(default_factory=SessionConfig)
    plr: PLRConfig = field(default_factory=PLRConfig)
    # Optional System One packet judge (experimental, default off).
    system_one: SystemOneConfig = field(default_factory=SystemOneConfig)
    headroom: HeadroomConfig = field(default_factory=HeadroomConfig)
    classifier: ClassifierConfig = field(default_factory=ClassifierConfig)
    # Stage 6 KnowBlock calibration — folded in from the know_calibration
    # shadow loader (2026-06-12 default-honesty pass).
    know: KnowConfig = field(default_factory=KnowConfig)
    hardware: Hardware = field(default_factory=Hardware)
    vault: VaultConfig = field(default_factory=VaultConfig)
    synonym_map: Dict[str, List[str]] = field(default_factory=dict)
    # Fork 1 slice 1: optional shared encoder daemon (docs/design/2026-08-05-
    # fork1-slice1-contract.md). url="" = off = in-process (default).
    encoder_daemon: EncoderDaemonConfig = field(default_factory=EncoderDaemonConfig)
    # Phase 3: in-process delta sync of tracked source folders.
    sync: SyncConfig = field(default_factory=SyncConfig)
    # Multi-lane serving: extra launcher-supervised instances ([[lanes]]).
    lanes: List[LaneConfig] = field(default_factory=list)
    # Optional add-ons ([plugins]).
    plugins: PluginsConfig = field(default_factory=PluginsConfig)
    # Per-request retrieval profiles ([retrieval_profiles.<name>]): validated
    # flat {key: value} tables of allowlisted query-time [retrieval]/[budget]
    # knobs (retrieval/profiles.py). "default" is always present and empty.
    retrieval_profiles: Dict[str, Dict[str, Any]] = field(
        default_factory=lambda: {"default": {"description": "shipped defaults (no override)"}}
    )


def _warn_unknown(section: str, raw_section: Dict[str, Any], dataclass_type: type) -> None:
    """Log a warning when a TOML section contains keys not in the dataclass.

    Lightweight — does not fail, just surfaces typos / stale config early.
    """
    try:
        known = {f.name for f in fields(dataclass_type)}
        extras = set(raw_section.keys()) - known
        if extras:
            log.warning("Unknown keys in [%s]: %s", section, sorted(extras))
    except Exception:
        # Defensive: never let config validation break startup.
        log.warning("Unknown-key check failed for [%s]", section, exc_info=True)


# ── ROSETTA Tier 2: canonical software-term aliases for legacy TOML ──
# section/key names (docs/ROSETTA.md). Additive only: every legacy name
# keeps working unaliased; the new alias section/key auto-maps onto the
# legacy name the rest of this module already parses, so no dispatch
# branch below needs to change. Collision rule: the LEGACY name wins and
# a WARNING names both, so no default or shipped behavior changes.
_SECTION_ALIASES = {"compressor": "ribosome", "knowledge_store": "genome"}
_KEY_ALIASES = {"budget": {"retrieval_tokens": "expression_tokens",
                           "max_docs_per_turn": "max_genes_per_turn"}}

# Top-level TOML sections this loader understands — the literals every
# ``if "<section>" in raw:`` / ``raw.get("<section>", ...)`` branch below
# dispatches on, plus sections that are documented and shipped in
# cymatix.toml but deliberately NOT dispatched here because a standalone
# script owns them, plus the two Tier 2 section aliases. Cross-checked
# against scripts/gen_config_reference.py's SECTION_TO_CLASS table, the
# other place this repo enumerates "every known cymatix.toml section" —
# keep the two in sync if either changes.
#
# The aliases must be included here because ``_apply_lexicon_aliases``
# leaves an alias key un-consumed in ``raw`` on a collision (legacy
# wins), and that must never be flagged as an unknown section.
# Top-level keys that are TOML arrays of tables (``[[lanes]]``) — known, but
# lists rather than tables, so the must-be-a-table check skips them.
_ARRAY_SECTIONS = {"lanes"}

_KNOWN_TOP_LEVEL_SECTIONS = {
    "ribosome", "budget", "genome", "server", "encoder_daemon", "telemetry",
    "ingestion", "context", "cymatics", "retrieval", "abstain", "session",
    "plr", "headroom", "classifier", "know", "hardware", "vault", "synonyms",
    "system_one",
    # mem_sync is a real, documented, shipped [mem_sync] section (CLAUDE.md
    # [mem_sync]: watch_dirs, sync_interval_s) — but scripts/run_mem_sync.py
    # parses cymatix.toml itself and reads it directly; load_config() never
    # dispatches on it, so it has no dataclass slot on CymatixConfig. It
    # must still count as "known" or the shipped cymatix.toml trips a
    # spurious unknown-section warning on every load.
    "mem_sync",
    "sync",
    "plugins",
    "trace",
    "retrieval_profiles",
    *_ARRAY_SECTIONS,
    *_SECTION_ALIASES.keys(),
}


def _apply_lexicon_aliases(raw: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize Tier 2 canonical-name aliases onto their legacy TOML keys.

    Mutates *raw* (and its nested section dicts) in place and also returns
    it. Runs once, on the raw parsed dict, before section dispatch. On
    collision (both alias and legacy present) the legacy name wins and a
    WARNING names both — mirrors ``_warn_unknown``'s soft-fail style.

    Two invariants callers rely on:
    - An alias key is ALWAYS removed once handled here — including on a
      collision — so it can never reach ``_warn_unknown`` as a stray
      "unknown key" (that would be a spurious duplicate of the collision
      warning this function already emits).
    - A malformed alias value (e.g. a top-level ``compressor = "x"``
      scalar instead of a ``[compressor]`` table) warns and is left alone
      rather than raising — same soft-fail style as everything else in
      this module. It stays in ``raw`` afterwards, but harmlessly: no
      section-dispatch branch below reads the alias name directly, and
      ``_KNOWN_TOP_LEVEL_SECTIONS`` keeps ``_warn_unknown_sections`` from
      flagging it either.
    """
    for new, old in _SECTION_ALIASES.items():
        if new not in raw:
            continue
        if not isinstance(raw[new], dict):
            log.warning(
                "[%s] is not a table; ignoring (expected a table aliasing "
                "legacy [%s])", new, old,
            )
            continue
        if old in raw:
            log.warning(
                "[%s] ignored: legacy [%s] also present and wins", new, old,
            )
        else:
            raw[old] = raw.pop(new)
    for section, keys in _KEY_ALIASES.items():
        body = raw.get(section)
        if isinstance(body, dict):
            for new, old in keys.items():
                if new in body:
                    # Always pop the alias key — collision or not — so it
                    # never survives to look like an unrecognized key.
                    value = body.pop(new)
                    if old in body:
                        log.warning(
                            "[%s] %s ignored: legacy %s also present and wins",
                            section, new, old,
                        )
                    else:
                        body[old] = value
    return raw


def _warn_unknown_sections(raw: Dict[str, Any]) -> None:
    """Log a warning for any top-level cymatix.toml section this loader
    doesn't recognize.

    Lightweight typo guard, mirrors ``_warn_unknown`` but at the section
    level. Never raises — a bad section name must not break startup.
    """
    try:
        for section in sorted(set(raw.keys()) - _KNOWN_TOP_LEVEL_SECTIONS):
            log.warning("Unknown top-level section [%s] in cymatix.toml", section)
    except Exception:
        # Defensive: never let this check break startup.
        log.warning("Unknown-section check failed", exc_info=True)


def _positive_float(
    section: str, key: str, raw_section: Dict[str, Any], default: float
) -> float:
    """Read a float knob that must be strictly positive; warn + fall back.

    Issue #207 item 4: the tier/abstain ratio-and-fraction knobs would
    silently break tiering at 0 or below (every query TIGHT, or the whole
    candidate set floor-gated), so a bad value falls back to the shipped
    default instead of propagating — mirroring the ``[abstain].mode``
    warn-and-fallback style.
    """
    if key not in raw_section:
        return default
    value = raw_section[key]
    try:
        v = float(value)
    except (TypeError, ValueError):
        log.warning(
            "[%s].%s=%r is not a number; using default %s",
            section, key, value, default,
        )
        return default
    if v <= 0:
        log.warning(
            "[%s].%s=%s must be > 0; using default %s", section, key, v, default,
        )
        return default
    return v


def _parse_lanes(entries: List[Any]) -> List[LaneConfig]:
    """Parse ``[[lanes]]`` entries; skip (with a warning) any entry that is
    not a table or lacks a required key. Cross-lane rules (unique ports,
    reserved names) are enforced by ``lanes.validate_lanes`` at launch."""
    lanes: List[LaneConfig] = []
    for i, entry in enumerate(entries):
        if not isinstance(entry, dict):
            log.warning("[[lanes]] entry %d is not a table; ignoring", i)
            continue
        _warn_unknown("lanes", entry, LaneConfig)
        missing = [k for k in ("name", "port", "genome_path") if k not in entry]
        if missing:
            log.warning(
                "[[lanes]] entry %d (%r) is missing %s; ignoring",
                i, entry.get("name", "?"), ", ".join(missing),
            )
            continue
        try:
            lanes.append(LaneConfig(
                name=str(entry["name"]),
                port=int(entry["port"]),
                genome_path=str(entry["genome_path"]),
                role=str(entry.get("role", "custom")),
                python_executable=str(entry.get("python_executable", "")),
                engine_path=str(entry.get("engine_path", "")),
                program=str(entry.get("program", "")),
                config_path=str(entry.get("config_path", "")),
                autostart=bool(entry.get("autostart", True)),
                genome_source=str(entry.get("genome_source", "")),
            ))
        except (TypeError, ValueError) as exc:
            log.warning("[[lanes]] entry %d (%r) is invalid (%s); ignoring",
                        i, entry.get("name", "?"), exc)
    return lanes


# ── Retired knobs (issue #593) ──
# Each knob turns on a path that is off by default, was switched off by a
# receipt, and is scheduled for removal. The last tree that still has them is
# the tombstone tag. Setting one still works in this release; it warns once per
# key per process and is listed by /admin/config-dump.
RETIRED_KNOBS_TAG = "tombstone/encoders-v0.13.1"
RETIRED_KNOBS_ISSUE = "#593"

# (dotted key, predicate on the loaded config that says "this knob is in use")
_RETIRED_KNOBS = (
    ("retrieval.dense_embedding_enabled", lambda c: bool(c.retrieval.dense_embedding_enabled)),
    ("ingestion.dense_embed_on_ingest", lambda c: bool(c.ingestion.dense_embed_on_ingest)),
    ("ingestion.splade_enabled", lambda c: bool(c.ingestion.splade_enabled)),
    ("ingestion.sema_embed_on_ingest", lambda c: bool(c.ingestion.sema_embed_on_ingest)),
    ("context.cold_tier_enabled", lambda c: bool(c.context.cold_tier_enabled)),
    # [encoder_daemon] url is NOT retired: it also points the cross-encoder
    # rerank seam at native/rerank-daemon (#602). Its dense/SPLADE/SEMA
    # routing goes away with those encoders, which are retired above.
    ("retrieval.cover_walk_enabled", lambda c: bool(c.retrieval.cover_walk_enabled)),
    ("retrieval.pki_enabled", lambda c: bool(c.retrieval.pki_enabled)),
    ("retrieval.fusion_mode", lambda c: c.retrieval.fusion_mode == "additive"),
    ("retrieval.blend_mode", lambda c: c.retrieval.blend_mode == "legacy"),
)

# Retired knobs whose code path is already gone: the key still parses (so old
# configs load) but nothing reads it, and the warning says so.
_REMOVED_KNOBS = frozenset({
    "retrieval.dense_embedding_enabled",    # PR B
    "ingestion.dense_embed_on_ingest",      # PR B
    "ingestion.splade_enabled",             # PR C
    "ingestion.sema_embed_on_ingest",       # PR D
    "context.cold_tier_enabled",            # PR D (searched by SEMA vector)
    "retrieval.cover_walk_enabled",         # PR E
    "retrieval.pki_enabled",                # PR E
    "retrieval.fusion_mode",                # PR F ("additive")
    "retrieval.blend_mode",                 # PR F ("legacy")
})

_RETIRED_WARNED: set = set()


def deprecated_knobs_set(cfg: CymatixConfig) -> List[str]:
    """Dotted names of retired knobs (issue #593) that *cfg* turns on.

    Empty at defaults. Never raises: a config shape this cannot read is
    reported as nothing set rather than breaking startup or config-dump.
    """
    out: List[str] = []
    for key, in_use in _RETIRED_KNOBS:
        try:
            if in_use(cfg):
                out.append(key)
        except AttributeError:
            log.debug("retired-knob check skipped for %s", key, exc_info=True)
    return out


def _warn_retired_knobs(cfg: CymatixConfig) -> CymatixConfig:
    """Warn once per process for each retired knob *cfg* turns on; return *cfg*."""
    for key in deprecated_knobs_set(cfg):
        if key in _RETIRED_WARNED:
            continue
        _RETIRED_WARNED.add(key)
        if key in _REMOVED_KNOBS:
            msg = (
                f"{key} has been removed (issue {RETIRED_KNOBS_ISSUE}) and is "
                f"ignored. The last tree that has this path is tag {RETIRED_KNOBS_TAG}."
            )
        else:
            msg = (
                f"{key} is deprecated and will be removed in the next release "
                f"(issue {RETIRED_KNOBS_ISSUE}). It still takes effect in this "
                f"release. The last tree that has this path is tag {RETIRED_KNOBS_TAG}."
            )
        log.warning(msg)
        warnings.warn(msg, DeprecationWarning, stacklevel=3)
    return cfg


def _reset_retired_warnings() -> None:
    """Test hook: forget which retired knobs already warned in this process."""
    _RETIRED_WARNED.clear()


def _apply_ingestion_env_overrides(ing: IngestionConfig) -> None:
    """Apply CYMATIX_* fast-path ingestion env overrides (env > toml > default)."""
    if os.environ.get("CYMATIX_TAGGER_IMPL"):
        _env_impl = os.environ["CYMATIX_TAGGER_IMPL"].strip().lower()
        if _env_impl in ("rules", "spacy"):
            ing.tagger_impl = _env_impl
        else:
            log.warning(
                "CYMATIX_TAGGER_IMPL=%r must be 'rules' or 'spacy' — ignoring override",
                os.environ["CYMATIX_TAGGER_IMPL"],
            )
    if os.environ.get("CYMATIX_DEFER_INDEXES"):
        ing.defer_indexes = (
            os.environ["CYMATIX_DEFER_INDEXES"].strip().lower()
            not in ("0", "false", "off", "no")
        )
    if os.environ.get("CYMATIX_BUILD_SIDECARS"):
        ing.build_sidecars_on_ingest = (
            os.environ["CYMATIX_BUILD_SIDECARS"].strip().lower()
            not in ("0", "false", "off", "no")
        )


def _apply_party_env(cfg: CymatixConfig) -> None:
    """``CYMATIX_PARTY_ID`` sets ``[session] default_party_id`` (env > toml).

    Documented as the preferred way to set it; read here since 2026-12-21
    (#646). Called from ``_apply_env_overrides`` and again after the
    ``[session]`` table is parsed, which happens later in ``load_config``.
    """
    party_id_env = (os.environ.get("CYMATIX_PARTY_ID") or "").strip()
    if party_id_env:
        cfg.session.default_party_id = party_id_env


def _apply_env_overrides(cfg: CymatixConfig) -> CymatixConfig:
    """Apply CYMATIX_* env overrides to *cfg* in place and return it.

    Documented precedence is env > toml > default, so this must run on
    EVERY load path — success, missing file, and malformed TOML alike
    (the fallback paths used to return bare defaults, silently dropping
    CYMATIX_GENOME_PATH / CYMATIX_SERVER_UPSTREAM).
    """
    # KnowledgeStore path override — lets sharded vs monolithic servers coexist
    # on different ports without duplicating cymatix.toml. Typical use:
    # ``CYMATIX_GENOME_PATH=genomes/main.genome.db CYMATIX_USE_SHARDS=1`` for a
    # sharded bench server on a side port; defaults still serve monolithic.
    # ROSETTA Tier 2: CYMATIX_STORE_PATH is the canonical-name alias for the
    # legacy CYMATIX_GENOME_PATH. Same collision rule as the TOML aliases —
    # legacy wins, warn naming both.
    genome_path_legacy = os.environ.get("CYMATIX_GENOME_PATH")
    genome_path_alias = os.environ.get("CYMATIX_STORE_PATH")
    if genome_path_legacy:
        cfg.genome.path = genome_path_legacy
        if genome_path_alias and genome_path_alias != genome_path_legacy:
            log.warning(
                "CYMATIX_STORE_PATH=%r ignored: legacy CYMATIX_GENOME_PATH=%r "
                "also set and wins", genome_path_alias, genome_path_legacy,
            )
    elif genome_path_alias:
        cfg.genome.path = genome_path_alias

    _apply_party_env(cfg)

    # Server env overrides — lets launchers/profiles redirect Cymatix to a
    # different chat upstream without rewriting cymatix.toml on disk.
    if os.environ.get("CYMATIX_BENCH_ENABLED"):
        cfg.server.bench_enabled = os.environ["CYMATIX_BENCH_ENABLED"].strip().lower() in (
            "1", "true", "yes", "on",
        )
    # The launcher exports CYMATIX_SERVER_PORT to each lane child so the
    # child's own config reports the port it is actually bound to.
    if os.environ.get("CYMATIX_SERVER_PORT"):
        try:
            cfg.server.port = int(os.environ["CYMATIX_SERVER_PORT"])
        except ValueError:
            log.warning(
                "CYMATIX_SERVER_PORT=%r is not an integer — ignoring override",
                os.environ["CYMATIX_SERVER_PORT"],
            )
    if os.environ.get("CYMATIX_SERVER_UPSTREAM"):
        cfg.server.upstream = os.environ["CYMATIX_SERVER_UPSTREAM"]
    if os.environ.get("CYMATIX_SERVER_UPSTREAM_TIMEOUT"):
        try:
            cfg.server.upstream_timeout = float(os.environ["CYMATIX_SERVER_UPSTREAM_TIMEOUT"])
        except ValueError:
            log.warning(
                "CYMATIX_SERVER_UPSTREAM_TIMEOUT=%r is not a float — ignoring override",
                os.environ["CYMATIX_SERVER_UPSTREAM_TIMEOUT"],
            )
    if os.environ.get("CYMATIX_ADMIN_TOKEN"):
        cfg.server.admin_token = os.environ["CYMATIX_ADMIN_TOKEN"]
    if os.environ.get("CYMATIX_SERVER_REQUIRE_AUTH"):
        cfg.server.require_auth = os.environ["CYMATIX_SERVER_REQUIRE_AUTH"].strip().lower() in (
            "1", "true", "yes", "on",
        )
    if os.environ.get("CYMATIX_SERVER_MAX_REQUEST_BYTES"):
        try:
            cfg.server.max_request_bytes = int(os.environ["CYMATIX_SERVER_MAX_REQUEST_BYTES"])
        except ValueError:
            log.warning(
                "CYMATIX_SERVER_MAX_REQUEST_BYTES=%r is not an integer — ignoring override",
                os.environ["CYMATIX_SERVER_MAX_REQUEST_BYTES"],
            )
    if os.environ.get("CYMATIX_SERVER_RATE_LIMIT_RPM"):
        try:
            cfg.server.rate_limit_rpm = int(os.environ["CYMATIX_SERVER_RATE_LIMIT_RPM"])
        except ValueError:
            log.warning(
                "CYMATIX_SERVER_RATE_LIMIT_RPM=%r is not an integer — ignoring override",
                os.environ["CYMATIX_SERVER_RATE_LIMIT_RPM"],
            )

    # Rerank daemon URL — same truthiness style as CYMATIX_SERVER_UPSTREAM:
    # an empty/unset env var never disables a toml-configured url; only a
    # non-empty value overrides.
    if os.environ.get("CYMATIX_ENCODER_URL"):
        cfg.encoder_daemon.url = os.environ["CYMATIX_ENCODER_URL"]
    _apply_ingestion_env_overrides(cfg.ingestion)
    return cfg


# Where the most recent load_config() call read its settings from. Read with
# config_source(); /admin/config-dump reports it so a receipt shows whether a
# run used a cymatix.toml or the built-in defaults.
_LAST_CONFIG_SOURCE: dict = {}
# Resolved paths already warned about, so a missing file warns once per path
# even though some callers (the know gate) call load_config() per request.
_WARNED_CONFIG_FALLBACK: set = set()
_config_source_lock = threading.Lock()


def _record_config_source(requested: str, via: str, status: str, error: Optional[str] = None) -> None:
    try:
        resolved = str(Path(requested).resolve())
    except (OSError, RuntimeError):
        resolved = requested
    info = {"path": resolved, "requested": requested, "via": via, "status": status}
    if error:
        info["error"] = error
    with _config_source_lock:
        _LAST_CONFIG_SOURCE.clear()
        _LAST_CONFIG_SOURCE.update(info)
        first = status != "file" and resolved not in _WARNED_CONFIG_FALLBACK
        if first:
            _WARNED_CONFIG_FALLBACK.add(resolved)
    if status == "missing" and first:
        log.warning(
            "No cymatix.toml at %s (from %s); using the built-in defaults, which differ "
            "from the shipped cymatix.toml (for example the [know] calibration). Set "
            "CYMATIX_CONFIG or start in the folder that holds cymatix.toml.",
            resolved, via,
        )


def config_source() -> dict:
    """Where the most recent :func:`load_config` read its settings from.

    Keys: ``path`` (resolved), ``requested`` (as given), ``via`` (``"argument"``,
    ``"CYMATIX_CONFIG"`` or ``"cwd"``) and ``status``: ``"file"`` (loaded),
    ``"missing"`` (no file, built-in defaults) or ``"malformed"`` (unreadable,
    built-in defaults, with ``error``). Empty before the first load.
    """
    with _config_source_lock:
        return dict(_LAST_CONFIG_SOURCE)


def shown_config(cfg: CymatixConfig) -> Dict[str, Any]:
    """The settings as a dict that may be shown: without the admin token and
    what else gives access, which is what an address holds before ``@`` and
    after ``?``."""
    def shown(value: Any) -> Any:
        if isinstance(value, dict):
            return {k: shown(v) for k, v in value.items()}
        if isinstance(value, list):
            return [shown(v) for v in value]
        if isinstance(value, str) and "://" in value:
            value = re.sub(r"://[^/?#]*@", "://<redacted>@", value)
            return re.sub(r"\?.*", "?<redacted>", value, flags=re.DOTALL)
        return value

    out = shown(asdict(cfg))
    if out["server"]["admin_token"]:
        out["server"]["admin_token"] = "<redacted>"
    return out


def load_config(path: Optional[str] = None) -> CymatixConfig:
    """
    Load cymatix.toml from the given path, or auto-discover from cwd / env.
    Returns defaults if no config file is found; config_source() says which.
    """
    via = "argument"
    if path is None:
        path = os.environ.get("CYMATIX_CONFIG")
        via = "CYMATIX_CONFIG"
        if path is None:
            path = "cymatix.toml"
            via = "cwd"

    config_path = Path(path)
    if not config_path.exists():
        _record_config_source(str(path), via, "missing")
        return _warn_retired_knobs(_apply_env_overrides(CymatixConfig()))

    with open(config_path, "rb") as f:
        try:
            raw = tomllib.load(f)
        except tomllib.TOMLDecodeError as exc:
            log.error("cymatix.toml is malformed (%s) — using defaults", exc)
            _record_config_source(str(path), via, "malformed", error=str(exc))
            return _warn_retired_knobs(_apply_env_overrides(CymatixConfig()))

    # Known sections must be tables (#418). Discard malformed shapes before
    # alias resolution so a scalar legacy section cannot hide a valid alias.
    # Field validation still runs normally for every table that survives.
    for section, value in list(raw.items()):
        if section in _ARRAY_SECTIONS:
            if not isinstance(value, list):
                log.warning("[[%s]] is not an array of tables; ignoring", section)
                del raw[section]
            continue
        if section in _KNOWN_TOP_LEVEL_SECTIONS and not isinstance(value, dict):
            log.warning("[%s] is not a table; ignoring", section)
            del raw[section]

    # ROSETTA Tier 2: fold canonical-name aliases onto their legacy TOML
    # keys before any section dispatch below sees ``raw``, then flag any
    # top-level section neither dispatch nor the alias table recognizes.
    raw = _apply_lexicon_aliases(raw)
    _warn_unknown_sections(raw)

    cfg = CymatixConfig()

    # Compressor
    if "ribosome" in raw:
        r = raw["ribosome"]
        _warn_unknown("ribosome", r, RibosomeConfig)
        cfg.ribosome = RibosomeConfig(
            enabled=bool(r.get("enabled", cfg.ribosome.enabled)),
            model=r.get("model", cfg.ribosome.model),
            base_url=r.get("base_url", cfg.ribosome.base_url),
            timeout=float(r.get("timeout", cfg.ribosome.timeout)),
            keep_alive=r.get("keep_alive", cfg.ribosome.keep_alive),
            warmup=r.get("warmup", cfg.ribosome.warmup),
            backend=r.get("backend", cfg.ribosome.backend),
            claude_model=r.get("claude_model", cfg.ribosome.claude_model),
            claude_base_url=r.get("claude_base_url", cfg.ribosome.claude_base_url),
            litellm_model=r.get("litellm_model", cfg.ribosome.litellm_model),
            rerank_model_path=r.get("rerank_model_path", cfg.ribosome.rerank_model_path),
            splice_model_path=r.get("splice_model_path", cfg.ribosome.splice_model_path),
            splice_threshold=float(r.get("splice_threshold", cfg.ribosome.splice_threshold)),
            nli_model_path=r.get("nli_model_path", cfg.ribosome.nli_model_path),
            nli_splice_bonus=float(r.get("nli_splice_bonus", cfg.ribosome.nli_splice_bonus)),
            nli_splice_penalty=float(r.get("nli_splice_penalty", cfg.ribosome.nli_splice_penalty)),
            device=r.get("device", cfg.ribosome.device),
            query_expansion_enabled=bool(r.get("query_expansion_enabled", cfg.ribosome.query_expansion_enabled)),
            query_decomposition_enabled=bool(r.get("query_decomposition_enabled", cfg.ribosome.query_decomposition_enabled)),
        )

    # Budget
    if "budget" in raw:
        b = raw["budget"]
        _warn_unknown("budget", b, BudgetConfig)
        cfg.budget = BudgetConfig(
            ribosome_tokens=b.get("ribosome_tokens", cfg.budget.ribosome_tokens),
            expression_tokens=b.get("expression_tokens", cfg.budget.expression_tokens),
            full_text_delivery=bool(b.get("full_text_delivery", cfg.budget.full_text_delivery)),
            companion_chunks=int(b.get("companion_chunks", cfg.budget.companion_chunks)),
            context_max_chars=int(b.get("context_max_chars", cfg.budget.context_max_chars)),
            max_genes_per_turn=b.get("max_genes_per_turn", cfg.budget.max_genes_per_turn),
            max_fingerprints_per_turn=b.get("max_fingerprints_per_turn", cfg.budget.max_fingerprints_per_turn),
            splice_aggressiveness=float(b.get("splice_aggressiveness", cfg.budget.splice_aggressiveness)),
            decoder_mode=b.get("decoder_mode", cfg.budget.decoder_mode),
            wire_format=b.get("wire_format", cfg.budget.wire_format),
            decoder_mode_overrides=dict(b.get(
                "decoder_mode_overrides", cfg.budget.decoder_mode_overrides)),
            legibility_enabled=bool(b.get("legibility_enabled", cfg.budget.legibility_enabled)),
            session_delivery_enabled=bool(b.get("session_delivery_enabled", cfg.budget.session_delivery_enabled)),
            neutralize_control_tags=bool(b.get("neutralize_control_tags", cfg.budget.neutralize_control_tags)),
            # W2.4: delivered-seat floor. Default-inert (0).
            min_delivered_docs=int(b.get("min_delivered_docs", cfg.budget.min_delivered_docs)),
            tier_seat_floor_enabled=bool(b.get("tier_seat_floor_enabled", cfg.budget.tier_seat_floor_enabled)),
            tight_packet_enabled=bool(b.get("tight_packet_enabled", cfg.budget.tight_packet_enabled)),
            tier_tight_chars=int(b.get("tier_tight_chars", cfg.budget.tier_tight_chars)),
            tier_focused_chars=int(b.get("tier_focused_chars", cfg.budget.tier_focused_chars)),
            classifier_cap_ref_chars=int(b.get("classifier_cap_ref_chars", cfg.budget.classifier_cap_ref_chars)),
            abstain_enabled=bool(b.get("abstain_enabled", cfg.budget.abstain_enabled)),
            foveated_enabled=bool(b.get("foveated_enabled", cfg.budget.foveated_enabled)),
            foveated_alpha=float(b.get("foveated_alpha", cfg.budget.foveated_alpha)),
            foveated_c_min=float(b.get("foveated_c_min", cfg.budget.foveated_c_min)),
            foveated_base_chars=int(b.get("foveated_base_chars", cfg.budget.foveated_base_chars)),
            slate_char_budget=int(b.get("slate_char_budget", cfg.budget.slate_char_budget)),
            splice_target_chars=int(b.get("splice_target_chars", cfg.budget.splice_target_chars)),
            # Issue #207 item 4: tier knobs (default-inert; must be > 0).
            tier_tight_ratio=_positive_float(
                "budget", "tier_tight_ratio", b, cfg.budget.tier_tight_ratio),
            tier_focused_ratio=_positive_float(
                "budget", "tier_focused_ratio", b, cfg.budget.tier_focused_ratio),
            tier_hard_floor_frac=_positive_float(
                "budget", "tier_hard_floor_frac", b, cfg.budget.tier_hard_floor_frac),
            tier_lagrange_frac=_positive_float(
                "budget", "tier_lagrange_frac", b, cfg.budget.tier_lagrange_frac),
        )

    # KnowledgeStore
    if "genome" in raw:
        g = raw["genome"]
        _warn_unknown("genome", g, GenomeConfig)
        cfg.genome = GenomeConfig(
            path=g.get("path", cfg.genome.path),
            compact_interval=float(g.get("compact_interval", cfg.genome.compact_interval)),
            cold_start_threshold=int(g.get("cold_start_threshold", cfg.genome.cold_start_threshold)),
            replicas=g.get("replicas", cfg.genome.replicas),
            replica_sync_interval=int(g.get("replica_sync_interval", cfg.genome.replica_sync_interval)),
            synchronous=str(g.get("synchronous", cfg.genome.synchronous)),
            cover_index_autobuild=bool(
                g.get("cover_index_autobuild", cfg.genome.cover_index_autobuild)),
        )

    # Server
    if "server" in raw:
        s = raw["server"]
        _warn_unknown("server", s, ServerConfig)
        cfg.server = ServerConfig(
            host=s.get("host", cfg.server.host),
            port=int(s.get("port", cfg.server.port)),
            upstream=s.get("upstream", cfg.server.upstream),
            upstream_timeout=float(s.get("upstream_timeout", cfg.server.upstream_timeout)),
            bench_enabled=bool(s.get("bench_enabled", cfg.server.bench_enabled)),
            bench_port=int(s.get("bench_port", cfg.server.bench_port)),
            bench_genome_path=s.get(
                "bench_genome_path", cfg.server.bench_genome_path,
            ),
            admin_token=str(s.get("admin_token", cfg.server.admin_token)),
            swap_db_roots=list(s.get("swap_db_roots", cfg.server.swap_db_roots)),
            require_auth=bool(s.get("require_auth", cfg.server.require_auth)),
            max_request_bytes=int(s.get("max_request_bytes", cfg.server.max_request_bytes)),
            rate_limit_rpm=int(s.get("rate_limit_rpm", cfg.server.rate_limit_rpm)),
            cors_allowed_origins=list(s.get("cors_allowed_origins", cfg.server.cors_allowed_origins)),
            trusted_hosts=list(s.get("trusted_hosts", cfg.server.trusted_hosts)),
            trust_proxy_headers=bool(s.get("trust_proxy_headers", cfg.server.trust_proxy_headers)),
        )

    # [encoder_daemon] (rerank-only since #593) — parsed BEFORE
    # _apply_env_overrides so CYMATIX_ENCODER_URL can win over a toml value.
    if "encoder_daemon" in raw:
        e = raw["encoder_daemon"]
        _warn_unknown("encoder_daemon", e, EncoderDaemonConfig)
        cfg.encoder_daemon = EncoderDaemonConfig(
            url=str(e.get("url", cfg.encoder_daemon.url)),
        )

    if "sync" in raw:
        sy = raw["sync"]
        _warn_unknown("sync", sy, SyncConfig)
        d = SyncConfig()
        cfg.sync = SyncConfig(
            enabled=bool(sy.get("enabled", d.enabled)),
            roots=[str(r) for r in sy.get("roots", d.roots)],
            include=[str(e) for e in sy.get("include", d.include)],
            exclude=[str(e) for e in sy.get("exclude", d.exclude)],
            interval_s=float(sy.get("interval_s", d.interval_s)),
            max_delete_fraction=float(sy.get("max_delete_fraction", d.max_delete_fraction)),
            max_files_per_pass=int(sy.get("max_files_per_pass", d.max_files_per_pass)),
            max_file_bytes=int(sy.get("max_file_bytes", d.max_file_bytes)),
        )

    if "plugins" in raw:
        pl = raw["plugins"]
        _warn_unknown("plugins", pl, PluginsConfig)
        d = PluginsConfig()
        required = pl.get("required", d.required)
        if not isinstance(required, list) or not all(isinstance(n, str) for n in required):
            raise ValueError("[plugins] required must be a list of plugin names")
        cfg.plugins = PluginsConfig(
            required=list(required),
            enabled=bool(pl.get("enabled", d.enabled)),
            disabled=[str(n) for n in pl.get("disabled", d.disabled)],
            dir=str(pl.get("dir", d.dir)),
            account_base=str(pl.get("account_base", d.account_base)),
        )

    if "lanes" in raw:
        cfg.lanes = _parse_lanes(raw["lanes"])

    # CYMATIX_GENOME_PATH / CYMATIX_SERVER_* overrides (env > toml > default).
    _apply_env_overrides(cfg)

    # Telemetry — toml defaults for the CYMATIX_OTEL_* knobs. Deliberately NO
    # env handling here (see TelemetryConfig docstring): otel.py resolves
    # env > toml > default at setup_telemetry time.
    if "telemetry" in raw:
        t = raw["telemetry"]
        _warn_unknown("telemetry", t, TelemetryConfig)
        cfg.telemetry = TelemetryConfig(
            enabled=bool(t.get("enabled", cfg.telemetry.enabled)),
            endpoint=str(t.get("endpoint", cfg.telemetry.endpoint)),
            insecure=bool(t.get("insecure", cfg.telemetry.insecure)),
            sampler_ratio=float(t.get("sampler_ratio", cfg.telemetry.sampler_ratio)),
            redact_query=bool(t.get("redact_query", cfg.telemetry.redact_query)),
            logs_enabled=bool(t.get("logs_enabled", cfg.telemetry.logs_enabled)),
            logs_level=str(t.get("logs_level", cfg.telemetry.logs_level)),
        )

    # Packet trace — toml layer only; env (CYMATIX_TRACE_*) is resolved by
    # telemetry/trace.py at use time, same split as [telemetry].
    if "trace" in raw:
        tc = raw["trace"]
        _warn_unknown("trace", tc, TraceConfig)
        cfg.trace = TraceConfig(
            enabled=bool(tc.get("enabled", cfg.trace.enabled)),
            level=str(tc.get("level", cfg.trace.level)),
            path=str(tc.get("path", cfg.trace.path)),
            hash_chain=bool(tc.get("hash_chain", cfg.trace.hash_chain)),
            sampler_ratio=float(tc.get("sampler_ratio", cfg.trace.sampler_ratio)),
            rotate_bytes=int(tc.get("rotate_bytes", cfg.trace.rotate_bytes)),
        )

    # Ingestion
    if "ingestion" in raw:
        i = raw["ingestion"]
        _warn_unknown("ingestion", i, IngestionConfig)
        _tagger_impl = str(i.get("tagger_impl", cfg.ingestion.tagger_impl)).strip().lower() or "rules"
        if _tagger_impl not in ("rules", "spacy"):
            raise ValueError(
                f"[ingestion] tagger_impl must be 'rules' or 'spacy', got {i.get('tagger_impl')!r}"
            )
        cfg.ingestion = IngestionConfig(
            backend=i.get("backend", cfg.ingestion.backend),
            tagger_impl=_tagger_impl,
            defer_indexes=bool(i.get("defer_indexes", cfg.ingestion.defer_indexes)),
            build_sidecars_on_ingest=bool(
                i.get("build_sidecars_on_ingest", cfg.ingestion.build_sidecars_on_ingest)
            ),
            sidecar_refresh_quiet_s=float(
                i.get("sidecar_refresh_quiet_s", cfg.ingestion.sidecar_refresh_quiet_s)
            ),
            ingest_workers=int(i.get("ingest_workers", cfg.ingestion.ingest_workers)),
            # Removed knob (#593): parsed so old configs load; warns, ignored.
            splade_enabled=i.get("splade_enabled", cfg.ingestion.splade_enabled),
            rerank_model=i.get("rerank_model", cfg.ingestion.rerank_model),
            entity_graph=i.get("entity_graph", cfg.ingestion.entity_graph),
            entity_autolink_hub_cutoff=int(
                i.get(
                    "entity_autolink_hub_cutoff",
                    cfg.ingestion.entity_autolink_hub_cutoff,
                )
            ),
            dense_embed_on_ingest=i.get(
                "dense_embed_on_ingest", cfg.ingestion.dense_embed_on_ingest
            ),
            sema_embed_on_ingest=i.get(
                "sema_embed_on_ingest", cfg.ingestion.sema_embed_on_ingest
            ),
            symbol_graph=i.get("symbol_graph", cfg.ingestion.symbol_graph),
            # Issue #207: de-hardcoded citation anchors.
            citation_path_anchors=list(i.get(
                "citation_path_anchors", cfg.ingestion.citation_path_anchors)),
            # Issue #207 item 5: deny-list extensibility.
            deny_list_extra=list(i.get(
                "deny_list_extra", cfg.ingestion.deny_list_extra)),
            locale_demotion_enabled=bool(i.get(
                "locale_demotion_enabled", cfg.ingestion.locale_demotion_enabled)),
        )
        _apply_ingestion_env_overrides(cfg.ingestion)

    # Context (cold-tier retrieval knobs — C.2 of B->C, 2026-04-10)
    if "context" in raw:
        c = raw["context"]
        _warn_unknown("context", c, ContextConfig)
        basis = str(c.get("freshness_basis", cfg.context.freshness_basis)).strip().lower()
        if basis not in ("clock", "source"):
            log.warning("[context] freshness_basis must be 'clock' or 'source', got %r; using 'clock'",
                        c.get("freshness_basis"))
            basis = "clock"
        cfg.context = ContextConfig(
            freshness_basis=basis,
            cold_tier_enabled=bool(c.get("cold_tier_enabled", cfg.context.cold_tier_enabled)),
            fingerprint_mode_profile=str(c.get("fingerprint_mode_profile", cfg.context.fingerprint_mode_profile)).lower(),
        )

    # Cymatics
    if "cymatics" in raw:
        cy = raw["cymatics"]
        _warn_unknown("cymatics", cy, CymaticsConfig)
        cfg.cymatics = CymaticsConfig(
            enabled=cy.get("enabled", cfg.cymatics.enabled),
            # #357: honour an explicit override; absent key keeps the
            # derived-from-splice_aggressiveness behaviour (None).
            peak_width=(float(cy["peak_width"]) if cy.get("peak_width") is not None
                        else cfg.cymatics.peak_width),
            harmonic_links=cy.get("harmonic_links", cfg.cymatics.harmonic_links),
            distance_metric=str(cy.get("distance_metric", cfg.cymatics.distance_metric)).lower(),
        )

    # Retrieval (Sprint 2 — SR Tier 5.5 + theta alternation)
    if "retrieval" in raw:
        r = raw["retrieval"]
        _warn_unknown("retrieval", r, RetrievalConfig)
        cfg.retrieval = RetrievalConfig(
            sr_enabled=bool(r.get("sr_enabled", cfg.retrieval.sr_enabled)),
            sr_gamma=float(r.get("sr_gamma", cfg.retrieval.sr_gamma)),
            sr_k_steps=int(r.get("sr_k_steps", cfg.retrieval.sr_k_steps)),
            sr_weight=float(r.get("sr_weight", cfg.retrieval.sr_weight)),
            sr_cap=float(r.get("sr_cap", cfg.retrieval.sr_cap)),
            ray_trace_theta=bool(r.get("ray_trace_theta", cfg.retrieval.ray_trace_theta)),
            theta_weight=float(r.get("theta_weight", cfg.retrieval.theta_weight)),
            seeded_edges_enabled=bool(r.get("seeded_edges_enabled", cfg.retrieval.seeded_edges_enabled)),
            filename_anchor_enabled=bool(r.get("filename_anchor_enabled", cfg.retrieval.filename_anchor_enabled)),
            filename_anchor_weight=float(r.get("filename_anchor_weight", cfg.retrieval.filename_anchor_weight)),
            bm25_shortlist_enabled=bool(r.get("bm25_shortlist_enabled", cfg.retrieval.bm25_shortlist_enabled)),
            bm25_shortlist_size=int(r.get("bm25_shortlist_size", cfg.retrieval.bm25_shortlist_size)),
            bm25_prefilter_enabled=bool(r.get("bm25_prefilter_enabled", cfg.retrieval.bm25_prefilter_enabled)),
            bm25_prefilter_size=int(r.get("bm25_prefilter_size", cfg.retrieval.bm25_prefilter_size)),
            fts5_candidate_depth=int(r.get("fts5_candidate_depth", cfg.retrieval.fts5_candidate_depth)),
            entity_graph_retrieval_enabled=bool(r.get("entity_graph_retrieval_enabled", cfg.retrieval.entity_graph_retrieval_enabled)),
            symbol_expansion_cap=int(r.get("symbol_expansion_cap", cfg.retrieval.symbol_expansion_cap)),
            # Removed knob (#593): parsed so old configs load; warns, ignored.
            dense_embedding_enabled=bool(r.get("dense_embedding_enabled", cfg.retrieval.dense_embedding_enabled)),
            # Stage 3 (2026-05-08): RRF fusion. Default "additive" preserves
            # pre-Stage-3 behavior byte-for-byte. Flip to "rrf" for the new
            # rank-fusion path. Spec §7 deprecation timeline keeps both
            # implementations alive for one release.
            fusion_mode=str(r.get("fusion_mode", cfg.retrieval.fusion_mode)),
            rrf_k=int(r.get("rrf_k", cfg.retrieval.rrf_k)),
            # Issue #260: rank/confidence-gated RRF. Default-inert (enabled=False,
            # 0 / 0.0 sentinels) => byte-identical fused scores.
            rrf_gate_enabled=bool(r.get("rrf_gate_enabled", cfg.retrieval.rrf_gate_enabled)),
            rrf_gate_top_m=int(r.get("rrf_gate_top_m", cfg.retrieval.rrf_gate_top_m)),
            rrf_gate_min_score=float(r.get("rrf_gate_min_score", cfg.retrieval.rrf_gate_min_score)),
            # #593 PR E: retired switch, parsed so old configs load (ignored).
            cover_walk_enabled=bool(r.get("cover_walk_enabled", cfg.retrieval.cover_walk_enabled)),
            # Issue #255 (PR-2): post-fusion rerank combinator + its two
            # scale-free knobs. Default "additive" is byte-identical to the
            # shipped fused+rerank_additive finalization.
            rerank_combinator=str(r.get("rerank_combinator", cfg.retrieval.rerank_combinator)),
            rerank_band_delta=float(r.get("rerank_band_delta", cfg.retrieval.rerank_band_delta)),
            rerank_tier_weight=float(r.get("rerank_tier_weight", cfg.retrieval.rerank_tier_weight)),
            # Issue #255 (classifier-gated combinator): per-query-class combinator
            # override map. Default GRADUATED 2026-07-16 (PR #293 receipt) to
            # {multi_hop: eps_band, default: eps_band}; an explicit empty map
            # in TOML still falls back to the global combinator for every
            # class (byte-identical pre-graduation behavior). Validated in
            # RetrievalConfig.__post_init__.
            rerank_combinator_by_class=dict(
                r.get(
                    "rerank_combinator_by_class",
                    cfg.retrieval.rerank_combinator_by_class,
                )
                or {}
            ),
            # Issue #255 / audit §4 item 5: post-fusion blend layer mode.
            # Graduated 2026-07-13 to "scale_relative" (serving-profile
            # receipt); see the field docstring above for the full record.
            blend_mode=str(r.get("blend_mode", cfg.retrieval.blend_mode)),
            fts5_weight=float(r.get("fts5_weight", cfg.retrieval.fts5_weight)),
            tag_exact_weight=float(r.get("tag_exact_weight", cfg.retrieval.tag_exact_weight)),
            tag_prefix_weight=float(r.get("tag_prefix_weight", cfg.retrieval.tag_prefix_weight)),
            # Issue #327: tag-tier IDF discipline (see field docstring).
            tag_idf_enabled=bool(r.get("tag_idf_enabled", cfg.retrieval.tag_idf_enabled)),
            tag_df_cap=float(r.get("tag_df_cap", cfg.retrieval.tag_df_cap)),
            lex_anchor_weight=float(r.get("lex_anchor_weight", cfg.retrieval.lex_anchor_weight)),
            harmonic_weight=float(r.get("harmonic_weight", cfg.retrieval.harmonic_weight)),
            harmonic_batching_enabled=bool(r.get("harmonic_batching_enabled", cfg.retrieval.harmonic_batching_enabled)),
            entity_graph_weight=float(r.get("entity_graph_weight", cfg.retrieval.entity_graph_weight)),
            pki_enabled=bool(r.get("pki_enabled", cfg.retrieval.pki_enabled)),
            # Issues #222/#223: sharded per-shard fetch depth + co-activation
            # reserved budget. Router-only knobs (blob mode ignores them);
            # defaults reproduce the dark-shipped env-knob behaviour.
            shard_fetch_multiplier=float(r.get("shard_fetch_multiplier", cfg.retrieval.shard_fetch_multiplier)),
            shard_fetch_scale_with_shards=bool(r.get("shard_fetch_scale_with_shards", cfg.retrieval.shard_fetch_scale_with_shards)),
            coact_reserved_slots=int(r.get("coact_reserved_slots", cfg.retrieval.coact_reserved_slots)),
            coact_link_boost=float(r.get("coact_link_boost", cfg.retrieval.coact_link_boost)),
            # #264: doc-type boost mode (default-inert "additive").
            doc_type_boost_mode=str(r.get("doc_type_boost_mode", cfg.retrieval.doc_type_boost_mode)),
            # Issue #341: query-time cross-encoder rerank wiring (default-inert).
            rerank_enabled=bool(r.get("rerank_enabled", cfg.retrieval.rerank_enabled)),
            rerank_depth=int(r.get("rerank_depth", cfg.retrieval.rerank_depth)),
            rerank_model=str(r.get("rerank_model", cfg.retrieval.rerank_model)),
            rerank_cascade_depths=[int(d) for d in r.get("rerank_cascade_depths", cfg.retrieval.rerank_cascade_depths)],
            rerank_cascade_tau=float(r.get("rerank_cascade_tau", cfg.retrieval.rerank_cascade_tau)),
            rerank_pair_text=str(r.get("rerank_pair_text", cfg.retrieval.rerank_pair_text)),
            filing_scope_enabled=bool(r.get("filing_scope_enabled", cfg.retrieval.filing_scope_enabled)),
            long_query_fts5_min_terms=int(r.get("long_query_fts5_min_terms", cfg.retrieval.long_query_fts5_min_terms)),
            long_query_fts5_fallback=bool(r.get("long_query_fts5_fallback", cfg.retrieval.long_query_fts5_fallback)),
            query_title_weight=float(r.get("query_title_weight", cfg.retrieval.query_title_weight)),
            query_title_min_terms=int(r.get("query_title_min_terms", cfg.retrieval.query_title_min_terms)),
            tantivy_schema=str(r.get("tantivy_schema", cfg.retrieval.tantivy_schema)),
            tantivy_exact_boost=float(r.get("tantivy_exact_boost", cfg.retrieval.tantivy_exact_boost)),
            tantivy_stem_boost=float(r.get("tantivy_stem_boost", cfg.retrieval.tantivy_stem_boost)),
            tantivy_meta_boost=float(r.get("tantivy_meta_boost", cfg.retrieval.tantivy_meta_boost)),
            rerank_enabled_by_class=dict(
                r.get(
                    "rerank_enabled_by_class",
                    cfg.retrieval.rerank_enabled_by_class,
                )
                or {}
            ),
            authority_path_selectivity=bool(r.get("authority_path_selectivity", cfg.retrieval.authority_path_selectivity)),
        )

    # Stage 4 (2026-05-08) abstain config — global vs per_classifier mode.
    # Spec docs/specs/2026-05-08-stage-4-threshold-calibration.md §6.
    if "abstain" in raw:
        a = raw["abstain"]
        if not isinstance(a, dict):
            log.warning("[abstain] is not a table; ignoring")
        else:
            mode = str(a.get("mode", "global"))
            if mode not in ("global", "per_classifier"):
                log.warning(
                    "[abstain].mode=%r is invalid; falling back to 'global'", mode
                )
                mode = "global"
            # Issue #207 item 4: ABSTAIN ratio-gate knobs (default-inert;
            # must be > 0). Scalar keys — never mistaken for class
            # sub-tables by the discovery loop below (dict check).
            ratio_threshold = _positive_float(
                "abstain", "ratio_threshold", a, AbstainConfig.ratio_threshold)
            ratio_threshold_rrf_norm = _positive_float(
                "abstain", "ratio_threshold_rrf_norm", a,
                AbstainConfig.ratio_threshold_rrf_norm)
            per_class: Dict[str, AbstainClassFloors] = {}
            # Discover sub-tables — any [abstain.<cls>] block.
            for cls, block in a.items():
                if cls == "mode" or not isinstance(block, dict):
                    continue
                _warn_unknown(f"abstain.{cls}", block, AbstainClassFloors)
                per_class[cls] = AbstainClassFloors(
                    abstain_top=float(block.get("abstain_top",
                                                AbstainClassFloors.abstain_top)),
                    focused_top=float(block.get("focused_top",
                                                AbstainClassFloors.focused_top)),
                    tight_top=float(block.get("tight_top",
                                              AbstainClassFloors.tight_top)),
                    foveated_alpha=float(block.get("foveated_alpha",
                                                   AbstainClassFloors.foveated_alpha)),
                )
            if mode == "per_classifier":
                # Spec §6: per_classifier requires a `default` block (the runtime
                # fallback for missing classes). Other classes may be omitted
                # without raising — `floors_for(cls)` will fall back to default.
                if "default" not in per_class:
                    from .exceptions import ConfigError
                    raise ConfigError(
                        "[abstain].mode='per_classifier' requires an "
                        "[abstain.default] block (loader §6); none found."
                    )
            cfg.abstain = AbstainConfig(
                mode=mode,
                ratio_threshold=ratio_threshold,
                ratio_threshold_rrf_norm=ratio_threshold_rrf_norm,
                per_class=per_class,
            )

    # Session (CWoLa session/party fallback — 2026-04-13 fix for always-A bucket bug)
    if "session" in raw:
        s = raw["session"]
        _warn_unknown("session", s, SessionConfig)
        cfg.session = SessionConfig(
            default_party_id=str(s.get("default_party_id", cfg.session.default_party_id)),
            synthetic_session_window_s=int(s.get("synthetic_session_window_s", cfg.session.synthetic_session_window_s)),
            synthetic_session_enabled=bool(s.get("synthetic_session_enabled", cfg.session.synthetic_session_enabled)),
        )
        _apply_party_env(cfg)

    # PLR — stacked-classifier query-confidence head (dark by default)
    if "plr" in raw:
        p = raw["plr"]
        _warn_unknown("plr", p, PLRConfig)
        cfg.plr = PLRConfig(
            enabled=bool(p.get("enabled", cfg.plr.enabled)),
            model_path=str(p.get("model_path", cfg.plr.model_path)),
            expected_sha256=str(p.get("expected_sha256", cfg.plr.expected_sha256)),
            high_risk_threshold=float(
                p.get("high_risk_threshold", cfg.plr.high_risk_threshold)
            ),
        )

    # System One — optional typed-question packet judge (experimental, off)
    if "system_one" in raw:
        so = raw["system_one"]
        _warn_unknown("system_one", so, SystemOneConfig)
        d = cfg.system_one
        cfg.system_one = SystemOneConfig(
            enabled=bool(so.get("enabled", d.enabled)),
            url=str(so.get("url", d.url)),
            model=str(so.get("model", d.model)),
            api_key_env=str(so.get("api_key_env", d.api_key_env)),
            timeout_s=float(so.get("timeout_s", d.timeout_s)),
            min_interval_s=float(so.get("min_interval_s", d.min_interval_s)),
            know_threshold=float(so.get("know_threshold", d.know_threshold)),
            rerank_items=bool(so.get("rerank_items", d.rerank_items)),
            max_item_chars=int(so.get("max_item_chars", d.max_item_chars)),
        )

    # Headroom — optional proxy lifecycle controls
    if "headroom" in raw:
        h = raw["headroom"]
        _warn_unknown("headroom", h, HeadroomConfig)
        cfg.headroom = HeadroomConfig(
            enabled=bool(h.get("enabled", cfg.headroom.enabled)),
            autostart=bool(h.get("autostart", cfg.headroom.autostart)),
            host=str(h.get("host", cfg.headroom.host)),
            port=int(h.get("port", cfg.headroom.port)),
            mode=str(h.get("mode", cfg.headroom.mode)),
            dashboard_path=str(h.get("dashboard_path", cfg.headroom.dashboard_path)),
            route_upstream=bool(h.get("route_upstream", cfg.headroom.route_upstream)),
        )

    # Classifier — upstream rule-based query classifier / injection router
    if "classifier" in raw:
        cls_section = raw["classifier"]
        _warn_unknown("classifier", cls_section, ClassifierConfig)
        cfg.classifier = ClassifierConfig(
            enabled=bool(cls_section.get("enabled", cfg.classifier.enabled)),
        )

    # Know — Stage 6 KnowBlock confidence logistic (2026-06-12: folded in
    # from the know_calibration shadow loader). Per-field soft-fail mirrors
    # the old loader exactly: a malformed calibration write must never be
    # able to break startup or retrieval, so bad betas / stale_after_days
    # fall back to ship-time defaults with a WARNING instead of raising.
    if "know" in raw:
        k = raw["know"]
        _warn_unknown("know", k, KnowConfig)
        betas_raw = k.get("betas", list(_KNOW_DEFAULT_BETAS))
        try:
            betas = [float(b) for b in betas_raw]
        except (TypeError, ValueError):
            log.warning("[know] betas is malformed; using defaults")
            betas = list(_KNOW_DEFAULT_BETAS)
        if len(betas) != len(_KNOW_DEFAULT_BETAS):
            log.warning(
                "[know] betas length %d != expected %d; using defaults",
                len(betas), len(_KNOW_DEFAULT_BETAS),
            )
            betas = list(_KNOW_DEFAULT_BETAS)
        try:
            stale_after_days = int(
                k.get("stale_after_days", _KNOW_DEFAULT_STALE_AFTER_DAYS)
            )
            if stale_after_days < 0:
                raise ValueError("negative")
        except (TypeError, ValueError):
            log.warning(
                "[know] stale_after_days is malformed; using default %d",
                _KNOW_DEFAULT_STALE_AFTER_DAYS,
            )
            stale_after_days = _KNOW_DEFAULT_STALE_AFTER_DAYS

        def _know_float(key: str, default: float) -> float:
            try:
                return float(k.get(key, default))
            except (TypeError, ValueError):
                log.warning("[know] %s is malformed; using default %s", key, default)
                return default

        neutral: Optional[List[float]] = None
        if k.get("neutral") is not None:
            try:
                parsed = [float(v) for v in k["neutral"]]
            except (TypeError, ValueError):
                parsed = []
            if len(parsed) == _KNOW_N_FEATURES:
                neutral = parsed
            else:
                log.warning(
                    "[know] neutral must be a list of %d numbers; ignoring it "
                    "(unavailable inputs contribute nothing)", _KNOW_N_FEATURES,
                )

        fitted_inputs: Optional[List[str]] = None
        if k.get("fitted_inputs") is not None:
            raw_fit = k["fitted_inputs"]
            names = [str(v) for v in raw_fit] if isinstance(raw_fit, list) else []
            if names and set(names) <= set(_KNOW_FEATURE_NAMES):
                fitted_inputs = names
            else:
                log.warning(
                    "[know] fitted_inputs must list names from %s; ignoring it "
                    "(fit profile not recorded)", ", ".join(_KNOW_FEATURE_NAMES),
                )

        model = str(k.get("model", "legacy")).strip().lower()
        if model not in ("legacy", "lanes"):
            log.warning("[know] model must be 'legacy' or 'lanes', got %r; using 'legacy'", k.get("model"))
            model = "legacy"
        from .scoring.know_lanes import CE_FEATURES as _CE_FEATURES
        from .scoring.know_lanes import FEATURE_NAMES as _BASE_LANE_FEATURES
        _LANE_FEATURES = _BASE_LANE_FEATURES + _CE_FEATURES
        lanes_betas: Dict[str, float] = {}
        raw_lb = k.get("lanes_betas") or {}
        if isinstance(raw_lb, dict):
            for name, val in raw_lb.items():
                if name not in _LANE_FEATURES:
                    log.warning("[know] lanes_betas: unknown feature %r ignored (known: %s)",
                                name, ", ".join(_LANE_FEATURES))
                    continue
                try:
                    lanes_betas[str(name)] = float(val)
                except (TypeError, ValueError):
                    log.warning("[know] lanes_betas: %r is not a number; ignored", name)
        else:
            log.warning("[know] lanes_betas must be a table of {feature = beta}; ignoring it")

        cfg.know = KnowConfig(
            model=model,
            lanes_intercept=_know_float("lanes_intercept", 0.0),
            lanes_betas=lanes_betas,
            lanes_platt_a=_know_float("lanes_platt_a", 1.0),
            lanes_platt_b=_know_float("lanes_platt_b", 0.0),
            lanes_ce_model=str(k.get("lanes_ce_model", "") or "").strip(),
            neutral=neutral,
            fitted_inputs=fitted_inputs,
            emit_floor=_know_float("emit_floor", _KNOW_DEFAULT_EMIT_FLOOR),
            s_ref=_know_float("s_ref", _KNOW_DEFAULT_S_REF),
            g_ref=_know_float("g_ref", _KNOW_DEFAULT_G_REF),
            betas=betas,
            calibrated_at=(
                str(k["calibrated_at"])
                if k.get("calibrated_at") is not None
                else None
            ),
            calibrated_on_n=(
                int(k["calibrated_on_n"])
                if k.get("calibrated_on_n") is not None
                else None
            ),
            stale_after_days=stale_after_days,
        )

    # Hardware section — see docs/specs/2026-05-04-hardware-detection-design.md.
    # Always run, even if [hardware] is absent, because the [compressor]
    # device deprecation shim must fire whenever the legacy key is set.
    hw = raw.get("hardware", {})
    if isinstance(hw, dict):
        _warn_unknown("hardware", hw, Hardware)
    if isinstance(hw.get("batch_sizes"), str) and hw["batch_sizes"] == "auto":
        bs: Dict[str, int] = {}
    elif isinstance(hw.get("batch_sizes"), dict):
        bs = {k: int(v) for k, v in hw["batch_sizes"].items()}
    else:
        bs = {}
    hardware_device = hw.get("device", "auto")

    # Deprecation shim for [compressor] device. Fires whenever the legacy
    # key is present, even if [hardware] is also set — the warning text
    # MUST contain both "deprecated" and "override" in the both-set case
    # so test_hardware_overrides_ribosome_device's substring asserts
    # match. Don't reword without updating the tests.
    ribosome_device = raw.get("ribosome", {}).get("device")
    if ribosome_device is not None:
        if "device" in hw:
            log.warning(
                "[ribosome] device is deprecated; [hardware] device=%r takes "
                "precedence (override). Remove [ribosome] device.", hardware_device,
            )
        else:
            log.warning(
                "[ribosome] device is deprecated; move to [hardware] device. "
                "Using ribosome.device=%r for now.", ribosome_device,
            )
            hardware_device = ribosome_device

    cfg.hardware = Hardware(
        device=str(hardware_device),
        rerank_device=str(hw.get("rerank_device", "auto")),
        batch_sizes=bs,
        low_vram_threshold_gb=float(hw.get("low_vram_threshold_gb", 4.0)),
        lazy_encoders=bool(hw.get("lazy_encoders", True)),
    )

    # Vault — Obsidian export (opt-in, off by default)
    v_section = raw.get("vault", {})
    _warn_unknown("vault", v_section, VaultConfig)
    v_traces_section = v_section.get("traces", {})
    _warn_unknown("vault.traces", v_traces_section, VaultTracesConfig)
    cfg.vault = VaultConfig(
        enabled=v_section.get("enabled", cfg.vault.enabled),
        path=v_section.get("path", cfg.vault.path),
        party_id=v_section.get("party_id", cfg.vault.party_id),
        fan_out_threshold=v_section.get("fan_out_threshold", cfg.vault.fan_out_threshold),
        redact_body=v_section.get("redact_body", cfg.vault.redact_body),
        stale_threshold=v_section.get("stale_threshold", cfg.vault.stale_threshold),
        traces=VaultTracesConfig(
            enabled=v_traces_section.get("enabled", cfg.vault.traces.enabled),
            retention_hours=v_traces_section.get("retention_hours", cfg.vault.traces.retention_hours),
            max_retention_hours_hard=v_traces_section.get("max_retention_hours_hard", cfg.vault.traces.max_retention_hours_hard),
            max_count=v_traces_section.get("max_count", cfg.vault.traces.max_count),
            rollup_enabled=v_traces_section.get("rollup_enabled", cfg.vault.traces.rollup_enabled),
            rollup_shard=v_traces_section.get("rollup_shard", cfg.vault.traces.rollup_shard),
            prune_interval_minutes=v_traces_section.get("prune_interval_minutes", cfg.vault.traces.prune_interval_minutes),
            trigger_only=v_traces_section.get("trigger_only", cfg.vault.traces.trigger_only),
        ),
    )

    # Fix 1: synonym map
    if "synonyms" in raw:
        cfg.synonym_map = {
            k: list(v) for k, v in raw["synonyms"].items()
        }

    # Coherence guard: if the ribosome is disabled (the LLM-free design
    # default — see docs/MISSION.md) but ingestion.backend still asks for
    # an LLM-backed path (``ollama`` / ``deberta`` / ``litellm``), the
    # CLI ``cymatix ingest`` call will raise ``TranscriptionError: Pack
    # failed: Ribosome is disabled`` on the first chunk. The two settings
    # contradict each other; flip ``ingestion.backend`` to ``"cpu"`` so
    # the spaCy/heuristic CpuTagger handles the ingest. Emit at WARNING
    # so the operator can see the auto-fallback in logs and disable it
    # by either (a) enabling ``[ribosome]`` explicitly or (b) setting
    # ``[ingestion] backend = "cpu"`` themselves. Requires the ``[cpu]``
    # extra (spaCy) to be installed — CpuTagger logs its own warning if
    # spaCy is missing.
    if (
        not cfg.ribosome.enabled
        and cfg.ingestion.backend in ("ollama", "deberta", "litellm")
    ):
        log.warning(
            "[ribosome] enabled=false but [ingestion] backend=%r requires the "
            "ribosome — auto-falling-back to backend='cpu' (spaCy CpuTagger). "
            "Install the [cpu] extra if you have not. Override by either "
            "enabling [ribosome] or setting [ingestion] backend='cpu' / 'hybrid' "
            "explicitly in cymatix.toml.",
            cfg.ingestion.backend,
        )
        cfg.ingestion.backend = "cpu"

    # Per-request retrieval profiles. Validated last, against the fully
    # loaded [retrieval]/[budget] sections; a bad profile fails the load
    # loudly (ProfileError) rather than surfacing as a 400 on a request.
    if "retrieval_profiles" in raw:
        from .retrieval.profiles import parse_retrieval_profiles

        cfg.retrieval_profiles = parse_retrieval_profiles(raw["retrieval_profiles"], cfg)

    log.info("Config loaded from %s", config_path)
    _record_config_source(str(path), via, "file")
    return _warn_retired_knobs(cfg)
