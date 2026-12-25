"""
KnowledgeStore — SQLite cold storage for the document pool.

Bio analogue (legacy term: genome):
    The genome is the full DNA library. Only ~1% is expressed per cell cycle.
    Our knowledge store stores all context documents in SQLite with a tags index
    for fast retrieval. Chromatin state controls accessibility.

Includes:
    - DDL (documents table + promoter_index join table)
    - Content-addressed document IDs (SHA256[:16])
    - Fix 1: synonym expansion for tags queries
    - Fix 1: co-activation pull-forward (associative memory)
    - Compaction (decay stale documents → COLD lifecycle tier)
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import weakref
import uuid
from contextlib import contextmanager, nullcontext
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from . import clock
from .request_scoped import LastQueryValue, own_last
from .serialized_conn import CommitCountingConnection, SerializedConnection
from .accel import (
    json_loads,
    json_dumps,
    parse_promoter,
    parse_epigenetics,
    clear_parse_caches,
    batch_update_epigenetics,
)
from . import native as _native
from .exceptions import PromoterMismatch
from .hardware import READER_CACHED_STATEMENTS, SqliteMemPlan, sqlite_memory_budget
from .schemas import ChromatinState, EpigeneticMarkers, Gene, PromoterTags
from .embedding_blob import decode_embedding, embedding_to_blob
from .plugins.api import QueryScope
from .retrieval.measurement import current_retrieval, trace_retrieval
from .retrieval.stage_dump import FULL_TIER_STAGES, current_dump, record_tiers
from .sqlite_uri import sqlite_ro_uri
from .retrieval.query_title import TITLE_FETCH_DEPTH, fuse_title_hits, query_title_terms, search_terms
from .retrieval.profiles import (
    RetrievalOverride,
    active_profile,
    bind_active_profile,
    install_profiled_knobs,
    use_retrieval_profile,
)

log = logging.getLogger(__name__)

#: Writer connection busy_timeout (ms). The cover-index background build
#: temporarily raises it (storage.ddl._WRITER_BUILD_BUSY_MS).
WRITER_BUSY_MS = 30000


def filter_gene_ids_by_scope(
    cur: Any,
    gene_ids: Iterable[str],
    query_scope: Optional[QueryScope],
) -> set[str]:
    """Return the subset of *gene_ids* permitted by *query_scope* (fail-closed)."""
    ids = [gid for gid in dict.fromkeys(gene_ids) if gid]
    if not ids:
        return set()
    if query_scope is None or query_scope.is_unrestricted:
        return set(ids)
    if query_scope.deny_all:
        return set()

    has_attr = True
    try:
        has_attr = bool(cur.execute(
            "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='gene_attribution'"
        ).fetchone()[0])
    except Exception:
        has_attr = False

    if not has_attr and not query_scope.allow_unattributed:
        return set()

    attr_map: Dict[str, Tuple[Optional[str], Optional[str], Optional[str]]] = {}
    if has_attr:
        for _ph, _batch in _iter_in_batches(ids):
            rows = cur.execute(
                f"SELECT gene_id, org_id, party_id, participant_id "
                f"FROM gene_attribution WHERE gene_id IN ({_ph})",
                _batch,
            ).fetchall()
            for r in rows:
                attr_map[r["gene_id"]] = (r["org_id"], r["party_id"], r["participant_id"])

    need_doc_meta = bool(query_scope.denied_source_kinds) or query_scope.allowed_acl_tags is not None
    doc_meta_map: Dict[str, Tuple[Optional[str], Optional[str]]] = {}
    if need_doc_meta:
        for _ph, _batch in _iter_in_batches(ids):
            rows = cur.execute(
                f"SELECT gene_id, source_kind, promoter FROM genes WHERE gene_id IN ({_ph})",
                _batch,
            ).fetchall()
            for r in rows:
                doc_meta_map[r["gene_id"]] = (r["source_kind"], r["promoter"])

    denied_kinds = set(query_scope.denied_source_kinds or ())
    allowed_acl = (
        set(query_scope.allowed_acl_tags)
        if query_scope.allowed_acl_tags is not None
        else None
    )

    allowed: set[str] = set()
    for gid in ids:
        attr = attr_map.get(gid)
        if attr is None:
            if not query_scope.allow_unattributed:
                continue
        else:
            org_id, party_id, participant_id = attr
            if query_scope.org_id is not None and org_id != query_scope.org_id:
                continue
            if query_scope.party_id is not None and party_id != query_scope.party_id:
                continue
            if query_scope.participant_id is not None and participant_id != query_scope.participant_id:
                continue

        if need_doc_meta:
            source_kind, raw_promoter = doc_meta_map.get(gid, (None, None))
            if denied_kinds and source_kind in denied_kinds:
                continue
            if allowed_acl is not None:
                doc_tags: set[str] = set()
                if raw_promoter:
                    try:
                        parsed = json_loads(raw_promoter) if isinstance(raw_promoter, str) else raw_promoter
                        if isinstance(parsed, dict):
                            meta_dict = parsed.get("metadata")
                            raw_acl = (
                                meta_dict.get("acl_tags")
                                if isinstance(meta_dict, dict)
                                else None
                            )
                            if raw_acl is None:
                                raw_acl = parsed.get("acl_tags")
                            if isinstance(raw_acl, list):
                                doc_tags = {str(t) for t in raw_acl if t is not None}
                    except Exception:
                        doc_tags = set()
                if not (doc_tags & allowed_acl):
                    continue

        allowed.add(gid)
    return allowed

# W2.2-narrow (eps_band_coverage): how deep into the fused head the
# distinct-term coverage map is computed. The bands that can move delivery
# live in the head; 60 covers the receipted 13-45 target range with margin
# at ~60 point content fetches per query (evidence:
# benchmarks/dogfood/erb/receipts/semantic_above_gold_947k_2026-08-31.json).
COVERAGE_TIEBREAK_DEPTH = 60

# Tokenizer for the coverage tie-break — the same token family as
# accel.extract_query_signals so query terms and content tokens agree.
_COVERAGE_TOKEN_RE = re.compile(r"[a-z0-9_/\-]+")

# SQLite's default SQLITE_LIMIT_COMPOUND_SELECT: max members of one
# compound SELECT. _tag_prefix_sql nests its per-term UNION ALL to stay under it.
_COMPOUND_SELECT_LIMIT = 500

# Tag clean fast path: at most this many cold documents are listed in the
# snapshot and excluded by the tag tiers; more and the store is not clean
# (the tiers validate every id). ``CYMATIX_TAG_CLEAN_MAX_EXCLUDED`` overrides.
_TAG_CLEAN_MAX_EXCLUDED_DEFAULT = 10_000


def _tag_clean_max_excluded() -> int:
    raw = os.environ.get("CYMATIX_TAG_CLEAN_MAX_EXCLUDED", "").strip()
    try:
        return max(0, int(raw)) if raw else _TAG_CLEAN_MAX_EXCLUDED_DEFAULT
    except ValueError:
        return _TAG_CLEAN_MAX_EXCLUDED_DEFAULT

# #552 tag-search: Tier-2 prefix and Tier-3 FTS MATCH fetches run on a small
# per-store worker pool (own mode=ro reader per worker thread) while Tier 1
# runs on the caller. Two workers = the two overlapped fetches of one query;
# under concurrent queries a task that has not started is run inline instead
# of queueing, so a busy pool is never slower than the serial path.
# CYMATIX_TIER_SQL_OVERLAP=0 (or the tier_sql_overlap kwarg) turns it off.
_TIER_POOL_WORKERS = 2
_OFF_VALUES = ("0", "false", "no", "off")


def _tier_sql_overlap_from_env() -> bool:
    return os.environ.get("CYMATIX_TIER_SQL_OVERLAP", "1").strip().lower() not in _OFF_VALUES


def _fts_match_sql(prefilter_bare_clause: str) -> str:
    """Tier-3 MATCH fetch; one text for the serial and the overlapped path."""
    return f"""
                        SELECT gene_id, rank
                        FROM genes_fts
                        WHERE genes_fts MATCH ?
                        {prefilter_bare_clause}
                        ORDER BY rank
                        LIMIT ?
                        """


def _resolve_overlap(fut, inline):
    """Result of an overlapped fetch, or ``inline()`` when it never started.

    A task still queued (pool busy with other queries) is cancelled and run on
    the caller, so a saturated pool degrades to the serial path, not worse.
    A worker's exception re-raises here, where the serial fetch would raise.
    """
    if fut is not None and fut.cancel():
        fut = None
    return inline() if fut is None else fut.result()


# ── Struggle 1 fix: source-path deny list ───────────────────────────────
#
# Paths that are structurally noise regardless of content. Any document whose
# source_id matches one of these patterns goes directly to HETEROCHROMATIN
# without computing a density score — it's cheaper and more reliable than
# relying on the scorer for content types we already know are noise.
#
# Categories covered:
#   - Build artifacts (.next, node_modules, __pycache__, dist, build, target)
#   - Lockfiles and minified bundles
#   - Web manifest files (app-paths-manifest.json, reference-manifest.js)
#   - Non-English locale directories (software i18n is high-volume low-signal)
#
# NOT in this list (deliberate):
#   - *.csv — business CSVs (customer data, financial records, invoice exports)
#     are legitimate ingest targets. Generic low-density CSVs will be caught
#     by the score gate instead.
#   - *.json — JSON is everywhere, most of it is config/data with signal
#   - *.md — markdown is primary signal content
#   - Cargo.toml / pyproject.toml — project metadata is signal
#   - Steam / game content (SteamLibrary, steamapps, BeamNG, Hades,
#     Factorio, Dyson Sphere, etc.) — reframed as high-SNR signal on
#     2026-04-10. Game files are content-dense with unambiguous literal
#     values (configs, enums, item IDs, code) and empirically produced
#     86% of correct answers on the N=50 v2 NIAH benchmark before the
#     original gate. Individual low-density game documents still get caught
#     by the score gate; the structural path is no longer a categorical
#     reject. See docs/BENCHMARKS.md and ~/.cymatix/shared/handoffs/ for
#     the full empirical basis.
#
# Patterns are anchored to directory boundaries to avoid false positives
# on legitimate files that happen to contain the substring.
#
# Issue #207 item 5: this is the documented built-in deny list. Deployments
# that need extra structural exclusions add regex fragments via
# ``[ingestion] deny_list_extra`` (config.py IngestionConfig) instead of
# editing this module — they're ORed onto DENY_PATTERNS + LOCALE_DENY_PATTERN
# (below) at KnowledgeStore construction time. This constant itself is
# unchanged by that knob; it stays the canonical "what ships out of the box"
# reference.
DENY_PATTERNS = [
    # Build artifacts
    r"[\\/]\.next[\\/]",
    r"[\\/]node_modules[\\/]",
    r"[\\/]__pycache__[\\/]",
    r"[\\/]dist[\\/]",
    r"[\\/]build[\\/](?!\.(bat|ps1|sh)$)",  # keep build.bat/build.sh etc.
    r"[\\/]target[\\/]debug[\\/]",
    r"[\\/]target[\\/]release[\\/]",
    # Lockfiles / manifests
    r"[\\/]package-lock\.json$",
    r"[\\/]yarn\.lock$",
    r"[\\/]Cargo\.lock$",
    r"[\\/]uv\.lock$",
    r"[\\/]poetry\.lock$",
    r"[\\/]Pipfile\.lock$",
    r"[\\/]composer\.lock$",
    # Minified bundles / source maps
    r"\.min\.(js|css|mjs)$",
    r"\.map$",
    # Next.js / web-framework manifests
    r"app-paths-manifest\.json$",
    r"app-build-manifest\.json$",
    r"_buildManifest\.js$",
    r"_ssgManifest\.js$",
    r"client-reference-manifest\.(js|json)$",
    r"server-reference-manifest\.(js|json)$",
    # Binary / compiled artifacts
    r"\.(pyc|pyo|so|dll|dylib|exe|wasm|bin|pack|idx)$",
]

# Non-English software locale directories (English is kept as the primary
# user base; other locales are high-volume low-signal for typical retrieval
# workloads). Game subtitles are NOT covered by this pattern — they're
# reframed as signal along with the rest of the game content.
#
# Issue #207 item 5: split out of DENY_PATTERNS into its own named constant
# so it can be toggled independently via ``[ingestion]
# locale_demotion_enabled`` (default True — byte-identical to the prior
# always-on behavior) for deployments that DO want non-English locale/
# directories ingested.
LOCALE_DENY_PATTERN = r"[\\/]locale[\\/](?!en[\\/])[a-z]{2,3}[\\/]"

# Back-compat aliases for the pre-#207 private names (this module's own
# code and any external callers that imported the "private" name).
_DENY_PATTERNS = DENY_PATTERNS + [LOCALE_DENY_PATTERN]
_DENY_RE = re.compile("|".join(_DENY_PATTERNS), re.IGNORECASE)


def build_deny_regex(
    extra_patterns: Optional[List[str]] = None,
    locale_demotion_enabled: bool = True,
) -> "re.Pattern[str]":
    """Compile the structural deny-list regex for one KnowledgeStore.

    Issue #207 item 5: ``extra_patterns`` (``[ingestion] deny_list_extra``)
    are regex fragments ORed onto the built-in ``DENY_PATTERNS``, same
    ``re.IGNORECASE`` semantics. ``locale_demotion_enabled=False`` drops
    ``LOCALE_DENY_PATTERN`` so non-English ``locale/`` directories are no
    longer structurally excluded. Defaults reproduce the prior hardwired
    behavior byte-for-byte.
    """
    patterns = list(DENY_PATTERNS)
    if locale_demotion_enabled:
        patterns.append(LOCALE_DENY_PATTERN)
    patterns.extend(extra_patterns or ())
    return re.compile("|".join(patterns), re.IGNORECASE)


def is_denied_source(
    source_id: Optional[str],
    deny_re: "Optional[re.Pattern[str]]" = None,
) -> bool:
    """Return True iff source_id matches the structural noise deny list.

    Exposed as a module-level function so tests and scripts can reuse it
    without constructing a full KnowledgeStore instance. ``deny_re``
    defaults to the module-level ``_DENY_RE`` (built-in patterns, locale
    demotion on) — pass a ``build_deny_regex(...)`` result to honor a
    KnowledgeStore's configured ``deny_list_extra`` /
    ``locale_demotion_enabled`` (Issue #207 item 5).
    """
    if not source_id:
        return False
    return bool((deny_re or _DENY_RE).search(source_id))


# ── Path tokenization for the path_key_index retrieval layer ────────────
# Splits source_id on common path separators + common filename punctuation.
# Each token becomes a retrieval signal paired with the document's key_values
# keys. A query like "what is the value of cymatix_port?" hits the index on
# path_token='cymatix' AND kv_key='port' → direct boost to the document.
#
# No LLM, no manual project list, no re-ingest required — purely derived
# from source_id + CpuTagger-extracted key_values. When a new project
# ingests at /SomeDir/NewProject/..., the token "newproject" becomes a
# retrieval signal automatically.
_PATH_SPLIT_RE = re.compile(r"[\\/\-_.\s:]+")

# Tokens that appear on nearly every path and carry no discriminating
# signal. Keeping this list tiny on purpose — it's the only maintenance
# burden, and overflowing it would be throwing signal away. Subset
# chosen from the actual source_id distribution on the 2026-04-12 knowledge store.
_PATH_NOISE_TOKENS = frozenset({
    "",
    # Drive / filesystem roots
    "f", "c", "d", "e", "g", "h",
    # Ubiquitous container dirs
    "projects", "project", "src", "lib", "app", "apps", "test", "tests",
    "docs", "doc", "main", "master", "common", "shared", "core", "util",
    "utils", "include", "includes", "public", "private", "tmp", "temp",
    "cache", "dist", "build", "bin", "obj", "x64", "x86", "arm64", "debug",
    "release", "data", "file", "files", "assets", "resources", "scripts",
    "config", "configs", "node_modules", "pycache", "__pycache__",
    # Filename-level noise
    "init", "index", "new", "old", "copy", "readme", "license",
    # Extensions that appear as tokens after splitting
    "py", "js", "ts", "tsx", "jsx", "md", "txt", "json", "toml", "yaml",
    "yml", "ini", "cfg", "xml", "html", "css", "scss", "rs", "go",
    "java", "c", "cpp", "h", "hpp", "sh", "bat", "ps1", "log",
})



def path_tokens(source_id: Optional[str]) -> set:
    """Extract retrieval-signal tokens from a file path.

    Splits on path separators and common filename punctuation, lowercases
    everything, drops single-char tokens and generic noise (see
    _PATH_NOISE_TOKENS). The result is the set of tokens that meaningfully
    identify this document's provenance for compound-lookup retrieval.

    Examples:
        "F:/Projects/cymatix-context/cymatix_context/config.py"
          → {"cymatix-context", "cymatix_context", "cymatix", "context"}

        "F:/SteamLibrary/steamapps/common/Hades II/content/maps.lua"
          → {"steamlibrary", "steamapps", "hades", "ii", "content", "maps"}

        "F:/Projects/CosmicTasha/src/components/Hero.tsx"
          → {"cosmictasha", "components", "hero"}

    Exposed as a module-level function so tests, backfill scripts, and
    retrieval code can reuse it without constructing a KnowledgeStore.
    """
    if not source_id:
        return set()
    out = set()
    # First pass: raw split on separators + punctuation
    for tok in _PATH_SPLIT_RE.split(source_id):
        t = tok.lower()
        if len(t) <= 1 or t in _PATH_NOISE_TOKENS:
            continue
        out.add(t)
        # Sub-split on interior hyphens/underscores to surface "cymatix"
        # from "cymatix-context" and "cymatix_context". Keeps the compound
        # form too so direct matches still work.
        if "-" in t or "_" in t:
            for sub in re.split(r"[-_]+", t):
                s = sub.lower()
                if len(s) > 1 and s not in _PATH_NOISE_TOKENS:
                    out.add(s)
    return out


def file_tokens(source_id: Optional[str]) -> set:
    """Extract tokens from just the filename (basename), excluding folders.

    Companion to path_tokens() — where that returns folder + file tokens
    mixed together, this returns only the basename's tokens. Motivated by
    the "same-folder-wrong-file" failure mode on the 10-needle bench:
    a query for "cymatix pipeline" matches path_tokens on any document under
    cymatix-context/, but only the documents whose filename itself mentions
    "pipeline" deserve a coordinate-confidence boost.

    Uses the same split + noise rules as path_tokens() but restricts
    input to the basename after the last separator.

    Examples:
        "F:/Projects/cymatix-context/docs/architecture/PIPELINE_LANES.md"
          → {"pipeline", "lanes"}

        "F:/Projects/cymatix-context/cymatix_context/retrieval.py"
          → {"retrieval"}

        "F:/Projects/cymatix-context/cymatix_context/genome.py"
          → {"knowledge store"}
    """
    if not source_id:
        return set()
    # Find the last separator (either / or \) to isolate the basename.
    # PurePath would also work but adds an import; cheap local split is fine.
    for sep in ("/", "\\"):
        if sep in source_id:
            basename = source_id.rsplit(sep, 1)[-1]
            break
    else:
        basename = source_id
    if not basename:
        return set()
    out = set()
    for tok in _PATH_SPLIT_RE.split(basename):
        t = tok.lower()
        if len(t) <= 1 or t in _PATH_NOISE_TOKENS:
            continue
        out.add(t)
        if "-" in t or "_" in t:
            for sub in re.split(r"[-_]+", t):
                s = sub.lower()
                if len(s) > 1 and s not in _PATH_NOISE_TOKENS:
                    out.add(s)
    return out


# Thresholds for the score-based gate. Calibrated against the 2026-04-10
# noise-diluted knowledge store (8,063 documents, ~42% structural noise). See
# scripts/simulate_density_gate_v2.py for the empirical basis.
_DENSITY_HETEROCHROMATIN_THRESHOLD = 0.50
_DENSITY_EUCHROMATIN_THRESHOLD = 1.00
_DENSITY_CONTENT_LENGTH_FLOOR = 100  # chars — prevents tiny-content score explosion
_DENSITY_ACCESS_OVERRIDE = 5         # access_count >= this keeps document OPEN regardless

# Working-set inference (Phase 1 slice 2 of the 8D dimensional roadmap).
# A document with at least _DENSITY_RATE_MIN_HITS accesses in the last
# _DENSITY_RATE_WINDOW seconds is considered "actively used right now"
# and gets the OPEN override regardless of static density score. The
# rate signal is sharper than the monotonic _DENSITY_ACCESS_OVERRIDE
# because it distinguishes "hot last hour" from "hot once a year ago" —
# the monotonic counter conflates them. Documents with empty recent_accesses
# buffers (legacy documents that pre-date Phase 1, or freshly ingested
# documents that haven't been touched yet) fall through to the monotonic
# fallback path, preserving backward compatibility.
#
# Reference: ~/.cymatix/shared/handoffs/2026-04-11_8d_dimensional_roadmap.md
_DENSITY_RATE_WINDOW = 3600.0   # 1-hour window
_DENSITY_RATE_MIN_HITS = 3      # ≥3 accesses in the window → override

# TTL for the memoized corpus-size count used by the IDF-weighted lexical
# anchor tier. Re-queried at most once per window to avoid a COUNT(*) on
# every retrieval call.
_CORPUS_SIZE_TTL = 60.0

# SQLite caps `WHERE col IN (?, ?, ...)` placeholders at
# SQLITE_LIMIT_VARIABLE_NUMBER. The historical default is 999; modern builds
# raise it (2000 on the Python 3.12 / SQLite 3.50 ARM64+x86 wheels we ship to,
# 32766 in some compile defaults). Batch size 500 stays under every cap we
# care about while keeping the loop overhead negligible for typical retrievals
# (gene_scores cardinality is usually well below 500 with SPLADE-on; this only
# loops when callers pass huge candidate sets).
_IN_BATCH_SIZE = 500


def _authority_head_select(use_index: bool, include_access_rate: bool = False) -> str:
    """Authority fetch: full source_id plus the promoter/epigenetics heads.

    Spelled exactly as ``storage.ddl.GENES_AUTHORITY_INDEX`` indexes them so
    SQLite can answer it from that index. ``use_index`` adds ``INDEXED BY``:
    without it the planner picks the unique primary-key index for the
    ``gene_id`` lookup and reads the full rows anyway (observed on the 947k
    ERB bed, SQLite 3.50, no ``sqlite_stat1``). When ``include_access_rate``
    is True, also projects the 5th index column
    (``AUTHORITY_EMPTY_ACCESSES_SQL``) so the native scan can prefilter
    ``access_rate`` in the same single index pass. Concatenated, not formatted:
    the promoter expression contains literal braces. Callers append
    ``"<placeholders>)"``. (Imported lazily: ``storage`` imports this module.)
    """
    from .storage import ddl

    hint = f" INDEXED BY {ddl.GENES_AUTHORITY_INDEX}" if use_index else ""
    extra = f", {ddl.AUTHORITY_EMPTY_ACCESSES_SQL}" if include_access_rate else ""
    return (
        "SELECT gene_id, " + ddl.AUTHORITY_SOURCE_SQL + ", "
        + ddl.AUTHORITY_PROMOTER_HEAD_SQL + ", " + ddl.AUTHORITY_EPI_HEAD_SQL
        + extra
        + " FROM genes" + hint + " WHERE gene_id IN ("
    )


def _access_rate_index_select() -> str:
    """Index-only access-rate prefilter: candidates that MAY have accesses.

    Drops rows whose epigenetics contains the exact ``"recent_accesses":[]``
    (the legacy ``NOT LIKE`` filter drops them too) and NULL epigenetics,
    answered from ``storage.ddl.GENES_AUTHORITY_INDEX``. Callers append
    ``"<placeholders>)"``.
    """
    from .storage import ddl

    return (
        f"SELECT gene_id FROM genes INDEXED BY {ddl.GENES_AUTHORITY_INDEX} "
        f"WHERE {ddl.AUTHORITY_EMPTY_ACCESSES_SQL} = 0 AND gene_id IN ("
    )


# created_at as serialized by DocumentSignals.model_dump_json (first key,
# compact form). Anything not in exactly this shape takes the model parse.
_CREATED_AT_RE = re.compile(
    r'\{"created_at":(-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)[,}]'
)
# domains as serialized by DocumentTags.model_dump_json (first key).
_DOMAINS_RE = re.compile(r'\{"domains":\[([^\]]*)\]')


def _domain_hit_fast(raw_promoter, lower_terms: List[str]) -> Optional[bool]:
    """Domain-primacy answer from the compact serialized prefix, or None.

    None means the prefix does not settle it and the model parse must. The
    answer depends only on the text up to the first ``]``, so it is the same
    for the full promoter and for its head as stored in the authority index
    (``storage.ddl.AUTHORITY_PROMOTER_HEAD_SQL``). A non-str value raises
    TypeError, as the regex always has.
    """
    m = _DOMAINS_RE.match(raw_promoter)
    if m is None:
        return None
    g = m.group(1)
    if g.isascii() and "\\" not in g:
        gl = g.lower()
        if not any(t in gl for t in lower_terms):
            return False
    try:
        doms = json_loads("[" + g + "]")
    except ValueError:
        return None  # e.g. a domain containing "]" truncated the match
    if doms is not None and all(isinstance(d, str) for d in doms):
        top = {d.lower() for d in doms[:3]}
        return any(t in top for t in lower_terms)
    return None


def _created_at_fast(raw_epigenetics) -> Optional[float]:
    """created_at read from the compact serialized prefix, or None.

    None means the model parse must decide. The regex match ends at the
    first ``,`` or ``}`` after the number, so a head of the epigenetics text
    that contains that character gives the same answer as the full text, and
    a shorter head gives None (``storage.ddl.AUTHORITY_EPI_HEAD_SQL``).
    """
    m = (_CREATED_AT_RE.match(raw_epigenetics)
         if raw_epigenetics.startswith('{"created_at"') else None)
    if m is None:
        return None
    return float(m.group(1))


def _primary_domain_hit(raw_promoter: str, lower_terms: List[str]) -> bool:
    """True when a query term equals one of the top-3 domains (lowercased).

    Same answer as ``parse_promoter(raw).domains[:3]`` membership, without a
    pydantic parse for the common case: compact model-serialized JSON whose
    domains list is read directly (and rejected by substring before decoding).
    Any other shape falls back to the model parse.
    """
    hit = _domain_hit_fast(raw_promoter, lower_terms)
    if hit is not None:
        return hit
    prom = parse_promoter(raw_promoter)
    if prom and prom.domains:
        top = {d.lower() for d in prom.domains[:3]}
        return any(t in top for t in lower_terms)
    return False


def _source_boost(
    source_id: Optional[str],
    lower_terms: List[str],
    term_weight: Optional[Callable[[str], float]] = None,
) -> float:
    """Source-authority part of the authority boost (+2.0, or weighted)."""
    source = (source_id or "").lower()
    if source:
        matched = [t for t in lower_terms if t in source]
        if matched:
            if term_weight is not None:
                # Credit the most selective term that matched, rather than
                # summing: a path matching both "cymatix" and "fusion" is
                # authoritative because of "fusion".
                return 2.0 * max(term_weight(t) for t in matched)
            return 2.0
    return 0.0


def _ordered_hits(handle, ids: List[str]) -> List[Tuple[str, float]]:
    """``(gene_id, score)`` of the ids present in a ``NativeTier``, in the
    tier's own order (the order the materialized path inserts them)."""
    found = {}
    for gid, hit in zip(ids, handle.lookup(ids)):
        if hit is not None:
            found[hit[0]] = (gid, hit[1])
    return [found[i] for i in sorted(found)]


def _shortlist_ids(rows) -> set:
    """gene_id set of the BM25 shortlist rows (FTS5 rows or Tantivy dicts)."""
    return {r["gene_id"] for r in rows}


# Tiers query_docs records for a document AFTER authority and BEFORE the
# access-rate tiebreaker, in pipeline order. _insert_scoped_contribs uses it
# to put late-computed authority / access_rate entries where the unscoped
# pipeline would have written them, so per-document key order (which breaks
# ties in the legibility "fired=" list) is unchanged.
_TIERS_BETWEEN_AUTHORITY_AND_ACCESS = ("harmonic", "sr", "entity_graph", "party_attr")


def _insert_scoped_contribs(
    contribs: Dict[str, float],
    authority: Optional[float],
    access_rate: Optional[float],
) -> Dict[str, float]:
    """Return *contribs* with authority / access_rate in pipeline position.

    ``None`` leaves that key out, as the pipeline does for a zero boost.
    """
    head = {k: v for k, v in contribs.items()
            if k not in _TIERS_BETWEEN_AUTHORITY_AND_ACCESS}
    if authority is not None:
        head["authority"] = authority
    for k, v in contribs.items():
        if k in _TIERS_BETWEEN_AUTHORITY_AND_ACCESS:
            head[k] = v
    if access_rate is not None:
        head["access_rate"] = access_rate
    return head


def _authority_row_boost(
    source_id: Optional[str],
    raw_promoter: Optional[str],
    raw_epigenetics: Optional[str],
    lower_terms: List[str],
    now: float,
    recency_window: float,
    term_weight: Optional[Callable[[str], float]] = None,
) -> float:
    """Authority boost for one candidate: the Python reference (#552).

    The native kernel (``cymatix_context.native.authority_boosts``) must
    match this exactly on every row it decides. Three additive signals:

      1. Source authority (+2.0): a query term occurs in the source path.
         With ``term_weight`` (authority_path_selectivity on), +2.0 times
         the weight of the most selective matched term instead.
      2. Domain primacy (+1.5): a query term equals a top-3 tags domain.
      3. Creation recency (+0.5): created within ``recency_window`` seconds.

    Malformed promoter/epigenetics JSON adds nothing for that signal.
    """
    boost = 0.0
    boost += _source_boost(source_id, lower_terms, term_weight)

    # Perf (perf/fusion-pool): a pydantic parse per candidate is the
    # dominant post-tier cost on 100k+ pools; see _primary_domain_hit.
    try:
        if raw_promoter and _primary_domain_hit(raw_promoter, lower_terms):
            boost += 1.5
    except Exception:
        pass

    # Read created_at straight from the serialized JSON (same float the
    # model would parse); fall back to the model parse when the key is not
    # found in the expected form.
    try:
        if raw_epigenetics:
            created_at = _created_at_fast(raw_epigenetics)
            if created_at is None:
                created_at = parse_epigenetics(raw_epigenetics).created_at
            if created_at > 0:
                age = now - created_at
                if 0 < age < recency_window:
                    boost += 0.5
    except Exception:
        pass

    return boost


def _authority_head_boost(
    source_id: Optional[str],
    promoter_head,
    epi_head,
    lower_terms: List[str],
    now: float,
    recency_window: float,
    term_weight: Optional[Callable[[str], float]] = None,
) -> Optional[float]:
    """Authority boost from the indexed heads, or None to use the full row.

    The heads are the short prefixes of ``promoter`` and ``epigenetics``
    that ``storage.ddl`` indexes (``AUTHORITY_*_HEAD_SQL``). Returns the
    value ``_authority_row_boost`` gives for the full row whenever both
    fast paths settle on the heads, and None otherwise (the model parse is
    needed, the head was cut short, or a value is not str). An empty head
    means the full value was empty too, which adds nothing, as in the
    reference. ``source_id`` is the full value; the index reports any
    non-text source as a placeholder blob, which also yields None here.
    """
    if source_id is not None and not isinstance(source_id, str):
        return None
    try:
        dom = _domain_hit_fast(promoter_head, lower_terms) if promoter_head else False
        created = _created_at_fast(epi_head) if epi_head else 0.0
    except Exception:
        return None
    if dom is None or created is None:
        return None
    boost = 0.0
    boost += _source_boost(source_id, lower_terms, term_weight)
    if dom:
        boost += 1.5
    if created > 0:
        age = now - created
        if 0 < age < recency_window:
            boost += 0.5
    return boost


def _iter_in_batches(items, batch_size: int = _IN_BATCH_SIZE):
    """Yield (placeholder_string, batch_list) pairs for an IN-clause query.

    Used by call sites that build `WHERE col IN (?, ?, ...)` from a
    caller-determined candidate set. Splits the set into chunks small enough
    that the placeholder count stays under SQLite's
    `SQLITE_LIMIT_VARIABLE_NUMBER` cap on every supported build.

    Example::

        rows = []
        for ph, batch in _iter_in_batches(ids):
            rows.extend(cur.execute(
                f"SELECT * FROM t WHERE id IN ({ph})", batch,
            ).fetchall())
    """
    items = list(items)
    for i in range(0, len(items), batch_size):
        batch = items[i:i + batch_size]
        yield ",".join("?" * len(batch)), batch


# Fallback when the connection cannot report its bind-parameter cap
# (Python < 3.11 lacks ``Connection.getlimit``). 999 is SQLite's historical
# compile default and the most conservative value any supported build uses.
_SQLITE_VARIABLE_LIMIT_FALLBACK = 999


def _sqlite_variable_limit(conn) -> int:
    """Return SQLITE_LIMIT_VARIABLE_NUMBER for ``conn`` (fallback 999).

    Probed rather than assumed because the cap varies by build (999 on the
    historical default, 32,766 on the CPython 3.14 Windows wheel — #431).
    Callers that would bind more placeholders than this in a single
    statement must batch or skip; otherwise SQLite raises
    ``OperationalError: too many SQL variables``.
    """
    getlimit = getattr(conn, "getlimit", None)
    if getlimit is None:
        return _SQLITE_VARIABLE_LIMIT_FALLBACK
    try:
        limit = int(getlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER))
    except Exception:
        log.warning(
            "SQLITE_LIMIT_VARIABLE_NUMBER probe failed; assuming %d",
            _SQLITE_VARIABLE_LIMIT_FALLBACK, exc_info=True,
        )
        return _SQLITE_VARIABLE_LIMIT_FALLBACK
    return limit if limit > 0 else _SQLITE_VARIABLE_LIMIT_FALLBACK


# Issue #341: chars of a document handed to the cross-encoder. The
# tokenizer re-truncates at 256 tokens anyway (rerank_backend._MAX_LENGTH),
# so this only bounds the string-slicing / tokenizer input cost — it is not
# the semantic truncation point.
_RERANK_TEXT_MAX = 2000

# ``[retrieval] rerank_model`` value that selects the model-free coverage
# scorer (retrieval/coverage_rerank.py) instead of a cross-encoder.
COVERAGE_RERANK_MODEL = "coverage"


def _rerank_doc_text(doc) -> str:
    """The text the cross-encoder scores for ``doc``.

    Issue #341 sanctioned pair-text variation (829k A/B receipts,
    2026-08-06): the 829k run landed under the recall bar, so the primary
    form mirrors ``DeBERTaRibosome.re_rank``'s pair text exactly --
    ``f"{summary} [{domains}]"`` -- instead of scoring raw ``content``, so
    the pre-cap cross-encoder judges the same shape of text the ribosome's
    own re-rank does.

    Falls back to the OLD content-based form when ``doc.promoter`` is None
    or its summary is empty: the summary+domains form assumes a summary
    exists, and an empty one would otherwise score a garbage " []" pair
    against every other candidate's real text.
    """
    promoter = doc.promoter
    if promoter is not None and promoter.summary:
        domains = ", ".join(promoter.domains)
        text = f"{promoter.summary} [{domains}]" if domains else promoter.summary
        return text[:_RERANK_TEXT_MAX]
    return (doc.content or (promoter.summary if promoter else "") or "")[
        :_RERANK_TEXT_MAX
    ]


def _signals_to_update(row: sqlite3.Row):
    """The document's stored signals, or None if it has none to update.

    Unreadable ones are left as they are: queries read such a document with
    defaults, and one bad row must not fail the whole answer.
    """
    if not row["epigenetics"]:
        return None
    try:
        return parse_epigenetics(row["epigenetics"], use_cache=False)
    except ValueError:
        log.warning("Unreadable signals of document %s were not updated", row["gene_id"])
        return None


class KnowledgeStore:
    """SQLite-backed document storage with tags-tag retrieval."""

    # Published by every query. Each is global on read and also recorded
    # per thread on write; pipeline readers use own_last() to get the value
    # their own query published (see request_scoped.py).
    last_query_scores = LastQueryValue()
    last_tier_contributions = LastQueryValue()
    last_signal_timings = LastQueryValue()
    last_pool_total = LastQueryValue()

    def __init__(
        self,
        path: str,
        synonym_map: Optional[Dict[str, List[str]]] = None,
        # Issue #207 item 5: structural deny-list extensibility. Extra regex
        # fragments ORed onto DENY_PATTERNS, and an on/off switch for the
        # LOCALE_DENY_PATTERN non-English demotion. Defaults reproduce the
        # prior hardwired behavior byte-for-byte.
        deny_list_extra: Optional[List[str]] = None,
        locale_demotion_enabled: bool = True,
        entity_graph: bool = False,
        # Scheduling knob for bulk builders (2026-08-30 enronqa_padded
        # ingest-decay receipt): False skips per-insert COVER-edge
        # formation (auto_link_by_entity — 89.5% of writer wall time at
        # 289k genes, O(hub-posting) per insert) while still writing
        # entity_graph rows. gene_relations relation=5 edges are the only
        # content affected; they are default-inert at query time (W2.1
        # cover-walk kill) and already order-nondeterministic under
        # parallel ingest (ingest_equivalence_enronqa.json).
        entity_autolink: bool = True,
        # Posting-count hub cutoff for ingest-time entity auto-linking
        # ([ingestion] entity_autolink_hub_cutoff). > 0 drops entities with
        # more postings than this from the COVER-edge probe set — bounds the
        # O(hub-posting-list) per-insert sweep (enronqa_padded 2026-08-30:
        # 89.5% of writer wall time). 0 = legacy behavior. Composition with
        # entity_autolink: off > cutoff > legacy.
        entity_autolink_hub_cutoff: int = 0,
        # Lean bench beds (opt-in): a (kind, tag) already indexed for an
        # earlier chunk of the same source_id is not re-written to
        # promoter_index; the file's first chunk is the representative.
        # False (default) = legacy, byte-identical writes.
        file_tags: bool = False,
        sr_enabled: bool = False,
        sr_gamma: float = 0.85,
        sr_k_steps: int = 4,
        sr_weight: float = 1.5,
        sr_cap: float = 3.0,
        seeded_edges_enabled: bool = False,
        filename_anchor_enabled: bool = False,
        filename_anchor_weight: float = 4.0,
        bm25_shortlist_enabled: bool = False,
        bm25_shortlist_size: int = 50,
        bm25_prefilter_enabled: bool = False,
        bm25_prefilter_size: int = 200,
        fts5_candidate_depth: int = 0,
        entity_graph_retrieval_enabled: bool = False,
        # rrf_k harmonized with RetrievalConfig.rrf_k (60 → 20, 2026-08-28
        # wave-1 graduation — see config.py for the receipt trail); the
        # layer-defaults guard in tests/test_retrieval_invariance.py pins
        # the equality.
        rrf_k: int = 20,
        # Issue #260 (2026-07-12): rank/confidence-gated RRF. Default-inert —
        # rrf_gate_enabled=False makes the per-store Fuser byte-identical to
        # today. When enabled, a recall arm contributes RRF mass only for its
        # top-M ranks (rrf_gate_top_m) and/or entries whose raw score clears
        # rrf_gate_min_score. Fanned to the solo Genome AND every per-shard
        # Genome via open_read_source, same as the other retrieval knobs.
        rrf_gate_enabled: bool = False,
        rrf_gate_top_m: int = 0,
        rrf_gate_min_score: float = 0.0,
        # Issue #255 (PR-2, 2026-07-10): post-fusion rerank combinator.
        # Default "additive" (a combinator name, not the removed fusion mode) reproduces the shipped
        # fused + rerank_additive finalization byte-for-byte; the alternatives
        # (fused_tier / eps_band / off) are bench-gated. See
        # docs/research/2026-07-09-scoring-combinator-exploration.md.
        rerank_combinator: str = "additive",
        rerank_band_delta: float = 0.05,   # eps_band relative tie width δ
        rerank_tier_weight: float = 1.0,   # fused_tier per-class rank multiplier
        fts5_weight: float = 3.0,
        tag_exact_weight: float = 3.0,
        tag_prefix_weight: float = 1.5,
        # #552: overlap the Tier-2/3 fetches with Tier 1 on worker readers.
        # None = env CYMATIX_TIER_SQL_OVERLAP (default on). Output-identical.
        tier_sql_overlap: Optional[bool] = None,
        # Issue #327: Tier-1 tag-IDF discipline (default off — flat legacy
        # scoring). See RetrievalConfig.tag_idf_enabled for the receipt.
        tag_idf_enabled: bool = False,
        # #327 iteration 2: exclude tags with df > cap×N from Tier-1
        # entirely (membership relief). 0.0 = off.
        tag_df_cap: float = 0.0,
        lex_anchor_weight: float = 1.5,
        harmonic_weight: float = 1.0,
        entity_graph_weight: float = 0.5,
        # Sharded-retrieval router knobs (#222/#223): read by ShardRouter;
        # accepted here so the fanned genome_kwargs don't raise (a solo
        # Genome ignores them — they only bind on the cross-shard merge path).
        shard_fetch_multiplier: float = 2.0,
        shard_fetch_scale_with_shards: bool = False,
        coact_reserved_slots: int = 0,
        coact_link_boost: float = 0.5,
        # #264: doc-type boost mode. Read by ShardRouter on the cross-shard
        # merge; accepted here so the fanned genome_kwargs don't raise (a
        # solo / per-shard Genome ignores it — the boost only binds on the
        # cross-shard merge path).
        doc_type_boost_mode: str = "additive",
        authority_path_selectivity: bool = False,
        # ── Issue #341: query-time cross-encoder rerank (default-OFF) ──
        # Pre-cap rerank seam. With rerank_enabled=False (and no per-query
        # override) every retrieval path below is byte-identical to the
        # pre-#341 store — the invariance suites are the receipt.
        # ``rerank_depth`` is the candidate count fed to the cross-encoder
        # BEFORE the max_genes cut; the cut itself is unchanged, so the
        # returned document COUNT never depends on this knob (only which
        # documents fill those slots).
        rerank_enabled: bool = False,
        rerank_depth: int = 50,
        rerank_model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2",
        # Opt-in depth cascade (retrieval/xenc_cascade.py); () = off.
        rerank_cascade_depths: Tuple[int, ...] = (),
        rerank_cascade_tau: float = 3.6,
        rerank_pair_text: str = "summary",
        filing_scope_enabled: bool = False,
        long_query_fts5_min_terms: int = 10,
        long_query_fts5_fallback: bool = False,
        # #620: extra weight for a long query's title line (0 = off); see
        # retrieval/query_title.py. Config ships it on; a bare store does not.
        query_title_weight: float = 0.0,
        query_title_min_terms: int = 24,
        # (exact, stem, meta) field boosts for v2 Tantivy sidecars; v1 ignores them.
        tantivy_boosts: Tuple[float, float, float] = (1.0, 0.35, 0.5),
        # DI seam: a (query, texts) -> scores callable. None (the default)
        # lazy-imports backends.rerank_backend.score_pairs on first use, so
        # torch/transformers never enter the import graph of a store that
        # isn't reranking. Tests inject a deterministic fake here.
        # Issue #372: writer-connection PRAGMA synchronous. SQLite's default
        # is FULL (every commit fsyncs); under WAL, NORMAL only fsyncs on
        # checkpoint — worst case on OS crash is losing the last commit, not
        # corruption. In-repo precedent: scripts/backfill_filename_domains.py.
        synchronous: str = "NORMAL",
        rerank_scorer: Optional[Callable[[str, List[str]], List[float]]] = None,
        main_conn: Optional[sqlite3.Connection] = None,
        shard_name: str = "main",
        read_only: bool = False,
        # RAM-aware SQLite pragmas (PRD 2026-05-30). None -> resolve a
        # single-DB budget here; ShardRouter passes a shard-count-aware plan.
        mem_plan: Optional[SqliteMemPlan] = None,
        # #431: opt-in full-pool harmonic staging above SQLite's bind cap.
        harmonic_batching_enabled: bool = False,
        # perf: build idx_genes_id_chromatin in a background thread after a
        # writable open of a large store ([genome] cover_index_autobuild).
        cover_index_autobuild: bool = True,
    ):
        self.path = path
        self.read_only = read_only
        self._cover_index_autobuild = cover_index_autobuild
        self._cover_index_builder = None
        # Set only inside storage.bulk.deferred_secondary_indexes(): upserts
        # then use delete paths that need no deferred (dropped) index.
        self._bulk_deferred_indexes = False
        self._mem_plan = mem_plan
        self.synonym_map = synonym_map or {}
        self._replication_mgr = None  # Set by set_replication_manager()
        # #207 item 5: deny-list extensibility. Compiled once at construction
        # (extra patterns / locale toggle don't change over a store's life).
        self._deny_list_extra = list(deny_list_extra or [])
        self._locale_demotion_enabled = locale_demotion_enabled
        self._deny_re = build_deny_regex(
            extra_patterns=self._deny_list_extra,
            locale_demotion_enabled=self._locale_demotion_enabled,
        )
        self._entity_graph_enabled = entity_graph
        self._entity_autolink_enabled = bool(entity_autolink)
        self._entity_autolink_hub_cutoff = int(entity_autolink_hub_cutoff)
        self._file_tags = bool(file_tags)
        self._ft_source: Optional[str] = None
        self._ft_seen: set = set()
        # Tier 5b: entity graph retrieval boost (Step 3C, 2026-05-08).
        # Separate from _entity_graph_enabled (write-side) — this controls
        # whether entity_graph rows are consulted during query_genes().
        self._entity_graph_retrieval_enabled: bool = bool(entity_graph_retrieval_enabled)
        # Tier 5.5 Successor Representation (Sprint 2, Stachenfeld 2017).
        self._sr_enabled = sr_enabled
        self._sr_gamma = sr_gamma
        self._sr_k_steps = sr_k_steps
        self._sr_weight = sr_weight
        self._sr_cap = sr_cap
        # Sprint 4 — Hebbian seeded-edge evidence accumulation.
        self._seeded_edges_enabled = seeded_edges_enabled
        # Tier 0.5 filename-anchor (2026-04-15 Dewey-pivot spike).
        self._filename_anchor_enabled = filename_anchor_enabled
        self._filename_anchor_weight = filename_anchor_weight
        self._bm25_shortlist_enabled = bool(bm25_shortlist_enabled)
        self._bm25_shortlist_size = int(bm25_shortlist_size) if bm25_shortlist_size else 50
        self._bm25_prefilter_enabled = bool(bm25_prefilter_enabled)
        self._bm25_prefilter_size = int(bm25_prefilter_size)
        # A4 / #205: Tier-3 FTS content fetch depth override (0 = auto = limit*2).
        self._fts5_candidate_depth = int(fts5_candidate_depth) if fts5_candidate_depth else 0
        # #327: scale the source-authority boost by matching-term selectivity.
        self._authority_path_selectivity = bool(authority_path_selectivity)
        # Stage 3 (2026-05-08): every recall tier ranks its output through
        # the Fuser and the final sort uses fused scores (spec
        # docs/specs/2026-05-08-stage-3-rrf-fusion.md). The additive
        # accumulator mode was removed in #593 PR F. _fusion_mode stays as
        # the score-scale label downstream gates read (pipeline/tier_logic.py);
        # the sharded adapter labels its BM25-scale merge "additive".
        self._fusion_mode: str = "rrf"
        self._rrf_k: int = int(rrf_k)
        # Issue #260: rank/confidence-gated RRF. Validate now so a bad
        # rrf_gate_top_m in cymatix.toml fails fast at construction, mirroring the
        # rerank_combinator guard. gate_min_score accepts any
        # float (a negative floor is legitimate for negated-bm25 arms), so it is
        # only coerced. enabled=False keeps the store byte-identical regardless
        # of the two thresholds — see _rrf_gate_params().
        self._rrf_gate_enabled: bool = bool(rrf_gate_enabled)
        if int(rrf_gate_top_m) < 0:
            raise ValueError(
                f"rrf_gate_top_m must be >= 0 (0 = ungated), got {rrf_gate_top_m!r}"
            )
        self._rrf_gate_top_m: int = int(rrf_gate_top_m)
        self._rrf_gate_min_score: float = float(rrf_gate_min_score)
        # Issue #255 (PR-2): validate the rerank combinator now so a typo in
        # cymatix.toml fails fast at construction. Single source of truth: VALID_COMBINATORS
        # (retrieval/rerank_combinators.py) — was a duplicated literal tuple
        # until the W2.2 eps_band_coverage addition exposed the drift.
        from .retrieval.rerank_combinators import VALID_COMBINATORS as _VALID_COMB
        if rerank_combinator not in _VALID_COMB:
            raise ValueError(
                "rerank_combinator must be one of "
                + "|".join(repr(c) for c in _VALID_COMB)
                + f", got {rerank_combinator!r}"
            )
        self._rerank_combinator: str = rerank_combinator
        self._rerank_band_delta: float = float(rerank_band_delta)
        self._rerank_tier_weight: float = float(rerank_tier_weight)
        self._fts5_weight: float = float(fts5_weight)
        self._tag_exact_weight: float = float(tag_exact_weight)
        self._tag_idf_enabled: bool = bool(tag_idf_enabled)
        self._tag_df_cap: float = float(tag_df_cap)
        self._tag_prefix_weight: float = float(tag_prefix_weight)
        self._tier_sql_overlap: bool = (
            _tier_sql_overlap_from_env() if tier_sql_overlap is None
            else bool(tier_sql_overlap)
        )
        self._tier_pool = None
        self._tier_pool_lock = threading.Lock()
        self._lex_anchor_weight: float = float(lex_anchor_weight)
        self._harmonic_weight: float = float(harmonic_weight)
        self._harmonic_batching_enabled: bool = bool(harmonic_batching_enabled)
        # #431: once-per-store guard for the Tier 5 bind-limit warning so a
        # large bed logs the skipped harmonic query once, not per retrieval.
        self._harmonic_limit_warned: bool = False
        self._entity_graph_weight: float = float(entity_graph_weight)
        # Issue #341: pre-cap cross-encoder rerank (see ctor params).
        self._rerank_enabled: bool = bool(rerank_enabled)
        self._rerank_depth: int = int(rerank_depth)
        self._rerank_model: str = str(rerank_model)
        self._rerank_cascade_depths: Tuple[int, ...] = tuple(int(d) for d in rerank_cascade_depths)
        self._rerank_cascade_tau: float = float(rerank_cascade_tau)
        self._rerank_pair_text: str = str(rerank_pair_text)
        self._filing_scope_enabled: bool = bool(filing_scope_enabled)
        self._long_query_fts5_min_terms: int = int(long_query_fts5_min_terms)
        self._long_query_fts5_fallback: bool = bool(long_query_fts5_fallback)
        self._query_title_weight: float = float(query_title_weight)
        self._query_title_min_terms: int = int(query_title_min_terms)
        self._tantivy_boosts: Tuple[float, float, float] = tuple(float(b) for b in tantivy_boosts)
        self._rerank_scorer: Optional[Callable[[str, List[str]], List[float]]] = (
            rerank_scorer
        )
        # Phase 2 claims layer (2026-04-19). Optional hook — when a main.db
        # connection is supplied, upsert_gene emits literal claims into it
        # after each ingest. None = no auto-hook, preserving legacy behavior.
        self._main_conn = main_conn
        self._shard_name = shard_name

        # First-run UX (v0.7.0 QA): a fresh clone/worktree has no
        # genomes/main/ directory, and sqlite3 cannot create a database
        # file inside a missing directory — it raises "unable to open
        # database file" and the backend dies at import time. Create the
        # parent chain for plain file paths (":memory:" and URI forms
        # excluded). connect() below still surfaces any real error.
        _path_str = str(self.path)
        if _path_str not in ("", ":memory:") and not _path_str.startswith("file:"):
            try:
                os.makedirs(
                    os.path.dirname(os.path.abspath(_path_str)) or ".",
                    exist_ok=True,
                )
            except OSError:
                log.debug("genome parent mkdir failed", exc_info=True)

        # Checkpoint WAL BEFORE opening our long-lived connection
        # so we see the latest state from any external writers.
        # Speculative pre-open optimisation — the subsequent connect() will
        # still succeed if this fails, so we log at debug level but keep the
        # exc_info so diagnostic scrapes can see why it failed.
        try:
            _tmp = sqlite3.connect(self.path)
            _tmp.execute("PRAGMA wal_checkpoint(TRUNCATE)")
            _tmp.close()
        except Exception:
            log.debug("WAL pre-open checkpoint failed", exc_info=True)

        # Issue #372: default NORMAL — under WAL a per-commit fsync (FULL,
        # SQLite's own default) is not needed for corruption-safety, and
        # ingest currently commits per strand. Invalid values fall back
        # loudly to NORMAL rather than silently to SQLite's FULL.
        _sync = str(synchronous or "NORMAL").upper()
        if _sync not in {"OFF", "NORMAL", "FULL", "EXTRA"}:
            log.warning(
                "[genome] synchronous=%r is not a valid SQLite level "
                "(OFF|NORMAL|FULL|EXTRA) — falling back to NORMAL", synchronous
            )
            _sync = "NORMAL"
        self._synchronous = _sync
        # RAM-aware SQLite budget (PRD 2026-05-30: dynamic-ram-scaling). The
        # plan scales the per-connection page cache + mmap to the host and
        # shard count; ShardRouter threads a shard-count-aware plan, standalone
        # KnowledgeStores resolve a single-DB budget. The `conservative`
        # profile reproduces v0.6.1 exactly (mmap off, 2/4 MB caches) — the
        # fan-out commit guard, now opt-in rather than the unconditional default.
        # Resolved once here and reused by every writer reopen: the auto
        # profiles read live available RAM, so re-resolving after vacuum()
        # could hand the writer a different budget mid-run.
        self._sqlite_plan = (
            self._mem_plan if self._mem_plan is not None else sqlite_memory_budget(1)
        )
        self.conn = self._open_writer_conn()
        self._upsert_count = 0  # WAL checkpoint cadence counter
        # Bug bash 2026-07-18: the write connection is shared across threads
        # (check_same_thread=False). Serialize multi-statement upsert
        # transactions so a concurrent caller's commit can never publish
        # another request's half-written gene. RLock so a locked caller can
        # re-enter upsert paths without deadlocking.
        # Issue #505: a :memory: store's connection serializes every call on
        # its own RLock; adopt that lock so writers and readers share one.
        self._write_lock = getattr(self.conn, "serial_lock", None) or threading.RLock()
        # Issue #372: document-scoped transaction state. _defer_depth > 0
        # means a deferred_commits() scope is open on the thread that holds
        # _write_lock — write units then run as SAVEPOINTs and the single
        # durable commit (one fsync) happens at scope exit. All three fields
        # are only mutated with _write_lock held.
        self._defer_depth = 0
        self._savepoint_seq = 0
        self._pending_checkpoint: Optional[str] = None
        self.last_query_scores: Dict[str, float] = {}  # Retrieval scores from last query
        self._last_query_scores_lock = threading.Lock()
        # Issue #255 (PR-2) debug hooks: the eligible-restricted pre-combination
        # maps from the last RRF query, set under _last_query_scores_lock. Lets
        # the ab_rerank_combinator desk-test recover the exact fused-vs-final
        # inversion signature without re-deriving anything.
        self.last_fused_scores: Dict[str, float] = {}
        self.last_rerank_additive: Dict[str, float] = {}
        # Per-tier score breakdown for the last query: {gene_id: {tier_name: score}}.
        # Populated alongside last_query_scores in query_genes(). Lets the bench /
        # profiler see which retrieval signals fired (and how strongly) for each
        # candidate document — turns the lane graph into a measurable activation matrix.
        # See benchmarks/bench_skill_activation.py and docs/PIPELINE_LANES.md.
        self.last_tier_contributions: Dict[str, Dict[str, float]] = {}
        # Perf slice 1 (W0.2): per-signal wall-time (ms) for the last query,
        # published under _last_query_scores_lock alongside last_query_scores
        # (same last-query contract and the same known cross-request-global
        # caveat — W1.6 scoops all of these into a request-scoped outcome).
        self.last_signal_timings: Dict[str, float] = {}
        # #493: size of the candidate pool reaching Tier 5 on the last query
        # (len(gene_scores) after Tiers 0-4), published under
        # _last_query_scores_lock with last_query_scores. Same per-genome
        # (not per-request) concurrency caveat; the manager snapshots it
        # into the request's window right after retrieval.
        self.last_pool_total: Optional[int] = None
        # Issue #341: the last query's final rank order, published under
        # _last_query_scores_lock on both retrieval paths and in BOTH rerank
        # arms — with rerank off it is the sim/fused order, so an A/B keeps an
        # identical rank basis and the metric can never silently read a stale
        # ordering.
        #
        # Depth: query_docs publishes the POST-CUT list only (max_genes * 2).
        # Ids that ranked below that cut are simply absent, so a gold document
        # outside the cut reads as "not retrieved" rather than "retrieved at
        # rank N" — an unmeasurable, not a zero. (The removed ANN path, #593,
        # published its full union pool instead.)
        self.last_ranked_ids: List[str] = []
        # Issue #341 companion, kept for consumers that snapshot it (the
        # ablation ladder): the ANN path that wrote {"gate_kept", "floor_appended"}
        # was removed in #593, so it is always {} now.
        self.last_rerank_diag: Dict[str, int] = {}
        # Perf slice 1 (W0.3): every COMMIT executed on the writer connection,
        # including raw conn.commit() calls from call sites that bypass
        # _write_lock (Registry, session_delivery, cwola). Counted by the
        # connection class (_open_writer_conn), so no caller has to cooperate
        # and no SQLite callback re-enters Python on a shared connection. Counter
        # is process-cumulative; per-request deltas are computed by the
        # pipeline ring. Approximate under concurrent writers by design.
        self.commit_count: int = 0
        # Memoized corpus size for IDF weighting (refreshed every
        # _CORPUS_SIZE_TTL seconds). Prevents the IDF denominator from
        # collapsing to the scored-candidate count on every query.
        self._corpus_size: int = 0
        self._corpus_size_ts: float = 0.0
        self._init_db()

        # Dedicated read-only connection — WAL allows concurrent readers
        # without blocking the writer. Separate connection = no lock contention.
        # isolation_level=None makes Python's sqlite3 module skip the implicit
        # BEGIN around SELECTs. Without it, the first read pins a WAL snapshot
        # for the lifetime of the process and prevents wal_checkpoint(TRUNCATE)
        # from advancing — which is the dominant cause of WAL bloat.
        # #552 follow-up: readers get a page cache that holds
        # idx_genes_authority when the store has it (hardware.reader_cache_fit).
        self._reader_fit_lock = threading.Lock()
        self._reader_fit_count = 0
        self._reader_fit_size: Optional[int] = None
        if self.path != ":memory:":
            self._reader = sqlite3.connect(
                sqlite_ro_uri(self.path), uri=True,
                check_same_thread=False, timeout=10,
                isolation_level=None,
                cached_statements=READER_CACHED_STATEMENTS,
            )
            self._reader.row_factory = sqlite3.Row
            self._reader.execute("PRAGMA busy_timeout=10000")
            # RAM-aware budget (see writer block). The reader carries the
            # FTS5/dense scan load, so under `conservative` it keeps the
            # historical larger 4 MB cap; under auto/aggressive both connections
            # share the scaled cache figure and the same mmap window.
            self._reader.execute(f"PRAGMA cache_size={self._sqlite_plan.reader_cache_size}")
            self._reader.execute(f"PRAGMA mmap_size={self._sqlite_plan.mmap_size}")
            self._reader.execute("PRAGMA temp_store=MEMORY")
            self._fit_reader_cache(self._reader)
        else:
            self._reader = None
        # Perf slice 2: per-thread reader connections (see read_conn).
        # The creating thread keeps self._reader; other threads get their
        # own mode=ro connection, tracked in a registry for close().
        self._thread_readers = threading.local()
        self._reader_owner_thread = threading.get_ident()
        # Entries whose thread has ended are closed when the next one opens
        # (id(conn) -> weakref to the owning thread).
        self._thread_reader_registry: list = []
        self._thread_reader_owners: Dict[int, Any] = {}
        self._thread_reader_registry_lock = threading.Lock()
        # SPLADE sparse expansion was removed in #593 (last tree with it: tag
        # tombstone/encoders-v0.13.1). New stores no longer create the
        # splade_terms table; an old store's table is left in place and only
        # touched by delete_gene's orphan sweep.

    def _rrf_gate_params(self) -> Tuple[int, float]:
        """Effective (gate_top_m, gate_min_score) for the per-store Fuser (#260).

        Returns the ungated sentinels ``(0, 0.0)`` whenever ``rrf_gate_enabled``
        is False, so a disabled gate is byte-identical to the pre-gate path no
        matter what the two thresholds are set to. When enabled, returns the
        configured values verbatim (either or both may still be a 0 sentinel,
        in which case that sub-lever is individually off).
        """
        if not self._rrf_gate_enabled:
            return (0, 0.0)
        return (self._rrf_gate_top_m, self._rrf_gate_min_score)

    def _init_db(self) -> None:
        from .storage.ddl import fts5_is_external_content, init_db
        self._fts_available = init_db(self.conn)
        self._tag_fastpath_used = 0  # queries that took the tag clean fast path
        self._tag_fastpath_fallbacks = 0  # ... and redid a tier validated (key moved)
        self._tag_snap_rebuilds = 0  # tag clean snapshot rebuilds
        self._tagidx_used = 0  # queries whose tag tiers read the tag index sidecar
        self._cover_index_builder = None
        if not self.read_only:
            from .storage.ddl import maybe_start_cover_index_build
            self._cover_index_builder = maybe_start_cover_index_build(
                self.conn, self.path, self._cover_index_autobuild)
        # Issue #338: which write discipline genes_fts needs. External-content
        # (new stores + migrated stores) has no shadow text of its own, so
        # deletes must re-supply the prior indexed values; legacy contentful
        # stores keep the plain DELETE+INSERT discipline untouched.
        self._fts_external = (
            self._fts_available and fts5_is_external_content(self.conn.cursor())
        )

    def _ensure_registry_schema(self, cur: sqlite3.Cursor) -> None:
        """Delegate to storage.ddl.ensure_registry_schema."""
        from .storage.ddl import ensure_registry_schema
        ensure_registry_schema(cur, self.conn)

    # ── WAL snapshot management ──────────────────────────────────────

    def _refresh_snapshot(self) -> None:
        """Release stale WAL read transaction so next SELECT sees current state.

        In SQLite WAL mode, Python's sqlite3 module starts an implicit
        transaction on SELECT. That transaction pins a snapshot — external
        writers (ingest, thinning scripts) commit to the WAL but this
        connection won't see those changes until the implicit transaction ends.

        Calling commit() ends the implicit transaction. The next SELECT
        will start a new one with the latest WAL state.

        Never waits for another thread's write on a file-backed store: a
        document transaction can hold the lock for minutes, and /health,
        /stats and every query come through here. There is nothing to end in
        that case (the open transaction is the other thread's, which commits
        it), and reads go to autocommit reader connections that already see
        the last commit. A ``:memory:`` store reads on the writer connection
        itself, so it has to wait.
        """
        # W2.3 Phase A: a bare commit on the shared writer can publish
        # ANOTHER thread's half-written transaction (the commit-steal class) —
        # only commit with the write lock, so it lands between complete
        # writer transactions.
        if not self._write_lock.acquire(blocking=self.path == ":memory:"):
            return
        try:
            self.conn.commit()
        except Exception:
            pass  # No active transaction — safe to ignore
        finally:
            self._write_lock.release()

    def mark_verified(
        self,
        gene_ids: List[str],
        ts: float,
        *,
        read_only: bool = False,
    ) -> int:
        """Stage 7: bump ``last_verified_at`` for the listed gene_ids.

        Spec: docs/specs/2026-05-08-stage-7-freshness-gate.md §4 + §5.

        Called from ``freshness.revalidate_and_mark`` after a successful
        mtime-fresh check. ``read_only`` gates the write — under
        ``read_only=True`` this is a no-op so the Stage-1 read_only
        contract holds. Cache updates in ``revalidate_source`` happen
        in-memory and are NOT a DB write, so they remain allowed.

        Returns the number of rows actually updated. Zero is a valid
        return (e.g. caller passed unknown gene_ids); the freshness
        gate uses this method as a hint, not as a correctness check.
        """
        if read_only:
            # No-op under the read_only contract. Stage 7 spec §5
            # requires this to be silent — no warning, no exception.
            return 0
        if not gene_ids:
            return 0
        try:
            # W2.3 Phase A: UPDATE + commit on the shared writer must hold
            # the write lock (unlocked-committer class; see log_health).
            with self._write_lock:
                cur = self.conn.cursor()
                placeholders = ",".join("?" * len(gene_ids))
                cur.execute(
                    f"UPDATE genes SET last_verified_at = ? "
                    f"WHERE gene_id IN ({placeholders})",
                    (float(ts), *gene_ids),
                )
                updated = cur.rowcount or 0
                self.conn.commit()
            return int(updated)
        except Exception:
            log.warning(
                "mark_verified: UPDATE failed for %d gene_ids",
                len(gene_ids),
                exc_info=True,
            )
            return 0

    # ── Persistence ──────────────────────────────────────────────────

    def set_replication_manager(self, mgr) -> None:
        """Attach a ReplicationManager for distributed knowledge store clones."""
        self._replication_mgr = mgr

    def corpus_size(self) -> int:
        """Return the memoized total document count for IDF weighting.

        Refreshed from ``SELECT COUNT(*) FROM genes`` at most once per
        ``_CORPUS_SIZE_TTL`` seconds. Used by the IDF-weighted lexical
        anchor tier so rare-term boosts reflect the *knowledge store* size, not
        the size of the scored-candidate pool.

        This store's own writes (``upsert_doc``, ``delete_gene``, and the
        commit of a ``deferred_commits`` scope) drop the memo, so the count
        is exact after in-process ingest. Without that, ingest -> query ->
        ingest -> query reused the first query's count until the TTL ran
        out, and the IDF tier depended on wall-clock elapsed time (the
        2026-10-07 compaction-recall determinism diff). The TTL now only
        bounds how long other processes' writes go unseen.
        """
        now = clock.now()
        # Check the timestamp, not the value: a legitimately empty knowledge store
        # (count = 0) would otherwise never get cached and every call
        # would re-hit SQLite. _corpus_size_ts is initialized to 0.0 in
        # __init__, so a stale/never-refreshed cache still falls through.
        if self._corpus_size_ts > 0 and (now - self._corpus_size_ts) < _CORPUS_SIZE_TTL:
            return self._corpus_size
        try:
            total = self.read_conn.execute(
                "SELECT COUNT(*) FROM genes"
            ).fetchone()[0]
            self._corpus_size = int(total) if total else 0
            self._corpus_size_ts = now
        except Exception:
            log.warning("corpus_size refresh failed", exc_info=True)
            # Fall back to whatever we have (may be 0 on first failure).
        return self._corpus_size

    def _invalidate_corpus_size(self) -> None:
        """Drop the corpus_size() memo; the next call recounts."""
        self._corpus_size_ts = 0.0

    @property
    def read_conn(self) -> sqlite3.Connection:
        """
        Per-thread read-only connection. In WAL mode, readers and writers
        don't block each other — but only if they use separate connections,
        and (perf slice 2) only if concurrent THREADS do too: two threads
        interleaving large scans on one shared connection livelock on the
        shared page cache + per-step connection mutex, wedging the whole
        server at c=2 (faulthandler-confirmed in co_activation expansion).

        Priority: persistence replica > this thread's reader > write
        connection (:memory: stores, where a second connection would be a
        different database). The init-time ``self._reader`` doubles as the
        creating thread's entry.
        """
        if self._replication_mgr is not None:
            try:
                return self._replication_mgr.get_reader()
            except Exception:
                pass
        if self._reader is not None:
            local = self._thread_readers
            conn = getattr(local, "conn", None)
            if conn is None:
                if threading.get_ident() == self._reader_owner_thread:
                    conn = self._reader
                else:
                    conn = self._open_reader_conn()
                    self._register_thread_reader(conn)
                local.conn = conn
            return conn
        return self.conn

    def _register_thread_reader(self, conn: sqlite3.Connection) -> None:
        """Track this thread's reader and close those of ended threads.

        Nothing else can use a dead thread's reader, but the registry kept it
        open, so callers on short-lived threads leaked one connection (and its
        file handles and page cache) per thread.
        """
        stale = []
        with self._thread_reader_registry_lock:
            keep = []
            for c in self._thread_reader_registry:
                ref = self._thread_reader_owners.get(id(c))
                owner = ref() if ref is not None else None
                if owner is not None and owner.is_alive():
                    keep.append(c)
                else:
                    self._thread_reader_owners.pop(id(c), None)
                    stale.append(c)
            keep.append(conn)
            self._thread_reader_owners[id(conn)] = weakref.ref(threading.current_thread())
            self._thread_reader_registry[:] = keep
        for c in stale:
            try:
                c.close()
            except sqlite3.Error:
                log.warning("closing an ended thread's reader failed", exc_info=True)

    def _open_writer_conn(self) -> sqlite3.Connection:
        """The long-lived writer connection with every boot-path PRAGMA.

        Boot, vacuum() and the refresh() fallback all open through here, so a
        reopen cannot silently drop synchronous / cache_size / mmap_size back
        to SQLite's defaults (tech-debt audit 2026-10-22, finding 9), or
        stop ``commit_count``.
        """
        if self.path == ":memory:":
            # Issue #505: reads share this one connection (see read_conn), so
            # every call into it is serialized on the store's write lock.
            conn = sqlite3.connect(
                self.path, check_same_thread=False, timeout=30,
                factory=SerializedConnection,
            )
            _store_lock = getattr(self, "_write_lock", None)
            if _store_lock is not None:
                conn.serial_lock = _store_lock
        else:
            conn = sqlite3.connect(
                self.path, check_same_thread=False, timeout=30,
                factory=CommitCountingConnection,
            )
        conn.on_commit = self._note_commit
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(f"PRAGMA busy_timeout={WRITER_BUSY_MS}")  # retry on lock
        conn.execute(f"PRAGMA synchronous={self._synchronous}")
        # Cap WAL file size — without this, SQLite resets (zero-fills) the
        # WAL on truncate but keeps the high-water-mark size on disk.
        conn.execute("PRAGMA journal_size_limit=67108864")  # 64 MB
        conn.execute(f"PRAGMA cache_size={self._sqlite_plan.writer_cache_size}")
        conn.execute(f"PRAGMA mmap_size={self._sqlite_plan.mmap_size}")
        return conn

    def _open_reader_conn(self) -> sqlite3.Connection:
        """One mode=ro autocommit connection, pragmas mirroring _reader."""
        conn = sqlite3.connect(
            sqlite_ro_uri(self.path), uri=True,
            check_same_thread=False, timeout=10,
            isolation_level=None,
            cached_statements=READER_CACHED_STATEMENTS,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        _plan = self._mem_plan if self._mem_plan is not None else sqlite_memory_budget(1)
        conn.execute(f"PRAGMA cache_size={_plan.reader_cache_size}")
        conn.execute(f"PRAGMA mmap_size={_plan.mmap_size}")
        conn.execute("PRAGMA temp_store=MEMORY")
        self._fit_reader_cache(conn)
        return conn

    def _fit_reader_cache(self, conn: sqlite3.Connection) -> None:
        """Enlarge a reader's page cache to hold idx_genes_authority.

        No-op unless the index exists and ``hardware.reader_cache_fit``
        grants a size (env switch, memory profile, RAM budget). Readers
        opened before an autobuild finishes keep their cache until reopened.
        Never raises: a failed probe leaves the plan's cache in place.
        """
        from .hardware import reader_cache_fit
        from .storage.ddl import GENES_AUTHORITY_INDEX

        try:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (GENES_AUTHORITY_INDEX,),
            ).fetchone() is None:
                return
            rows = conn.execute("SELECT MAX(rowid) FROM genes").fetchone()[0] or 0
            base = conn.execute("PRAGMA cache_size").fetchone()[0]
            with self._reader_fit_lock:
                size = reader_cache_fit(base, rows, self._reader_fit_count)
                if size is None:
                    return
                conn.execute(f"PRAGMA cache_size={size}")
                self._reader_fit_count += 1
                self._reader_fit_size = size
            if self._reader_fit_count == 1:
                log.info(
                    "reader page cache sized to hold %s: cache_size=%d (base %d, "
                    "%d rows); disable with %s=0",
                    GENES_AUTHORITY_INDEX, size, base, rows, "CYMATIX_SQLITE_READER_CACHE_FIT",
                )
        except sqlite3.Error:
            log.warning("reader cache fit skipped", exc_info=True)

    def reader_cache_status(self) -> Dict[str, Any]:
        """What the reader cache fit did, for /admin/config-dump and receipts."""
        from .hardware import READER_CACHE_FIT_ENV

        env = os.environ.get(READER_CACHE_FIT_ENV, "").strip().lower()
        return {
            "fit_enabled": env not in ("0", "false", "off", "no"),
            "fitted_readers": self._reader_fit_count,
            "fitted_cache_size": self._reader_fit_size,
            "plan_reader_cache_size": self._sqlite_plan.reader_cache_size,
        }

    @contextmanager
    def _harmonic_candidate_rows(self, cur, candidate_ids, *, batched=False):
        """Stream links whose two endpoints belong to the full candidate pool.

        Below the bind cap, preserve the existing SQL. The opt-in large-pool
        path inserts IDs one parameter at a time into a connection-local TEMP
        table, joins it to gene_id_a and filters gene_id_b by pool
        membership while streaming. Links crossing insertion batches remain
        eligible.

        A savepoint rolls back all staging on success or failure without
        committing callers' pending work. TEMP writes work on mode=ro readers.
        Normal readers are per-thread; shared writer/replica handles use their
        existing locks so savepoint lifetimes cannot interleave.
        """
        if not batched:
            # Bind the pool once and filter the b endpoint in Python.
            # ``a IN (P) AND b IN (P)`` makes SQLite probe the (a, b) key
            # for every pair in P x P (12k pool ~ 13 s). ORDER BY a, b
            # reproduces the order that nested-loop plan emitted.
            cid_ph = ",".join("?" * len(candidate_ids))
            members = frozenset(candidate_ids)
            rows = cur.execute(
                f"SELECT gene_id_a, gene_id_b, weight FROM harmonic_links "
                f"WHERE gene_id_a IN ({cid_ph}) ORDER BY gene_id_a, gene_id_b",
                tuple(candidate_ids),
            )
            yield (r for r in rows if r["gene_id_b"] in members)
            return

        conn = cur.connection
        if conn is self.conn:
            lock = self._write_lock
        elif self._replication_mgr is not None:
            lock = self._replication_mgr._reader_lock
        else:
            lock = nullcontext()
        # Internal UUID names cannot collide with caller TEMP tables and
        # contain only identifier-safe characters, never candidate content.
        name = "_harmonic_candidates_" + uuid.uuid4().hex
        with lock:
            staging = conn.cursor()
            try:
                staging.execute(f"SAVEPOINT {name}")
                try:
                    staging.execute(
                        f"CREATE TEMP TABLE {name} "
                        "(doc_id TEXT PRIMARY KEY) WITHOUT ROWID"
                    )
                    staging.executemany(
                        f"INSERT INTO temp.{name} (doc_id) VALUES (?)",
                        ((doc_id,) for doc_id in candidate_ids),
                    )
                    # Drive the pool on gene_id_a only and filter gene_id_b
                    # in Python, as the unbatched path does: ``b IN (pool)``
                    # in SQL is planned as an (a, b) key probe for every
                    # pair in P x P (171k pool ~ 15 min per query). CROSS
                    # JOIN keeps the pool as the outer loop.
                    members = frozenset(candidate_ids)
                    rows = staging.execute(
                        "SELECT h.gene_id_a, h.gene_id_b, h.weight "
                        f"FROM temp.{name} AS p CROSS JOIN harmonic_links AS h "
                        "ON h.gene_id_a = p.doc_id "
                        "ORDER BY h.gene_id_a, h.gene_id_b"
                    )
                    yield (r for r in rows if r["gene_id_b"] in members)
                finally:
                    # Finalize a partially consumed SELECT before undoing its
                    # TEMP schema. Rollback also removes partially inserted IDs.
                    staging.close()
                    try:
                        conn.execute(f"ROLLBACK TO {name}")
                    finally:
                        conn.execute(f"RELEASE {name}")
            finally:
                staging.close()

    # ── Document ID (content-addressable) ───────────────────────────────

    @staticmethod
    def make_gene_id(content: str) -> str:
        return hashlib.sha256(content.encode("utf-8")).hexdigest()[:16]

    # ── Upsert ──────────────────────────────────────────────────────

    @contextmanager
    def deferred_commits(self):
        """Document-scoped write transaction (issue #372).

        Holds ``_write_lock`` for the whole scope and folds every write
        unit executed inside — strand upserts, tier demotions, the parent
        doc, relation/symbol batches — into ONE durable commit at scope
        exit: one fsync per document instead of one per strand (a 10-chunk
        file used to pay 12-22).

        Crash semantics: on any exception the WHOLE document rolls back.
        Partial-document rollback is acceptable and preferable to the
        partial-strand states per-strand commits leave behind (e.g. a
        committed gene with no CHUNK_OF edges) — the caller retries the
        document, never repairs half of one.

        Inner write units keep their own atomicity via SAVEPOINTs (see
        ``_write_unit``), so a swallowed inner failure — parent-doc
        creation, symbol-graph emission — can neither commit half a unit
        nor destroy the strands already staged.

        Reentrant: nested scopes join the outermost transaction. Holding
        ``_write_lock`` across the per-strand cache invalidations inside
        the scope is deadlock-free: the invalidations take no lock that is
        ever held while acquiring ``_write_lock``.
        """
        if self.read_only:
            yield self  # upserts no-op in read_only; nothing to defer
            return
        with self._write_lock:
            self._settle_cover_index_build()
            outermost = self._defer_depth == 0
            if outermost and not self.conn.in_transaction:
                # Take SQLite's write lock up front (write_queue.GenomeWriter
                # precedent: one BEGIN IMMEDIATE per batch) and pin
                # conn.in_transaction so python-sqlite3 cannot auto-commit
                # between units. If the shared conn is already mid-
                # transaction we join it — the same hazard every commit on
                # this connection has today (bug bash 2026-07-18 notes).
                self.conn.execute("BEGIN IMMEDIATE")
            self._defer_depth += 1
            try:
                yield self
            except BaseException:
                if outermost:
                    self.conn.rollback()
                    self._pending_checkpoint = None
                raise
            else:
                if outermost:
                    self.conn.commit()
                    # The per-upsert invalidations ran before this commit;
                    # a corpus_size() read on a reader in between counted
                    # the pre-commit table. Drop it now the rows are visible.
                    self._invalidate_corpus_size()
                    # Checkpoint cadence deferred by upsert_doc while the
                    # transaction was open — run it now that it can advance.
                    pending, self._pending_checkpoint = (
                        self._pending_checkpoint, None)
                    if pending:
                        self.checkpoint(pending)
            finally:
                self._defer_depth -= 1

    def _settle_cover_index_build(self) -> None:
        """Restore the writer's busy timeout once a background cover-index
        build has ended (#563).

        Runs on the thread doing a write, with ``_write_lock`` held, so the
        PRAGMA never runs on this connection concurrently with one of our own
        statements. The builder thread only marks itself finished.
        """
        b = getattr(self, "_cover_index_builder", None)
        if b is None or not b.finished:
            return
        b.restore_writer_timeout_if_finished()
        self._cover_index_builder = None

    @contextmanager
    def _write_unit(self):
        """One atomic write unit on the shared writer connection.

        Must be entered with ``_write_lock`` held. Outside a
        ``deferred_commits()`` scope this is exactly the historical
        commit-per-call behavior: commit on success, rollback on failure
        (bug bash 2026-07-18 — a partial unit must never ride along with
        the next caller's commit). Inside a scope the unit becomes a
        SAVEPOINT: released on success, rolled back to on failure — unit
        atomicity is preserved while the durable commit (and its fsync)
        waits for scope exit.
        """
        self._settle_cover_index_build()
        if self._defer_depth > 0:
            self._savepoint_seq += 1
            name = f"cymatix_unit_{self._savepoint_seq}"
            self.conn.execute(f'SAVEPOINT "{name}"')
            try:
                yield
            except Exception:
                self.conn.execute(f'ROLLBACK TO "{name}"')
                self.conn.execute(f'RELEASE "{name}"')
                raise
            else:
                self.conn.execute(f'RELEASE "{name}"')
        else:
            try:
                yield
            except Exception:
                self.conn.rollback()
                raise
            else:
                self.conn.commit()

    def upsert_doc(
        self,
        gene: Gene,
        apply_gate: bool = True,
    ) -> str:
        """
        Insert or replace a document in the knowledge store.

        If ``apply_gate`` is True (the default), the density gate runs
        before storage and may override the document's lifecycle tier. Callers
        that have a reason to bypass the gate — cross-store import imports, benchmark
        setup scripts, explicit backfill tools, manual `compact_genome`
        re-runs — can pass ``apply_gate=False`` to preserve the incoming
        lifecycle tier as-is.

        The legacy ``embedding_dense_v2`` column (BGE-M3, removed in #593) is
        no longer written; ``INSERT OR REPLACE`` leaves it NULL, as default
        ingest always did.

        Returns the gene_id (content-addressed if not pre-populated).
        """
        gene_id = gene.gene_id or self.make_gene_id(gene.content)
        if self.read_only:
            log.debug("read_only: skipping upsert_doc")
            return gene_id

        # Struggle 1 fix: apply density gate at the storage boundary so
        # that bulk ingest scripts (ingest_steam.py, ingest_fdrive.py,
        # ingest_all.py) calling upsert_gene directly also respect the
        # gate. Previously the gate lived in context_manager.ingest() and
        # was bypassed by every bulk ingest path. See:
        #   scripts/simulate_density_gate_v2.py for the empirical basis
        #   (51.6% of the noise-diluted knowledge store demoted, >97% signal retained).
        #
        # Crucially, the gate only acts on documents arriving as OPEN — if the
        # caller has explicitly set EUCHROMATIN or HETEROCHROMATIN, we
        # trust that decision. This means cross-store import imports, test fixtures, and
        # any code that deliberately creates demoted documents retain their
        # intended state. The gate is admission-control, not state-reset.
        if apply_gate and gene.chromatin == ChromatinState.OPEN:
            new_state, reason = self.apply_density_gate(gene)
            if new_state != gene.chromatin:
                log.debug(
                    "Density gate demoted %s: OPEN -> %s (reason=%s)",
                    gene_id, new_state.name, reason,
                )
                gene.chromatin = new_state
        else:
            reason = "gate_bypassed" if not apply_gate else "explicit_chromatin_preserved"

        # Compute compression tier from final lifecycle tier
        tier = 0  # OPEN
        if gene.chromatin == ChromatinState.EUCHROMATIN:
            tier = 1
        elif gene.chromatin == ChromatinState.HETEROCHROMATIN:
            tier = 2

        observed_at = (
            gene.observed_at
            if gene.observed_at is not None
            else getattr(gene.epigenetics, "created_at", None)
        )
        content_hash = gene.content_hash
        if content_hash is None and gene.content:
            content_hash = hashlib.sha256(gene.content.encode("utf-8")).hexdigest()
        # Stage 7 (2026-05-08, spec §4) — wire ``last_verified_at`` on
        # ingest. The column has shipped since Stage 1 (DDL row :471,
        # ALTER row :499); Stage 7 only ensures the writer populates it.
        # Order: document-supplied > observed_at fallback > now(). Setting
        # to now() on legacy bare-inserts means the freshness gate has
        # something to compare mtime against on the very next turn,
        # rather than treating every newly-ingested document as
        # "freshness unknown" forever.
        last_verified_at = (
            gene.last_verified_at
            if gene.last_verified_at is not None
            else (observed_at if observed_at is not None else clock.now())
        )

        # Bug bash 2026-07-18: the write connection is shared across threads
        # (check_same_thread=False, one implicit transaction per connection).
        # Hold the write lock for the whole multi-statement upsert so a
        # concurrent caller's commit can never publish this gene's
        # half-written state — and roll back on failure so a partial row is
        # not silently swept into the next caller's commit.
        with self._write_lock:
            cur = self.conn.cursor()
            # Issue #372: commit/rollback discipline lives in _write_unit —
            # commit-per-call standalone (unchanged behavior), SAVEPOINT
            # inside a deferred_commits() document scope.
            with self._write_unit():
                # Probe the existing row once: feeds the FTS5 delete-first
                # guard below (fresh inserts skip the unindexed FTS scan) and
                # makes cross-source content-hash collisions loud. Gene IDs
                # are content-addressed (see make_gene_id), so identical
                # content from two sources dedups to ONE row by design — but
                # the earlier source's provenance (source_id, and with it the
                # PR #288 document_id attribution) is replaced, which must
                # not happen silently.
                prior = cur.execute(
                    "SELECT source_id FROM genes WHERE gene_id = ?",
                    (gene_id,),
                ).fetchone()
                if (
                    prior is not None
                    and prior["source_id"]
                    and gene.source_id
                    and prior["source_id"] != gene.source_id
                ):
                    log.warning(
                        "gene %s: content-hash collision across sources — "
                        "provenance overwrite %r -> %r (identical content "
                        "dedups to one row; earlier source's attribution "
                        "and freshness are replaced)",
                        gene_id, prior["source_id"], gene.source_id,
                    )

                # Issue #338: on an external-content FTS index the delete
                # below must re-supply the PRIOR row's indexed values, and
                # the INSERT OR REPLACE + promoter rebuild are about to
                # replace both the genes rowid and the view text — capture
                # the row now, while the view still reproduces what was
                # indexed.
                prior_fts_row = None
                if self._fts_available and self._fts_external and prior is not None:
                    from .storage.indexes import fetch_indexed_fts_row
                    prior_fts_row = fetch_indexed_fts_row(
                        cur, gene_id, incoming=gene.content)

                # Bulk mode (storage.bulk.deferred_secondary_indexes): the
                # gene_id-keyed secondary indexes on entity_graph and
                # filename_index are dropped, so their `WHERE gene_id = ?`
                # deletes would scan the whole table. A new gene has no rows
                # to delete; a re-upsert deletes by primary key instead, keyed
                # from the prior row's entity tags and source_id (captured
                # here, before the promoter rows are rebuilt).
                bulk = self._bulk_deferred_indexes
                bulk_prior_entities = None
                bulk_prior_source = None
                if bulk and prior is not None:
                    bulk_prior_entities = [r[0] for r in cur.execute(
                        "SELECT tag_value FROM promoter_index "
                        "WHERE gene_id = ? AND tag_type = 'entity'",
                        (gene_id,),
                    ).fetchall()]
                    bulk_prior_source = prior["source_id"]

                cur.execute(
                    "INSERT OR REPLACE INTO genes "
                    "(gene_id, content, complement, codons, promoter, epigenetics, "
                    "chromatin, is_fragment, embedding, source_id, repo_root, source_kind, "
                    "observed_at, mtime, content_hash, volatility_class, authority_class, "
                    "support_span, last_verified_at, version, supersedes, key_values, "
                    "compression_tier, last_seen) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        gene_id,
                        gene.content,
                        gene.complement,
                        json_dumps(gene.codons),
                        gene.promoter.model_dump_json(),
                        gene.epigenetics.model_dump_json(),
                        int(gene.chromatin),
                        int(gene.is_fragment),
                        embedding_to_blob(gene.embedding) if gene.embedding else None,
                        gene.source_id,
                        gene.repo_root,
                        gene.source_kind,
                        observed_at,
                        gene.mtime,
                        content_hash,
                        gene.volatility_class,
                        gene.authority_class,
                        gene.support_span,
                        last_verified_at,
                        gene.version,
                        gene.supersedes,
                        json_dumps(gene.key_values) if gene.key_values else None,
                        tier,
                        clock.now(),  # last_seen: always stamp current epoch on every upsert
                    ),
                )
                # Invalidate parse cache for this document's promoter/epigenetics
                clear_parse_caches()

                # ── Index population (delegated to storage.indexes) ──────────
                from .storage.indexes import (
                    rebuild_promoter_index,
                    sync_fts5,
                    sync_entity_graph,
                    sync_filename_index,
                )
                _ft_seen = None
                if self._file_tags and gene.source_id:
                    if self._ft_source != gene.source_id:
                        self._ft_source = gene.source_id
                        self._ft_seen = set()
                    _ft_seen = self._ft_seen
                # Bulk-only kwargs are passed only in bulk mode, so the normal
                # path calls each helper exactly as before.
                if bulk and prior is None:
                    rebuild_promoter_index(
                        cur, gene_id, gene, delete_first=False, seen=_ft_seen,
                    )
                elif _ft_seen is not None:
                    rebuild_promoter_index(cur, gene_id, gene, seen=_ft_seen)
                else:
                    rebuild_promoter_index(cur, gene_id, gene)
                sync_fts5(
                    cur, gene_id, gene, self._fts_available,
                    delete_first=prior is not None,
                    fts_external=self._fts_external,
                    prior_fts_row=prior_fts_row,
                )
                sync_entity_graph(
                    cur, gene_id, gene, self._entity_graph_enabled,
                    autolink_enabled=self._entity_autolink_enabled,
                    hub_cutoff=self._entity_autolink_hub_cutoff,
                    **({"bulk": True, "bulk_prior_entities": bulk_prior_entities}
                       if bulk else {}),
                )
                if bulk:
                    sync_filename_index(
                        cur, gene_id, gene.source_id, bulk=True,
                        bulk_prior_source=bulk_prior_source,
                        bulk_is_new=prior is None,
                    )
                else:
                    sync_filename_index(cur, gene_id, gene.source_id)
                # _write_unit commits on exit (document + tags + FTS5 +
                # entity graph, single atomic commit) and rolls
                # back on failure so a partial unit cannot ride along with
                # the next caller's commit (bug bash 2026-07-18).

        # Periodic WAL checkpoint to prevent data loss on crash
        # PASSIVE every 50 documents (~non-blocking), TRUNCATE every 500 (resets WAL)
        self._upsert_count += 1
        _ckpt_mode: Optional[str] = None
        if self._upsert_count % 500 == 0:
            _ckpt_mode = "TRUNCATE"
        elif self._upsert_count % 50 == 0:
            _ckpt_mode = "PASSIVE"
        if _ckpt_mode is not None:
            # Re-acquire the (reentrant) write lock: _defer_depth and
            # _pending_checkpoint are only touched with it held. checkpoint()
            # takes the same lock internally, so lock scope is unchanged for
            # the standalone path.
            with self._write_lock:
                if self._defer_depth > 0:
                    # Issue #372: inside a document transaction wal_checkpoint
                    # cannot advance (this connection holds the write txn) —
                    # stash the strongest requested mode and run it right
                    # after the document commits (deferred_commits scope exit).
                    if self._pending_checkpoint != "TRUNCATE":
                        self._pending_checkpoint = _ckpt_mode
                else:
                    self.checkpoint(_ckpt_mode)

        # IDF denominator: a new document changes the count.
        self._invalidate_corpus_size()

        # Notify persistence manager (if attached)
        if self._replication_mgr is not None:
            self._replication_mgr.notify_write()

        # Phase 2 claims hook: emit literal claims into main.db if wired.
        # Soft-fail — ingest should never break because of claim extraction.
        if self._main_conn is not None:
            try:
                from .identity.claims import extract_literal_claims, persist_claims
                claims = extract_literal_claims(gene, shard_name=self._shard_name)
                if claims:
                    persist_claims(self._main_conn, claims)
                    # Edge detection scoped to the new claims' entity_keys.
                    # Narrow scan keeps per-ingest cost bounded; groups
                    # larger than max_group_size are skipped anyway.
                    from .identity.claims_analyze import detect_and_persist_edges
                    touched_keys = {
                        c.entity_key for c in claims if c.entity_key
                    }
                    if touched_keys:
                        detect_and_persist_edges(
                            self._main_conn,
                            entity_keys=touched_keys,
                        )
            except Exception:
                log.warning("claim extraction failed at ingest", exc_info=True)

        return gene_id

    # ── Fix 1: synonym expansion ────────────────────────────────────

    def _expand_terms(self, terms: List[str]) -> List[str]:
        expanded = set(t.lower() for t in terms)
        for t in terms:
            key = t.lower()
            if key in self.synonym_map:
                expanded.update(self.synonym_map[key])
        # ``sorted`` rather than ``list(set(...))`` so iteration order
        # is independent of PYTHONHASHSEED. Downstream SQL parameter
        # ordering and rank tiebreaks become deterministic across
        # processes (matters when bench replays the same query in a
        # freshly-spawned uvicorn — see #131).
        return sorted(expanded)

    # ── Authority boosts: distinguish "about X" from "mentions X" ──


    def _coverage_for(
        self, gene_ids: List[str], terms: List[str]
    ) -> Dict[str, float]:
        """Distinct-query-term coverage per candidate (W2.2 eps_band_coverage).

        Counts how many DISTINCT ``terms`` occur in each candidate's content
        (token-level, same token family as the query extractor). One SELECT
        for the whole id set; absent ids simply score 0.0.
        """
        term_set = {t.lower() for t in terms if len(t) > 2}
        if not gene_ids or not term_set:
            return {}
        out: Dict[str, float] = {}
        marks = ",".join("?" for _ in gene_ids)
        for gid, content in self.conn.execute(
            f"SELECT gene_id, content FROM genes WHERE gene_id IN ({marks})",
            list(gene_ids),
        ):
            tokens = set(_COVERAGE_TOKEN_RE.findall((content or "").lower()))
            out[gid] = float(sum(1 for t in term_set if t in tokens))
        return out

    def _apply_access_rate_boosts(
        self,
        cur,
        gene_scores: Dict[str, float],
        tier_contrib: Dict[str, Dict[str, float]],
        rerank_additive: Dict[str, float],
        rerank_by_class: Dict[str, Dict[str, float]],
        *,
        prefetched_access_maybe: Optional[Tuple[List[str], List[str]]] = None,
        scope_ids: Optional[List[str]] = None,
    ) -> None:
        """Access-rate tiebreaker: score += 0.05 * min(accesses in the last
        hour, 5). Max 0.25; only breaks ties between equal scores.

        Perf (perf/fusion-pool): rows serialized with an empty
        ``recent_accesses`` have access_rate() == 0.0 and can never earn a
        bonus, so SQLite drops them before Python sees them; differently
        formatted rows are kept and parsed. #552 follow-up: when
        ``idx_genes_authority`` exists, rows with an exact empty list are
        dropped from the index alone, and only the rest are read in full
        through the same filter, visited in the same order as before. When
        ``prefetched_access_maybe`` (``(scanned_ids, maybe_ids)``) matches
        ``list(gene_scores.keys())`` exactly, the second index scan is skipped.
        ``scope_ids`` restricts the pass to those keys, as for authority.
        """
        if not gene_scores:
            return
        if scope_ids is not None and not scope_ids:
            return
        from .storage.ddl import GENES_AUTHORITY_INDEX

        rate_ids = list(gene_scores.keys()) if scope_ids is None else list(scope_ids)
        full_filter = (
            "SELECT gene_id, epigenetics FROM genes "
            "WHERE gene_id IN ({}) AND epigenetics IS NOT NULL "
            "AND epigenetics NOT LIKE '%\"recent_accesses\":[]%'"
        )
        maybe: Optional[List[str]] = None
        if (prefetched_access_maybe is not None
                and prefetched_access_maybe[0] == rate_ids):
            maybe = prefetched_access_maybe[1]
        else:
            use_index = cur.execute(
                "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                (GENES_AUTHORITY_INDEX,),
            ).fetchone() is not None
            if use_index:
                try:
                    sel = _access_rate_index_select()
                    maybe = []
                    for _ph, _batch in _iter_in_batches(rate_ids):
                        maybe.extend(r[0] for r in cur.execute(sel + _ph + ")", _batch))
                except sqlite3.OperationalError as exc:
                    if "no such index" not in str(exc).lower():
                        raise
                    maybe = None  # dropped after the check above

        epi_rows: list = []
        if maybe is not None:
            if maybe:
                by_id = {}
                for _ph, _batch in _iter_in_batches(maybe):
                    for r in cur.execute(full_filter.format(_ph), _batch):
                        by_id[r[0]] = r
                epi_rows = [by_id[g] for g in maybe if g in by_id]
        else:
            for _ph, _batch in _iter_in_batches(rate_ids):
                epi_rows.extend(cur.execute(full_filter.format(_ph), _batch).fetchall())

        for er in epi_rows:
            try:
                epi = parse_epigenetics(er[1])
                rate = epi.access_rate(3600.0)
                if rate > 0:
                    bonus = 0.05 * min(rate * 3600.0, 5.0)
                    gid = er[0]
                    gene_scores[gid] += bonus
                    tier_contrib.setdefault(gid, {})["access_rate"] = bonus
                    # Stage 3: post-fusion additive (tiebreaker class).
                    rerank_additive[gid] = rerank_additive.get(gid, 0.0) + bonus
                    # Issue #255 (PR-2): mirror into per-class map.
                    _acc_cls = rerank_by_class.setdefault("access_rate", {})
                    _acc_cls[gid] = _acc_cls.get(gid, 0.0) + bonus
            except Exception:
                continue

    def _apply_authority_boosts(
        self,
        cur,
        gene_scores: Dict[str, float],
        query_terms: List[str],
        rerank_additive: Optional[Dict[str, float]] = None,
        tier_contrib: Optional[Dict[str, Dict[str, float]]] = None,
        rerank_by_class: Optional[Dict[str, Dict[str, float]]] = None,
        *,
        return_access_maybe: bool = False,
        scope_ids: Optional[List[str]] = None,
    ) -> Optional[Tuple[List[str], List[str]]]:
        """
        Post-rank boosts that distinguish authoritative documents from tangential ones.

        Three signals:
          1. Source authority (+2.0): query term in source_id path
             — a file named BENCHMARK_NOTES.md answering "benchmark" is authoritative
          2. Domain primacy (+1.5): query term in top-3 tags domains
             — primary domains = what the document is ABOUT, not mentions
          3. Creation recency (+0.5): document created in last 48 hours
             — bootstraps new concepts before they build co-activation history

        All boosts are additive to existing scores. Low risk — only raises
        the ceiling on already-scored documents, never adds new candidates.

        ``scope_ids`` (a subset of ``gene_scores``' keys, in key order)
        restricts the work to those documents; query_docs passes the pool
        members inside the BM25 shortlist when only they can be ranked.
        """
        if not gene_scores:
            return
        if scope_ids is not None and not scope_ids:
            return None

        now = clock.now()
        recency_window = 48 * 3600  # 48 hours in seconds

        gene_ids = list(gene_scores.keys()) if scope_ids is None else list(scope_ids)
        lower_terms = [t.lower() for t in query_terms]

        # #327: the source-authority signal below matches query terms against
        # the whole source_id, which includes the ingest root and repository
        # directory. A query naming the project therefore matches EVERY gene in
        # it: measured on the dogfood bed, "cymatix" hits 88.0% of paths while
        # "fusion" hits 0.8%. The 88% case is a constant, not a signal — it
        # saturates the score (4.00 of a ~4.15 total, identical across the top
        # six) and leaves the retrieval tiers to fight over the remainder.
        #
        # `authority_path_selectivity` scales the boost by how selective the
        # matching term actually is, so a term matching most of the corpus
        # contributes ~nothing and a rare one contributes fully. This is
        # self-limiting: it needs no stopword list and also defuses generic
        # path tokens like "test", "src" and "docs".
        #
        # Default OFF — flipping it is a scoring change and stays bench-gated.
        _selectivity_on = bool(getattr(self, "_authority_path_selectivity", False))
        _sel_cache: Dict[str, float] = {}

        def _term_selectivity(term: str) -> float:
            """1.0 when a term is rare across source paths, ->0 when ubiquitous.

            Computed once per term per query against the genes table, so the
            cost is one COUNT per distinct term rather than per candidate.
            """
            if term in _sel_cache:
                return _sel_cache[term]
            weight = 1.0
            try:
                total = self.read_conn.execute(
                    "SELECT COUNT(*) FROM genes"
                ).fetchone()[0] or 0
                if total > 0:
                    hits = self.read_conn.execute(
                        "SELECT COUNT(*) FROM genes WHERE lower(source_id) LIKE ?",
                        (f"%{term}%",),
                    ).fetchone()[0] or 0
                    frac = hits / total
                    # Linear falloff: full weight below 1% of paths, zero at
                    # 50% or above. Deliberately not IDF's log curve — we want
                    # a hard floor on corpus-wide terms, not a long tail.
                    weight = 0.0 if frac >= 0.5 else max(0.0, 1.0 - (frac / 0.5))
            except Exception:
                weight = 1.0
            _sel_cache[term] = weight
            return weight

        # Fetch source_id and the promoter/epigenetics heads for all
        # candidates (storage.ddl.GENES_AUTHORITY_INDEX answers this from the
        # index alone when present). Batched to stay under SQLite's IN-clause
        # placeholder cap — see _iter_in_batches.
        from .storage.ddl import GENES_AUTHORITY_INDEX
        _use_index = cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
            (GENES_AUTHORITY_INDEX,),
        ).fetchone() is not None

        _term_weight = _term_selectivity if _selectivity_on else None

        def _fetch_heads(ids, use_index: bool):
            sel = _authority_head_select(use_index)
            out = []
            for _ph, _batch in _iter_in_batches(ids):
                out.extend(cur.execute(sel + _ph + ")", _batch).fetchall())
            return out

        def _decide_rows(rows) -> List[Tuple[str, float]]:
            """(gene_id, boost) per head row, in row order (Python path)."""
            # #552: optional Rust kernel. It decides each row exactly as
            # _authority_row_boost would, or yields None for that row (which
            # the Python head path then tries). Selectivity weighting is not
            # ported; that path stays pure Python.
            _native_boosts = (
                None if _selectivity_on
                else _native.authority_boosts(rows, lower_terms, now, recency_window)
            )
            boosts: List[Optional[float]] = []
            refetch: List[str] = []
            for _i, r in enumerate(rows):
                boost = _native_boosts[_i] if _native_boosts is not None else None
                if boost is None:
                    boost = _authority_head_boost(
                        r[1], r[2], r[3],
                        lower_terms, now, recency_window, term_weight=_term_weight,
                    )
                if boost is None:
                    refetch.append(r[0])
                boosts.append(boost)

            # Rows the heads cannot settle are re-read in full and decided by
            # the reference, so the result never depends on the heads.
            if refetch:
                full: Dict[str, float] = {}
                for _ph, _batch in _iter_in_batches(refetch):
                    for fr in cur.execute(
                        f"SELECT gene_id, source_id, promoter, epigenetics "
                        f"FROM genes WHERE gene_id IN ({_ph})",
                        _batch,
                    ):
                        full[fr[0]] = _authority_row_boost(
                            fr[1], fr[2], fr[3],
                            lower_terms, now, recency_window, term_weight=_term_weight,
                        )
                boosts = [
                    full.get(r[0], 0.0) if b is None else b
                    for r, b in zip(rows, boosts)
                ]
            return [(r[0], b) for r, b in zip(rows, boosts)]

        # #552 prototype: the native scan reads the heads from the store file
        # itself (same SQL, same batches, so the same row order) and returns
        # only rows with a positive boost or that Python must decide, so the
        # other ~all rows never become Python objects. Plain on-disk stores
        # with the index only; anything else, or any scan failure, takes the
        # Python path below.
        pairs: Optional[List[Tuple[str, float]]] = None
        prefetched_access: Optional[Tuple[List[str], List[str]]] = None
        _db_path = getattr(self, "path", None)
        if (_use_index and not _selectivity_on
                and getattr(self, "_replication_mgr", None) is None
                and isinstance(_db_path, str)
                and _db_path not in ("", ":memory:")
                and not _db_path.startswith("file:")):
            _plan = getattr(self, "_sqlite_plan", None)
            _cache = (getattr(self, "_reader_fit_size", None)
                      or getattr(_plan, "reader_cache_size", None) or -65536)
            _scan_res = _native.authority_scan(
                _db_path,
                _authority_head_select(True, include_access_rate=return_access_maybe),
                gene_ids, lower_terms,
                now, recency_window, _cache, _IN_BATCH_SIZE,
                include_access_rate=return_access_maybe,
            )
            if _scan_res is not None:
                _hits, _access_maybe = _scan_res
                undecided = [h[1] for h in _hits if h[2] is None]
                decided: Dict[str, float] = {}
                try:
                    if undecided:
                        decided = dict(_decide_rows(_fetch_heads(undecided, True)))
                    pairs = [
                        (gid, b if b is not None else decided.get(gid, 0.0))
                        for _pos, gid, b in _hits
                    ]
                    if return_access_maybe:
                        prefetched_access = (gene_ids, _access_maybe)
                except sqlite3.OperationalError as exc:
                    # The index was dropped after the scan: redo it all below.
                    if "no such index" not in str(exc).lower():
                        raise
                    pairs = None
                    prefetched_access = None

        if pairs is None:
            try:
                rows = _fetch_heads(gene_ids, _use_index)
            except sqlite3.OperationalError as exc:
                # The index was dropped after the check above.
                if not _use_index or "no such index" not in str(exc).lower():
                    raise
                rows = _fetch_heads(gene_ids, False)
            pairs = _decide_rows(rows)

        for gid, boost in pairs:
            if boost > 0:
                gene_scores[gid] += boost
                # Stage 3: dual-write to the post-fusion additives map
                # so RRF mode can apply authority on top of the fused
                # score (per spec §3 / §99: re-rank class).
                if rerank_additive is not None:
                    rerank_additive[gid] = rerank_additive.get(gid, 0.0) + boost
                # Issue #255 (PR-2): mirror into the per-class map under the
                # "authority" key (matches the tier_contrib label below) so
                # the fused_tier combinator can rank authority independently.
                if rerank_by_class is not None:
                    _auth = rerank_by_class.setdefault("authority", {})
                    _auth[gid] = _auth.get(gid, 0.0) + boost
                if tier_contrib is not None:
                    tier_contrib.setdefault(gid, {})["authority"] = (
                        tier_contrib.get(gid, {}).get("authority", 0.0) + boost
                    )
        return prefetched_access if return_access_maybe else None

    @staticmethod
    def _party_filter_scope(cur, party_id: Optional[str]) -> Tuple[Optional[str], bool]:
        """Resolve ``query_docs``'s party argument to ``(party_id, filter_on)``.

        The filter keeps documents attributed to ``party_id`` or to nobody, so
        it can only exclude a document attributed to ANOTHER party. Read on
        the query's own snapshot (``cur``):

        - another party owns a document: ``(party_id, True)``, filter applied;
        - only ``party_id`` owns documents: ``(party_id, False)``, no filter
          clause, but the +0.5 own-party bonus still ranks them;
        - nobody owns any document (or no attribution table): ``(None, False)``,
          the filter and the bonus are both no-ops, so the call runs exactly
          as an unfiltered one, compact tiers included.

        Output is identical to always applying the filter. ``!=`` is probed
        as ``<`` and ``>`` so each probe is one seek on the party_id index.
        """
        if party_id is None:
            return None, False
        try:
            other = (
                cur.execute(
                    "SELECT 1 FROM gene_attribution WHERE party_id < ? LIMIT 1", (party_id,),
                ).fetchone()
                or cur.execute(
                    "SELECT 1 FROM gene_attribution WHERE party_id > ? LIMIT 1", (party_id,),
                ).fetchone()
            )
            if other:
                return party_id, True
            own = cur.execute(
                "SELECT 1 FROM gene_attribution WHERE party_id = ? LIMIT 1", (party_id,),
            ).fetchone()
        except sqlite3.OperationalError:
            # No gene_attribution table: nothing is attributed to anyone.
            return None, False
        return (party_id, False) if own else (None, False)

    @staticmethod
    def _party_visible_ids(cur, gene_ids, party_id: str) -> set:
        """``gene_ids`` minus the documents another party owns.

        The party rule of ``query_docs`` for ids a graph step adds after the
        SQL tiers ran. Errors propagate: callers must drop the added
        documents, not return them unchecked.
        """
        visible = set(gene_ids)
        try:
            for _ph, _batch in _iter_in_batches(sorted(visible)):
                visible.difference_update(
                    r[0] for r in cur.execute(
                        f"SELECT gene_id FROM gene_attribution "
                        f"WHERE gene_id IN ({_ph}) AND party_id != ?",
                        (*_batch, party_id),
                    ).fetchall()
                )
        except sqlite3.OperationalError as exc:
            # No gene_attribution table: nothing is attributed to anyone.
            if "no such table" not in str(exc):
                raise
        return visible

    def _compact_tiers_possible(
        self,
        party_id: Optional[str],
        measurement: Any,
        use_sr: Optional[bool],
        use_entity_graph: Optional[bool],
        query_scope: Optional[QueryScope] = None,
    ) -> bool:
        """Whether this call may keep the tag tiers in Rust ("compact" mode).

        Compact mode needs every consumer of the full candidate pool to be
        off, so that only shortlisted documents' scores are ever read: RRF
        with the BM25 shortlist, no tier that adds candidates or reads the
        pool (SR, entity graph, party attribution, harmonic batching,
        layered fingerprints), no per-stage capture and no live tier telemetry. Anything else keeps
        the materialized path. ``CYMATIX_COMPACT_TIERS=0`` turns it off.
        """
        if os.environ.get("CYMATIX_COMPACT_TIERS", "1").strip().lower() in (
            "0", "false", "off", "no",
        ):
            return False
        if getattr(_native, "_mod", None) is None or not hasattr(
            _native._mod, "tag_exact_and_lex_scan_h"
        ):
            return False
        if measurement is not None:
            return False
        dump = current_dump()
        if dump is not None and any(dump.wants(s) for s in FULL_TIER_STAGES):
            return False
        if (not getattr(self, "_bm25_shortlist_enabled", False)
                or self._bm25_prefilter_enabled or not self._fts_available):
            return False
        if party_id is not None:
            return False
        if query_scope is not None and not query_scope.is_unrestricted:
            return False
        sr_on = self._sr_enabled if use_sr is None else bool(use_sr)
        eg_on = (self._entity_graph_retrieval_enabled if use_entity_graph is None
                 else bool(use_entity_graph))
        if sr_on or eg_on or self._harmonic_batching_enabled:
            return False
        if os.environ.get("CYMATIX_LAYERED_FINGERPRINTS", "0") == "1":
            return False
        try:
            from .telemetry import tier_contribution_histogram, tier_fired_counter
            from .telemetry.otel import _NoopInstrument
            if not (isinstance(tier_contribution_histogram(), _NoopInstrument)
                    and isinstance(tier_fired_counter(), _NoopInstrument)):
                return False
        except Exception:
            return False
        return True

    def _shortlist_scope_set(
        self, shortlist_rows: Optional[list], query_terms: List[str],
    ) -> Optional[set]:
        """The BM25 shortlist id set when the shortlist is certain to filter
        this call's RRF ranking, else None (score the whole pool).

        Mirrors the shortlist block's own gates so that a non-None result
        means the block will apply exactly this set. ``CYMATIX_SHORTLIST_SCOPE=0``
        turns the scoped path off.
        """
        if os.environ.get("CYMATIX_SHORTLIST_SCOPE", "1").strip().lower() in (
            "0", "false", "off", "no",
        ):
            return None
        if (not getattr(self, "_bm25_shortlist_enabled", False)
                or self._bm25_prefilter_enabled or not self._fts_available):
            return None
        # Parent aggregation reads every candidate's accumulated score.
        if os.environ.get("CYMATIX_LAYERED_FINGERPRINTS", "0") == "1":
            return None
        if not shortlist_rows or not [t for t in query_terms if len(t) > 2]:
            return None
        try:
            ids = _shortlist_ids(shortlist_rows)
        except Exception:
            log.warning("shortlist scope unavailable; scoring the whole pool",
                        exc_info=True)
            return None
        return ids or None

    def _backfill_scoped_contribs(
        self,
        cur,
        delivered_ids: List[str],
        scope_set: set,
        pool_scores: Dict[str, float],
        pool_tc: Dict[str, Dict[str, float]],
        n_keys_at_authority: int,
        query_terms: List[str],
        tier_handles: Optional[List[Tuple[str, Any]]] = None,
    ) -> None:
        """Give delivered pool documents outside the shortlist (co-activation
        pull-ins) the authority / access_rate contributions the unscoped
        pipeline would have published for them. Their ranking is unaffected
        (they were not eligible); this keeps ``last_tier_contributions`` —
        and so the legibility headers — identical.

        ``tier_handles`` (compact mode): ``[(tier_name, NativeTier), ...]`` in
        pipeline order for pool documents that were never copied into
        ``pool_scores``; their tag-tier contributions are rebuilt from them.
        """
        cand = [g for g in delivered_ids if g not in scope_set]
        if not cand:
            return
        rebuilt: Dict[str, Dict[str, float]] = {}
        if tier_handles:
            missing = [g for g in cand if g not in pool_scores]
            if missing:
                for name, handle in tier_handles:
                    for g, hit in zip(missing, handle.lookup(missing)):
                        if hit is not None:
                            rebuilt.setdefault(g, {})[name] = hit[1]
        todo = [g for g in cand if g in pool_scores or g in rebuilt]
        if not todo:
            return
        import itertools
        late = set(itertools.islice(pool_scores, n_keys_at_authority, None))
        auth_ids = [g for g in todo if g not in late]
        auth_tc: Dict[str, Dict[str, float]] = {}
        if auth_ids:
            self._apply_authority_boosts(
                cur, {g: 0.0 for g in auth_ids}, query_terms, tier_contrib=auth_tc,
            )
        acc_tc: Dict[str, Dict[str, float]] = {}
        try:
            self._apply_access_rate_boosts(
                cur, {g: 0.0 for g in todo}, acc_tc, {}, {},
            )
        except Exception:
            log.debug("Access-rate backfill failed", exc_info=True)
            acc_tc = {}
        with self._last_query_scores_lock:
            for g in todo:
                auth = auth_tc.get(g, {}).get("authority")
                acc = acc_tc.get(g, {}).get("access_rate")
                base = pool_tc.get(g) if g in pool_tc else rebuilt.get(g)
                if auth is None and acc is None and g not in rebuilt:
                    continue
                pool_tc[g] = _insert_scoped_contribs(base or {}, auth, acc)

    # ── Core retrieval (Step 2) — hybrid tags + FTS5 ────────────

    def fts_doc_count(self) -> int:
        """Total document count in this knowledge store's FTS5 index.

        Used by ShardRouter for cross-shard BM25 IDF normalization (#118).
        Returns 0 if FTS is unavailable. The count walks the whole table, so
        it is kept per connection until the store changes: ``data_version``
        moves on another connection's commit, ``total_changes`` on this one's.
        """
        if not self._fts_available:
            return 0
        try:
            conn = self.read_conn
            key = (id(conn), conn.execute("PRAGMA data_version").fetchone()[0], conn.total_changes)
            cached = self.__dict__.get("_fts_count_cache", {}).get(key[0])
            if cached is not None and cached[0] == key:
                return cached[1]
            row = conn.execute(
                "SELECT COUNT(*) FROM genes_fts"
            ).fetchone()
            n = int(row[0]) if row else 0
            self.__dict__.setdefault("_fts_count_cache", {})[key[0]] = (key, n)
            return n
        except Exception:
            return 0

    def term_doc_frequencies(self, terms: list[str]) -> Dict[str, int]:
        """Document frequency in this shard's FTS5 index, per term.

        Returns a dict ``{term: df}``. Missing/unknown terms map to 0.

        Used by ShardRouter to compute global IDFs for cross-shard
        BM25 normalization (#118). Implements one ``MATCH "term"`` COUNT
        per requested term — fine at query time since the number of
        query terms is bounded (typically <20) and SQLite's FTS5
        ``MATCH`` is fast on a single-token exact phrase.
        """
        result: Dict[str, int] = {t: 0 for t in terms}
        if not self._fts_available or not terms:
            return result
        cur = self.read_conn.cursor()
        try:
            for term in terms:
                # Skip terms that are too short to be FTS-indexed (mirrors
                # the >2 filter used elsewhere in query_docs).
                if not term or len(term) <= 2:
                    continue
                # Quote the term to disable FTS5 syntax interpretation —
                # treats hyphens, colons, etc. as literal characters.
                # Double any embedded quotes per FTS5 escape rules.
                escaped = term.replace('"', '""')
                try:
                    row = cur.execute(
                        'SELECT COUNT(*) FROM genes_fts WHERE genes_fts MATCH ?',
                        (f'"{escaped}"',),
                    ).fetchone()
                    if row:
                        result[term] = int(row[0])
                except Exception:
                    # Single-term FTS errors (e.g., malformed token) shouldn't
                    # poison the whole batch. df=0 is a safe default.
                    continue
        finally:
            cur.close()
        return result

    def _tantivy_boost_kwargs(self) -> Dict[str, float]:
        """``bm25_search`` field boosts from ``[retrieval] tantivy_*_boost``."""
        e, s, m = getattr(self, "_tantivy_boosts", (1.0, 1.0, 1.0))
        return {"exact_boost": e, "stem_boost": s, "meta_boost": m}

    def _bm25_candidate_set(self, query_terms: list[str], size: int) -> set[str] | None:
        """Return FTS5 BM25 top-N gene_ids, or None if FTS unavailable/empty. Soft-fails to None."""
        if not self._fts_available:
            return None
        bm25_terms = [t for t in query_terms if len(t) > 2]
        if not bm25_terms:
            return None
        _nt = self._native_scan_target()
        if _nt is not None:
            _tsrc = self._tantivy_source(_nt[0])
            if _tsrc is not None:
                hits = self._tantivy_search(_tsrc, bm25_terms, size)
                if hits:
                    return {gid for gid, _ in hits}
                if hits is not None:
                    return None
        cur = self.read_conn.cursor()
        try:
            bm25_match = " OR ".join(f'"{t.replace(chr(34), chr(34)*2)}"' for t in bm25_terms)
            rows = cur.execute(
                "SELECT gene_id FROM genes_fts WHERE genes_fts MATCH ? ORDER BY rank LIMIT ?",
                (bm25_match, size),
            ).fetchall()
            if not rows:
                return None
            return {r["gene_id"] for r in rows}
        except Exception:
            log.warning("BM25 pre-filter failed — falling back to full corpus", exc_info=True)
            return None
        finally:
            cur.close()

    def _tag_postings_sql(
        self,
        terms: List[str],
        party_filter: str = "",
        party_params: tuple = (),
        prefilter_clause: str = "",
        prefilter_params: tuple = (),
    ) -> Tuple[Tuple[str, str], Tuple[tuple, tuple]]:
        """SQL for the shared exact-tag posting fetch (perf/tier-sql).

        Tier 1 (tag_exact) and the lexical-anchor boost both need the live
        postings of the query terms. They used to JOIN ``genes`` once per
        posting ROW (a random PK probe each: 82k-116k per query at 947k).
        Here the postings come from the covering index alone, and ``genes``
        (chromatin / party / prefilter) is probed once per DISTINCT gene.
        Returns ((rows_sql, valid_sql), (rows_params, valid_params)).
        """
        ph = ",".join("?" * len(terms))
        rows_sql = (
            f"SELECT tag_value, gene_id FROM promoter_index "
            f"WHERE tag_value IN ({ph})"
        )
        valid_sql = (
            f"SELECT g.gene_id FROM "
            f"(SELECT DISTINCT gene_id FROM promoter_index "
            f" WHERE tag_value IN ({ph})) v "
            f"CROSS JOIN genes g ON g.gene_id = v.gene_id "
            f"WHERE g.chromatin < ? {party_filter} {prefilter_clause}"
        )
        valid_params = (
            *terms, int(ChromatinState.HETEROCHROMATIN),
            *party_params, *prefilter_params,
        )
        return (rows_sql, valid_sql), (tuple(terms), valid_params)

    def _native_scan_target(self, *, use_fit_cache: bool = False) -> Optional[Tuple[str, int]]:
        """Return ``(db_path, cache_size)`` when plain on-disk native SQL scans are allowed.

        ``use_fit_cache=True`` is reserved for ``authority_scan`` (which reads
        ``idx_genes_authority``); tag scans use ``plan.reader_cache_size`` so
        they do not allocate extra fitted caches or thrash ``PRAGMA cache_size``.
        """
        if getattr(self, "_replication_mgr", None) is not None:
            return None
        db_path = getattr(self, "path", None)
        if (not isinstance(db_path, str) or db_path in ("", ":memory:")
                or db_path.startswith("file:")):
            return None
        plan = getattr(self, "_sqlite_plan", None)
        fit = getattr(self, "_reader_fit_size", None) if use_fit_cache else None
        cache = fit or getattr(plan, "reader_cache_size", None) or -65536
        return db_path, int(cache)

    def _tag_postings_with_df(
        self,
        cur,
        terms: List[str],
        party_filter: str = "",
        party_params: tuple = (),
        prefilter_clause: str = "",
        prefilter_params: tuple = (),
    ) -> Tuple[Dict[str, List[str]], Optional[Dict[str, int]]]:
        """``({term: [gene_id, ...]}, optional term_df)`` of live postings, gene_id ascending.

        Identical (rows, order, per-gene duplicates) to the legacy per-term
        ``promoter_index JOIN genes WHERE tag_value = ? AND chromatin < ?``
        fetch it replaces; terms with no live posting are absent. When the
        optional Rust extension is loaded on a plain on-disk store, runs both
        queries and the validity filter/sort in Rust with the GIL released and
        also returns ``term_df`` (distinct non-NULL gene_id count per term in
        ``promoter_index``) so ``lex_anchor`` needs zero extra SQLite queries.
        """
        uniq = sorted(set(terms))
        if not uniq:
            return {}, {}
        (rows_sql, valid_sql), (rows_params, valid_params) = self._tag_postings_sql(
            uniq, party_filter, party_params, prefilter_clause, prefilter_params,
        )
        target = self._native_scan_target()
        if target is not None:
            native_res = _native.tag_postings_scan(
                target[0], rows_sql, rows_params, valid_sql, valid_params, target[1],
            )
            if native_res is not None:
                return native_res
        valid = {r[0] for r in cur.execute(valid_sql, valid_params)}
        out: Dict[str, List[str]] = {}
        if not valid:
            return out, None
        for tag_value, gid in cur.execute(rows_sql, rows_params):
            if gid in valid:
                out.setdefault(tag_value, []).append(gid)
        for lst in out.values():
            lst.sort()
        return out, None

    def _tag_postings(
        self,
        cur,
        terms: List[str],
        party_filter: str = "",
        party_params: tuple = (),
        prefilter_clause: str = "",
        prefilter_params: tuple = (),
    ) -> Dict[str, List[str]]:
        """``{term: [gene_id, ...]}`` of live postings, gene_id ascending."""
        postings, _df = self._tag_postings_with_df(
            cur, terms, party_filter, party_params, prefilter_clause, prefilter_params,
        )
        return postings

    def _tier_overlap_pool(self):
        """The Tier-2/3 overlap pool, or None when fetches must stay serial.

        Serial for: overlap off, :memory: stores (one shared connection),
        replica-backed reads (the replica owns reader routing).
        """
        if (not self._tier_sql_overlap or self._reader is None
                or self._replication_mgr is not None):
            return None
        pool = self._tier_pool
        if pool is None:
            with self._tier_pool_lock:
                pool = self._tier_pool
                if pool is None:
                    from concurrent.futures import ThreadPoolExecutor
                    pool = ThreadPoolExecutor(
                        max_workers=_TIER_POOL_WORKERS,
                        thread_name_prefix="cymatix-tier-sql",
                    )
                    self._tier_pool = pool
        return pool

    def _tier_submit(self, pool, fn, *args):
        """Submit ``fn(read_conn_of_worker, *args)``; None when not overlapping."""
        if pool is None:
            return None
        try:
            return pool.submit(bind_active_profile(lambda: fn(self.read_conn, *args)))
        except RuntimeError:  # pool shut down by a concurrent close()
            return None

    # ── Tag clean fast path: skip per-id validity checks on a clean store ──

    def _tag_clean_snapshot(self, block: bool = False) -> Optional[Tuple[int, int]]:
        """The snapshot key when the tag tiers may skip their per-gene validity check.

        The check (``chromatin < HETEROCHROMATIN`` and the gene row existing)
        passes for every id when the store has no cold genes and no orphan
        ``promoter_index`` postings. That fact is snapshotted on a dedicated
        read-only connection, keyed on ``(PRAGMA schema_version,
        tag_clean_gen.n)``. The counter is bumped by triggers on exactly the
        writes that can change the fact (genes insert/delete/chromatin or id
        change, any promoter_index write), so health_log and epigenetics
        commits leave the snapshot valid. A query trusts it only while the key
        is unchanged; otherwise this returns None (the caller validates) and a
        rebuild starts in the background (``block=True`` rebuilds now; for
        tests). The caller re-reads the key after its scans with
        :meth:`_tag_clean_key` and falls back if it moved. Off with
        ``CYMATIX_TAG_CLEAN_FASTPATH=0``.
        """
        if os.environ.get("CYMATIX_TAG_CLEAN_FASTPATH", "1").strip().lower() in (
                "0", "false", "off", "no"):
            return None
        path = getattr(self, "path", "") or ""
        if path in ("", ":memory:") or path.startswith("file:"):
            return None
        if getattr(self, "_replication_mgr", None) is not None:
            return None
        lock = self.__dict__.setdefault("_tag_snap_lock", threading.Lock())
        if not lock.acquire(blocking=block):
            return None  # a rebuild is running: validate this query
        try:
            conn = self.__dict__.get("_tag_snap_conn")
            if conn is None:
                uri = "file:" + urllib.parse.quote(
                    os.path.abspath(path).replace("\\", "/"), safe="/:")
                conn = sqlite3.connect(f"{uri}?mode=ro", uri=True,
                                       check_same_thread=False, timeout=10)
                self._tag_snap_conn = conn
            key = self._tag_clean_key_locked(conn)
            snap = self.__dict__.get("_tag_snap")
            if snap is not None and snap[0] == key:
                return key if snap[1] else None
            if not block:
                t = self.__dict__.get("_tag_snap_thread")
                if t is None or not t.is_alive():
                    t = threading.Thread(target=self._rebuild_tag_snapshot,
                                         name="tag-clean-snapshot", daemon=True)
                    self._tag_snap_thread = t
                    t.start()
                return None
            return self._rebuild_tag_snapshot_locked(conn)
        except sqlite3.Error:
            log.warning("tag clean snapshot check failed; validating", exc_info=True)
            return None
        finally:
            lock.release()

    @staticmethod
    def _tag_clean_key_locked(conn: sqlite3.Connection) -> Tuple[int, int, int, int]:
        """``(schema_version, tag_clean_gen.n, tagidx gen, tagidx dirty)``.

        The last two say whether the tag index sidecar may be read (dirty 0,
        and the file's generation equals gen); a store without the state
        table reads as never built (0, 1).
        """
        sv = conn.execute("PRAGMA schema_version").fetchone()[0]
        try:
            row = conn.execute("SELECT n FROM tag_clean_gen WHERE id = 0").fetchone()
        except sqlite3.OperationalError:  # store predates the counter
            row = None
        try:
            ix = conn.execute("SELECT gen, dirty FROM tagidx_state WHERE id = 0").fetchone()
        except sqlite3.OperationalError:  # store predates the tag index
            ix = None
        return (
            int(sv), int(row[0]) if row is not None else -1,
            int(ix[0]) if ix is not None else 0, int(ix[1]) if ix is not None else 1,
        )

    def _tagidx_gen(self, key: Optional[Tuple[int, ...]]) -> int:
        """Generation of the tag index sidecar this query may read, else 0.

        Needs: a clean snapshot ``key`` whose index state is (gen > 0, not
        dirty), its triggers present (checked at snapshot rebuild), the file on
        disk, a native build with the readers, and ``CYMATIX_TAGIDX`` not off.
        The reader still checks the file's own generation against it.
        """
        if key is None or len(key) < 4 or key[2] <= 0 or key[3] != 0:
            return 0
        snap = self.__dict__.get("_tag_snap")
        if snap is None or snap[0] != key or not (len(snap) > 2 and snap[2]):
            return 0
        if os.environ.get("CYMATIX_TAGIDX", "1").strip().lower() in ("0", "false", "off", "no"):
            return 0
        if not _native.has("tagidx_exact_and_lex"):
            return 0
        if not os.path.isfile(f"{self.path}.tagidx"):
            return 0
        return key[2]

    def _tantivy_dir_if_fresh(
        self,
        db_path: str,
        key: Optional[Tuple[int, ...]] = None,
    ) -> Optional[str]:
        """Return ``<db_path>.tantivy`` when Tantivy is enabled, present, and fresh.

        Sidecars built by ``storage.sidecars.build_bm25_index`` carry a
        ``.cymatix_gen`` stamp matching ``tagidx_state(gen, dirty=0)``; any
        subsequent write flips ``dirty = 1`` via SQLite triggers, and
        ``_tantivy_source`` then adds the overlay of changed documents. Legacy
        unstamped sidecar directories remain usable as-is.
        """
        if os.environ.get("CYMATIX_TANTIVY", "1").strip().lower() in ("0", "false", "off", "no"):
            return None
        tdir = f"{db_path}.tantivy"
        if not os.path.isdir(tdir):
            return None
        gen_file = os.path.join(tdir, ".cymatix_gen")
        if not os.path.isfile(gen_file):
            return tdir
        try:
            with open(gen_file, encoding="utf-8") as fh:
                stamped_gen = int(fh.read().strip())
        except (OSError, ValueError):
            return None
        if stamped_gen <= 0:
            return None
        k = key if key is not None else self._tag_clean_key()
        if k is not None and len(k) >= 4:
            cur_gen, cur_dirty = k[2], k[3]
        else:
            try:
                row = self.read_conn.execute(
                    "SELECT gen, dirty FROM tagidx_state WHERE id = 0"
                ).fetchone()
            except sqlite3.Error:
                return None
            if row is None:
                return None
            cur_gen, cur_dirty = int(row[0]), int(row[1])
        if cur_dirty != 0 or cur_gen != stamped_gen:
            return None
        # In-place text updates are logged without marking the tag index dirty.
        if self._sidecar_delta_seq(stamped_gen)[1] > 0:
            return None
        self._tantivy_reopen_if_new(tdir, stamped_gen)
        return tdir

    def _tantivy_reopen_if_new(self, tdir: str, gen: int) -> None:
        """Drop cached readers when the directory holds another build.

        A build in this process drops them itself; one by another process
        (``cymatix ingest``) would otherwise leave us reading the old index.
        """
        if self.__dict__.get("_tantivy_open_gen") != (tdir, gen):
            _native.clear_bm25_pool(tdir)
            self._tantivy_open_gen = (tdir, gen)

    def _sidecar_delta_seq(self, gen: int) -> Tuple[int, int]:
        """``(tracked_from, newest log seq at gen or later)`` (0 = none).

        ``tracked_from`` is -1 on a store without the change log. The log is
        append-only and ``gen`` never decreases, so the last row decides.
        """
        try:
            row = self.read_conn.execute(
                "SELECT s.tracked_from, d.gen, d.seq FROM sidecar_delta_state s "
                "LEFT JOIN (SELECT gen, seq FROM sidecar_delta ORDER BY seq DESC LIMIT 1) d "
                "WHERE s.id = 0"
            ).fetchone()
        except sqlite3.Error:
            return -1, 0
        if row is None:
            return -1, 0
        seq = int(row[2]) if row[1] is not None and int(row[1]) >= gen else 0
        return int(row[0]), seq

    def _tantivy_source(
        self,
        db_path: str,
        key: Optional[Tuple[int, ...]] = None,
    ) -> Optional[Tuple[str, Any]]:
        """``(dir, overlay or None)`` to search BM25 with, or None for FTS5.

        A fresh sidecar is searched alone. After writes the same sidecar is
        searched with a ``Bm25Overlay`` of the documents changed since its
        build (``sidecar_delta``), so one write no longer sends every query to
        FTS5. None when the changes are not all known, or there are more than
        ``OVERLAY_MAX_DOCS``.
        """
        tdir = self._tantivy_dir_if_fresh(db_path, key)
        if tdir is not None:
            return tdir, None
        if os.environ.get("CYMATIX_TANTIVY", "1").strip().lower() in ("0", "false", "off", "no"):
            return None
        if not _native.has("Bm25Overlay"):
            return None
        tdir = f"{db_path}.tantivy"
        try:
            with open(os.path.join(tdir, ".cymatix_gen"), encoding="utf-8") as fh:
                gen = int(fh.read().strip())
        except (OSError, ValueError):
            return None
        tracked_from, seq = self._sidecar_delta_seq(gen)
        if gen <= 0 or tracked_from < 0 or gen < tracked_from:
            return None
        self._tantivy_reopen_if_new(tdir, gen)
        if seq == 0:  # only tag rows changed: the BM25 text is current
            return tdir, None
        try:
            overlay = self._tantivy_overlay_at(tdir, gen, seq)
        except Exception:  # noqa: BLE001 - FTS5 still answers the query
            log.warning("BM25 overlay failed; using FTS5", exc_info=True)
            self.__dict__.pop("_tantivy_overlay", None)
            return None
        return None if overlay is None else (tdir, overlay)

    def _tantivy_overlay_at(self, tdir: str, gen: int, seq: int) -> Any:
        """The overlay for index build ``gen``, caught up to log row ``seq``."""
        from .storage import sidecars as _sc
        lock = self.__dict__.setdefault("_tantivy_overlay_lock", threading.Lock())
        with lock:
            cached = self.__dict__.get("_tantivy_overlay")
            if cached is not None and cached[:2] == (tdir, gen):
                overlay, done = cached[2], cached[3]
            else:
                overlay, done = None, 0
            if overlay is not None and done >= seq:
                return overlay
            conn = self.read_conn
            changed = [r[0] for r in conn.execute(
                "SELECT DISTINCT gene_id FROM sidecar_delta WHERE gen >= ? AND seq > ? "
                "AND seq <= ? LIMIT ?",
                (gen, done, seq, _sc.OVERLAY_MAX_DOCS + 1),
            ).fetchall()]
            if len(changed) > _sc.OVERLAY_MAX_DOCS or (
                    overlay is not None
                    and len(overlay) + len(changed) > _sc.OVERLAY_MAX_DOCS
                    and conn.execute(
                        "SELECT COUNT(*) FROM (SELECT DISTINCT gene_id FROM sidecar_delta "
                        "WHERE gen >= ? LIMIT ?)",
                        (gen, _sc.OVERLAY_MAX_DOCS + 1)).fetchone()[0] > _sc.OVERLAY_MAX_DOCS):
                return None
            if overlay is None:
                overlay = _native.new_bm25_overlay(tdir)
            docs: List[Tuple[str, str, str, str]] = []
            for i in range(0, len(changed), _IN_BATCH_SIZE):
                batch = changed[i:i + _IN_BATCH_SIZE]
                docs.extend(tuple(r) for r in conn.execute(
                    "SELECT gene_id, COALESCE(content, ''), COALESCE(complement, ''), "
                    "COALESCE(source_id, '') FROM genes "
                    f"WHERE gene_id IN ({','.join('?' * len(batch))})", batch,
                ).fetchall())
            overlay.apply(changed, docs)
            self._tantivy_overlay = (tdir, gen, overlay, seq)
            return overlay

    def _tantivy_search(
        self, source: Tuple[str, Any], terms: List[str], limit: int,
    ) -> Optional[List[Tuple[str, float]]]:
        """``[(gene_id, -score)]`` from a ``_tantivy_source``; None = use FTS5."""
        tdir, overlay = source
        if overlay is None:
            return _native.bm25_search(tdir, terms, limit, **self._tantivy_boost_kwargs())
        try:
            return overlay.search(list(terms), int(limit), **self._tantivy_boost_kwargs())
        except Exception:  # noqa: BLE001 - FTS5 still answers the query
            log.warning("BM25 overlay search failed; using FTS5", exc_info=True)
            return None

    def _tag_clean_key(self) -> Optional[Tuple[int, int, int, int]]:
        """Current snapshot key, or None when it cannot be read (caller falls back)."""
        lock = self.__dict__.get("_tag_snap_lock")
        conn = self.__dict__.get("_tag_snap_conn")
        if lock is None or conn is None:
            return None
        with lock:
            conn = self.__dict__.get("_tag_snap_conn")
            if conn is None:
                return None
            try:
                return self._tag_clean_key_locked(conn)
            except sqlite3.Error:
                return None

    def _rebuild_tag_snapshot(self) -> None:
        lock = self.__dict__.setdefault("_tag_snap_lock", threading.Lock())
        with lock:
            conn = self.__dict__.get("_tag_snap_conn")
            if conn is None:
                return
            try:
                self._rebuild_tag_snapshot_locked(conn)
            except sqlite3.Error:
                log.warning("tag clean snapshot rebuild failed", exc_info=True)

    def _rebuild_tag_snapshot_locked(
        self, conn: sqlite3.Connection,
    ) -> Optional[Tuple[int, int, int, int]]:
        from .storage.ddl import TAG_CLEAN_GEN_TRIGGERS, TAGIDX_TRIGGERS

        self._tag_snap_rebuilds = getattr(self, "_tag_snap_rebuilds", 0) + 1
        # The key is read INSIDE the read transaction, with the data: both
        # come from one database snapshot, so a commit can never make the
        # stored key newer than the data it describes.
        conn.execute("BEGIN")
        try:
            key = self._tag_clean_key_locked(conn)
            have = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'trigger'")}
            # No counter, or a missing trigger: writes would not bump the key,
            # so the snapshot could go stale unseen. Never clean.
            untracked = key[1] < 0 or not set(TAG_CLEAN_GEN_TRIGGERS) <= have
            # Cold documents (chromatin NULL or >= HETEROCHROMATIN) are listed
            # and excluded by the tiers, up to a cap; gene_id order (BINARY,
            # which is also Python's str order for these ids).
            cap = _tag_clean_max_excluded()
            excluded: Tuple[str, ...] = ()
            too_many = False
            if not untracked:
                excluded = tuple(r[0] for r in conn.execute(
                    "SELECT gene_id FROM genes "
                    "WHERE chromatin IS NULL OR chromatin >= ? "
                    "ORDER BY gene_id LIMIT ?",
                    (int(ChromatinState.HETEROCHROMATIN), cap + 1),
                ))
                too_many = len(excluded) > cap
            # Orphan postings still turn the fast path off: the tag index
            # sidecar does not hold them, so its per-term document counts
            # would differ from the validating path's.
            orphan = 1 if (untracked or too_many) else conn.execute(
                "SELECT EXISTS(SELECT 1 FROM "
                "(SELECT DISTINCT gene_id FROM promoter_index) p "
                "WHERE NOT EXISTS (SELECT 1 FROM genes g WHERE g.gene_id = p.gene_id))"
            ).fetchone()[0]
        finally:
            conn.execute("COMMIT")
        clean = not untracked and not too_many and not orphan
        # The sidecar is trusted only while its dirty triggers exist.
        ix_tracked = set(TAGIDX_TRIGGERS) <= have
        self._tag_snap = (key, clean, ix_tracked, excluded if clean else ())
        return key if clean else None

    def _tag_clean_excluded_for(self, key: Optional[Tuple[int, ...]]) -> Optional[Tuple[str, ...]]:
        """The cold documents the tag tiers must exclude under snapshot ``key``
        (``()`` when none), or None when ``key`` is not the current clean
        snapshot (the caller then validates)."""
        snap = self.__dict__.get("_tag_snap")
        if key is None or snap is None or snap[0] != key or not snap[1]:
            return None
        return snap[3] if len(snap) > 3 else ()

    def _close_tag_snapshot(self) -> None:
        lock = self.__dict__.get("_tag_snap_lock")
        conn = self.__dict__.get("_tag_snap_conn")
        if conn is None:
            return
        if lock is not None:
            conn.interrupt()  # abort a running rebuild; it holds the lock
            lock.acquire()
        try:
            conn.close()
        except sqlite3.Error:
            pass
        finally:
            self._tag_snap_conn = None
            self._tag_snap = None
            if lock is not None:
                lock.release()

    @staticmethod
    def _tag_prefix_bounds(query_terms: List[str]) -> List[Tuple[str, str]]:
        """The Tier-2 ``[lo, hi)`` tag range per query term (duplicates kept).

        Shared by the prefix SQL and the tag index sidecar reader.
        """
        out: List[Tuple[str, str]] = []
        for t in query_terms:
            lo = t.lower()
            # "next prefix" upper bound: increment the last char so every
            # suffix (including astral-plane chars) stays inside the range.
            hi = lo[:-1] + chr(ord(lo[-1]) + 1) if lo else "￿"
            out.append((lo, hi))
        return out

    def _tag_prefix_sql(
        self,
        query_terms: List[str],
        party_filter: str = "",
        party_params: tuple = (),
        prefilter_clause: str = "",
        prefilter_params: tuple = (),
        *,
        join_genes: bool = True,
    ) -> Tuple[str, tuple]:
        """Build the Tier-2 prefix-tag query (SQL, params).

        ``join_genes=False`` (tag clean fast path): drop the ``genes`` join and
        its validity clause. Only legal when the store snapshot has no cold
        genes and no orphan postings and there is no party filter or
        prefilter; the rows (and their gene_id order) are then identical.

        2026-08-03 ERB fix: the legacy form (genes JOIN promoter_index
        WHERE OR-of-LIKEs) planned as SCAN genes + one idx_promoter_gene
        probe per gene, evaluating every LIKE against every tag — 35-44s
        at 829k genes, and ANALYZE does NOT flip the plan. This form
        drives one covering-index range scan per prefix (UNION ALL keeps
        the per-tag multiplicity COUNT depends on) and joins genes only
        for the matched ids. Semantics pinned by
        test_tag_prefix_semantics_pinned.
        """
        # Range predicates, NOT LIKE: with the default
        # case_sensitive_like=OFF, LIKE cannot use a BINARY-collation
        # index and each branch degraded to a full covering-index SCAN
        # (6.2s at 100k genes / 2.4M tag rows). tag_value >= lo AND
        # tag_value < hi is a true index range SEARCH. Tags are
        # ingest-normalized to lowercase (verified 0 mixed-case rows on
        # dogfood and every ERB bed), so lowercasing the query term
        # preserves LIKE's case-insensitive matching.
        branches = [
            "SELECT gene_id, tag_value FROM promoter_index "
            "WHERE tag_value >= ? AND tag_value < ?"
            for _ in query_terms
        ]
        # SQLITE_LIMIT_COMPOUND_SELECT (500) caps the members of ONE
        # compound SELECT; past it the whole query raised OperationalError
        # (BEIR ArguAna / RepoBench-R long queries). Over the limit, wrap
        # each run of <=500 branches in a subquery and UNION ALL those —
        # same rows, same multiplicity, same param order. At or under the
        # limit the SQL stays byte-identical to the flat form.
        while len(branches) > _COMPOUND_SELECT_LIMIT:
            branches = [
                "SELECT gene_id, tag_value FROM ("
                + " UNION ALL ".join(branches[i:i + _COMPOUND_SELECT_LIMIT])
                + ")"
                for i in range(0, len(branches), _COMPOUND_SELECT_LIMIT)
            ]
        sub = " UNION ALL ".join(branches)
        bounds: List[str] = [b for pair in self._tag_prefix_bounds(query_terms) for b in pair]
        if not join_genes:
            if party_filter.strip() or prefilter_clause.strip():
                raise ValueError("join_genes=False needs no party filter or prefilter")
            return (
                f"SELECT gene_id, COUNT(tag_value) AS match_count "
                f"FROM ({sub}) GROUP BY gene_id",
                tuple(bounds),
            )
        # CROSS JOIN is SQLite's documented ordering hint: it pins the
        # aggregated tag matches as the outer loop so genes is one PK
        # lookup per MATCHED id. A plain JOIN let the planner flatten and
        # drive from SCAN genes again (caught by
        # test_tag_prefix_drives_promoter_index).
        sql = (
            f"SELECT g.gene_id, p.match_count AS match_count "
            f"FROM (SELECT gene_id, COUNT(tag_value) AS match_count "
            f"      FROM ({sub}) GROUP BY gene_id) p "
            f"CROSS JOIN genes g ON g.gene_id = p.gene_id "
            f"WHERE g.chromatin < ? {party_filter} {prefilter_clause}"
        )
        params = (
            *bounds,
            int(ChromatinState.HETEROCHROMATIN),
            *party_params,
            *prefilter_params,
        )
        return sql, params

    # ── Issue #341: pre-cap cross-encoder rerank helpers ─────────────────

    def _rerank_effective(self, override: Optional[bool]) -> bool:
        """Resolve the rerank flag for ONE call.

        ``None`` (the default) defers to the store's configured global; an
        explicit bool wins in both directions, so a per-query-class override
        (``[retrieval] rerank_enabled_by_class``, resolved upstream) can turn
        rerank on for a class the global leaves off — and off for a class the
        global leaves on.
        """
        return self._rerank_enabled if override is None else bool(override)

    def _rerank_pool_depth(self) -> int:
        """Candidates the rerank seam may score: the deepest cascade depth when
        the cascade is active for this model, else ``rerank_depth``."""
        if self._cascade_active():
            return int(self._rerank_cascade_depths[-1])
        return self._rerank_depth

    def _cascade_active(self) -> bool:
        return bool(self._rerank_cascade_depths) and self._rerank_model != COVERAGE_RERANK_MODEL

    def _rerank_pair_texts(
        self, query_text: str, docs: "List[Gene]", pass_idx: int = 0
    ) -> "Optional[List[str]]":
        """Pair texts for ``rerank_pair_text = "query_window"``; ``None`` = #341 form."""
        if self._rerank_pair_text != "query_window":
            return None
        from .retrieval.xenc_cascade import (
            cascade_pair_text, query_terms, window_chars_for_pass,
        )
        terms = query_terms(query_text)
        win = window_chars_for_pass(pass_idx)
        return [cascade_pair_text(d, terms, win) for d in docs]

    def _score_cascade(
        self, query_text: str, head_ids: "List[str]"
    ) -> "Tuple[List[Gene], Optional[List[float]], int, int]":
        """Depth-cascade scoring of ``head_ids`` (already cut to the pool depth).

        Returns ``(scored_docs, scores, scored_prefix_len, passes)``. Bodies are
        loaded slice by slice, so a confident first pass loads only that slice.
        Unloadable ids are skipped (they keep their fused slots in the caller).
        ``scores`` is ``None`` when nothing could be scored.
        """
        from .retrieval.xenc_cascade import run_cascade

        docs: List[Gene] = []

        def score_slice(a: int, b: int, pass_idx: int) -> "Optional[List[float]]":
            try:
                got = self._load_genes_by_ids(head_ids[a:b])
            except Exception:
                log.warning("cascade candidate load failed; stopping cascade", exc_info=True)
                return None
            slice_docs = [got[g] for g in head_ids[a:b] if g in got]
            scores = self._score_rerank(
                query_text, slice_docs,
                texts=self._rerank_pair_texts(query_text, slice_docs, pass_idx),
            ) if slice_docs else []
            if scores is None:
                return None
            docs.extend(slice_docs)
            # run_cascade wants one score per slice position; unloadable ids
            # get -inf (they never win the gate and are not reordered).
            by_id = {d.gene_id: s for d, s in zip(slice_docs, scores)}
            return [by_id.get(g, float("-inf")) for g in head_ids[a:b]]

        res = run_cascade(
            len(head_ids), self._rerank_cascade_depths, self._rerank_cascade_tau, score_slice,
        )
        if res.scored == 0:
            return [], None, 0, 0
        pos = {g: i for i, g in enumerate(head_ids[: res.scored])}
        scores = [res.scores[pos[d.gene_id]] for d in docs]
        return docs, scores, res.scored, res.passes

    def _score_rerank(
        self, query_text: str, docs: "List[Gene]", texts: "Optional[List[str]]" = None,
    ) -> "Optional[List[float]]":
        """Score ``docs`` against ``query_text``. ``None`` = fall back.

        Never raises. A missing model, an OOM, a torch import error, or a
        scorer that returns garbage all degrade to the caller's existing
        gate/fused order — retrieval keeps working, one WARNING gets logged,
        and the count invariant is untouched because the caller only ever
        *reorders* with the returned scores.

        The ``rerank_backend`` import is deliberately inside this method:
        importing ``knowledge_store`` must never pull torch/transformers into
        the process of a store that isn't reranking.
        """
        try:
            scorer = self._rerank_scorer
            if scorer is None and self._rerank_model == COVERAGE_RERANK_MODEL:
                # Model-free coverage rerank: full content, docs in fused order.
                from .retrieval.coverage_rerank import coverage_scores
                return coverage_scores(query_text, [d.content or "" for d in docs])
            if texts is None:
                texts = [_rerank_doc_text(d) for d in docs]
            if scorer is None:
                from .backends.rerank_backend import score_pairs
                scores = score_pairs(query_text, texts, model_name=self._rerank_model)
            else:
                scores = scorer(query_text, texts)
            if not isinstance(scores, list) or len(scores) != len(docs):
                log.warning(
                    "rerank scorer returned unusable payload "
                    "(type=%s, len=%s, expected %d); falling back",
                    type(scores).__name__,
                    len(scores) if hasattr(scores, "__len__") else "n/a",
                    len(docs),
                )
                return None
            return [float(s) for s in scores]
        except Exception:
            log.warning(
                "rerank scoring failed; falling back to gate order", exc_info=True
            )
            return None

    def _forget_last_query(self) -> None:
        """Blank everything a query publishes. Runs first in every query, so
        one that leaves early never reports the previous query's values."""
        with self._last_query_scores_lock:
            self.last_query_scores = {}
            self.last_tier_contributions = {}
            self.last_signal_timings = {}
            self.last_pool_total = None
            self.last_ranked_ids = []
            self.last_fused_scores = {}
            self.last_rerank_additive = {}

    @trace_retrieval
    def query_docs(
        self,
        domains: List[str],
        entities: List[str],
        max_genes: int = 8,
        party_id: Optional[str] = None,
        use_harmonic: bool = True,
        use_sr: Optional[bool] = None,
        use_entity_graph: Optional[bool] = None,
        read_only: bool = False,
        query_type: Optional[str] = None,
        rerank_combinator: Optional[str] = None,
        query_text: Optional[str] = None,
        rerank_override: Optional[bool] = None,
        query_scope: Optional[QueryScope] = None,
        retrieval_profile: Optional[RetrievalOverride] = None,
    ) -> List[Gene]:
        """
        Find documents matching the given tags signals.

        ``retrieval_profile`` (per-request profile, retrieval/profiles.py):
        run THIS call with the override's query-time knobs. ``None`` (the
        default) leaves the call on whatever profile is already active in
        this thread (``build_context`` activates one for the whole turn),
        which with no profile anywhere is the construction-time values.

        ``query_text`` / ``rerank_override`` (issue #341, pre-cap
        cross-encoder rerank): when rerank is effective for this call AND
        ``query_text`` is supplied, the post-fusion ranking is widened to
        ``max(limit, rerank_depth)``, the head of that widened order is
        re-scored by a cross-encoder against ``query_text``, and the result is
        cut back to ``limit``. The cut — and therefore the returned document
        COUNT — is unchanged; only which documents fill the slots moves.
        ``query_text`` is a separate parameter (not derived from
        ``domains``/``entities``) because the cross-encoder wants the user's
        raw question, not the expanded keyword bag. Omitting it disables the
        seam entirely.

        ``rerank_combinator`` (issue #255, classifier-gated combinator): a
        per-query override selecting the post-fusion rerank combinator for THIS
        call only. ``None`` (default) falls back to the
        store's configured global ``self._rerank_combinator``, so the default
        path is byte-identical. context_manager derives it from the stage-0
        query classifier's class via the ``[retrieval] rerank_combinator_by_class``
        map; on the sharded path it rides ``**kwargs`` to each shard's
        ``query_docs``. Values are validated at config load.

        ``query_type`` is accepted and ignored. It only scaled the BGE-M3 dense
        term (semantic-wiring arm), which was removed in #593; callers and the
        HTTP request field still pass it.

        Multi-tier retrieval:
            1. Exact tag match (highest confidence)
            2. Prefix tag match — "server" matches "serverconfig" (medium)
            3. FTS5 content search — searches document text directly (fallback)
            4. SEMA semantic retrieval + re-ranking
            5. Harmonic co-activation boost (mutual reinforcement)
            Tiebreaker: access-rate bonus for equal-scored documents

        When party_id is provided, Tiers 1-3 exclude documents attributed
        to OTHER parties (cross-party leakage prevention). Documents with
        NO attribution row (legacy ingests, bridge inbox drops without
        a participant_id) remain retrievable — without this fallback,
        retrieval on an unattributed legacy knowledge store would collapse to
        ~0 hits. Attributed-to-this-party documents do NOT get a retrieval
        bonus here — that is a separate concern handled at a higher
        layer (see roadmap Phase 2c).

        Results are merged with weighted scoring, then expanded via
        co-activation pull-forward. Returns up to max_genes * 2 candidates.
        """
        if retrieval_profile is not None and active_profile() is not retrieval_profile:
            # Re-enter the undecorated body: trace_retrieval already ran once.
            with use_retrieval_profile(retrieval_profile):
                return KnowledgeStore.query_docs.__wrapped__(
                    self, domains, entities, max_genes=max_genes, party_id=party_id,
                    use_harmonic=use_harmonic, use_sr=use_sr,
                    use_entity_graph=use_entity_graph, read_only=read_only,
                    query_type=query_type, rerank_combinator=rerank_combinator,
                    query_text=query_text, rerank_override=rerank_override,
                    query_scope=query_scope,
                )
        self._forget_last_query()
        _measurement = current_retrieval()
        _dump = current_dump()
        domains = self._expand_terms(domains)
        entities = self._expand_terms(entities)

        query_terms = domains + entities
        if _dump is not None:
            _dump.put("query_terms", list(query_terms))
        if not query_terms:
            raise PromoterMismatch("No query terms after expansion")

        # Perf slice 1 (W0.2): per-signal wall-time collector. Every
        # genome-signal histogram observation is mirrored into a per-query
        # {signal: ms} map, published as self.last_signal_timings on return
        # so the pipeline ring / bench receipts can read sub-stage detail
        # over HTTP without an OTel collector.
        _sig_ms: Dict[str, float] = {}

        def _sig(name: str, t0: float) -> None:
            _dt = time.monotonic() - t0
            _sig_ms[name] = _sig_ms.get(name, 0.0) + _dt * 1000.0
            try:
                from .telemetry import genome_signal_histogram
                genome_signal_histogram().record(_dt, {"signal": name})
            except Exception:
                pass

        self._refresh_snapshot()  # See latest WAL state (external thinning, deletes)
        if query_scope is not None and query_scope.deny_all:
            return []
        cur = self.read_conn.cursor()  # Read path — avoids WAL lock contention
        # A party filter that can exclude nothing is dropped here so it does not
        # switch off the tag fast path, the .tagidx sidecar or compact tiers.
        party_id, _party_filter_on = self._party_filter_scope(cur, party_id)
        limit = max_genes * 2
        # A4 / #205: Tier-3 FTS content-search fetch depth. Override (config
        # [retrieval] fts5_candidate_depth) widens ONLY the raw candidate pool
        # pulled into tier scoring; the returned pool and delivery cap below
        # are untouched, so a deeper fetch cannot inflate gold_delivered on its
        # own — only lets a starved gold document ENTER scoring where the tiers
        # can float it into the delivered top-K.
        _fts_fetch_depth = getattr(self, "_fts5_candidate_depth", 0) or (limit * 2)

        # ── BM25 pre-filter (tier-0, 2026-05-08 upgrade) ──────────────
        _prefilter_set: set[str] | None = None
        if self._bm25_prefilter_enabled:
            _prefilter_set = self._bm25_candidate_set(query_terms, self._bm25_prefilter_size)
            log.debug("bm25 prefilter: size=%d result=%s", self._bm25_prefilter_size,
                      len(_prefilter_set) if _prefilter_set is not None else "fallback")

        _prefilter_aliased_clause = ""   # for Tier 1/2 using g.gene_id alias
        _prefilter_bare_clause = ""      # for Tier 3/3.5 without alias
        _prefilter_params: list = []
        if _prefilter_set is not None:
            _prefilter_ids = list(_prefilter_set)[:998]  # SQLite variable limit is 999
            ph = ",".join("?" * len(_prefilter_ids))
            _prefilter_aliased_clause = f" AND g.gene_id IN ({ph})"
            _prefilter_bare_clause = f" AND gene_id IN ({ph})"
            _prefilter_params = _prefilter_ids

        # Document scores: gene_id → float (accumulated across tiers)
        gene_scores: Dict[str, float] = {}

        # Per-tier contribution tracking (parallel to gene_scores).
        # Each accumulation point also writes the contribution to
        # tier_contrib[gid][tier_name]. Surfaced via last_tier_contributions
        # for the activation profiler bench (bench_skill_activation.py).
        tier_contrib: Dict[str, Dict[str, float]] = {}

        # ── Stage 3: Reciprocal Rank Fusion accumulator ────────────
        # Spec: docs/specs/2026-05-08-stage-3-rrf-fusion.md.
        # Every recall/discovery tier calls fuser.add_tier(...) with its
        # (gid, raw_score) ranked list and the operator-tunable
        # post-multiplier weight; the final sort uses the fused scores.
        # gene_scores still accumulates every tier: it is the eligible
        # candidate set (the bm25 shortlist filters it) and feeds the
        # per-tier diagnostics.
        #
        # Re-rank/tiebreaker tiers (sema_boost, authority, party_attr,
        # access_rate) stay ADDITIVE on top of the fused score. Per
        # spec §3 rule of thumb: agreement across recall tiers is the
        # signal RRF retrieves; "is this document authoritative?" is a
        # different question that survives unchanged.
        from .retrieval.fusion import Fuser as _Fuser
        # Issue #260: resolve the effective rank/score gate. rrf_gate_enabled ==
        # False forces the ungated sentinels (0 / 0.0), so the Fuser accumulates
        # bit-for-bit as before — the master switch is what makes this knob
        # default-inert regardless of the two threshold values.
        _gate_top_m, _gate_min_score = self._rrf_gate_params()
        # Compact mode (speed): tag tiers stay in Rust; see
        # _compact_tiers_possible. Decided again below once the native
        # target and the overlap pool are known.
        _compact = self._compact_tiers_possible(
            party_id, _measurement, use_sr, use_entity_graph,
            query_scope=query_scope,
        )
        fuser = _Fuser(
            k=self._rrf_k,
            gate_top_m=_gate_top_m,
            gate_min_score=_gate_min_score,
            lazy=_compact,
        )
        if _dump is not None:
            record_tiers(fuser, _dump)

        # ── Stage 3: re-rank-class additive collector ──────────────
        # The post-fusion additives — sema_boost (gate-only re-rank
        # confidence boost), authority_*, party_attr, access_rate —
        # capture the "is this document authoritative?" signal. Per spec
        # §3 these stay ADDITIVE on top of the fused score, NOT
        # rank-fused. We dual-write them to gene_scores (the candidate
        # accumulator) and to rerank_additive so the sort can
        # trivially compose fused + rerank without re-deriving anything.
        rerank_additive: Dict[str, float] = {}
        # Issue #255 (PR-2): per-class breakdown of the same additives, keyed
        # by rerank class ("authority" / "sema_boost" / "party_attr" /
        # "access_rate" — matching the tier_contrib labels). rerank_additive
        # stays the flat sum (the "additive" combinator reads it); the
        # per-class map lets the fused_tier combinator rank each class
        # independently. Both are dual-written at every rerank writer site.
        rerank_by_class: Dict[str, Dict[str, float]] = {}

        # ── party_id filter clause (reused across Tiers 1-3) ──────
        # Semantics: when party_id is provided, return documents that are
        # EITHER attributed to this party OR have no attribution at all
        # (legacy documents ingested before the registry shipped). This keeps
        # retrieval useful on the predominantly-unattributed current
        # knowledge store — a strict IN(...) clause would collapse to ~0 hits.
        # Cross-party leakage is still prevented: documents attributed to a
        # DIFFERENT party are excluded via the NOT IN sub-select.
        # _party_filter_scope already decided whether another party owns any
        # document; when none does the clause would exclude nothing.
        _party_filter = ""
        _party_params: list = []
        if party_id is not None and _party_filter_on:
            _party_filter = (
                " AND ("
                "g.gene_id IN (SELECT gene_id FROM gene_attribution WHERE party_id = ?)"
                " OR g.gene_id NOT IN (SELECT gene_id FROM gene_attribution)"
                ")"
            )
            _party_params = [party_id]

        # ── Tier 0.5: filename-anchor boost (flag-gated spike) ─────
        # Dewey bench 2026-04-14: filename alone drives retrieval lift;
        # project/module over-constrain once filename pins location.
        # Boosts documents whose filename_stem matches a query term.
        # Flag-off is a no-op. See cymatix_context/filename_anchor.py.
        if getattr(self, "_filename_anchor_enabled", False):
            try:
                from . import filename_anchor as _fa
                # Stage 3: capture which gids the filename_anchor tier
                # contributed to so we can feed the Fuser. The boost
                # helper writes tier_contrib[gid]["filename_anchor"] —
                # we diff before/after to extract the (gid, score) pairs.
                _fa_gids_before = {
                    gid for gid, contribs in tier_contrib.items()
                    if "filename_anchor" in contribs
                }
                _fa.boost_scores(
                    cur.connection,
                    query_terms,
                    gene_scores,
                    tier_contrib,
                    weight=getattr(self, "_filename_anchor_weight", 4.0),
                    party_filter_sql=_party_filter,
                    party_params=tuple(_party_params),
                )
                _fa_ranked: List[Tuple[str, float]] = [
                    (gid, contribs["filename_anchor"])
                    for gid, contribs in tier_contrib.items()
                    if "filename_anchor" in contribs and gid not in _fa_gids_before
                ]
                fuser.add_tier(
                    "filename_anchor",
                    _fa_ranked,
                    weight=getattr(self, "_filename_anchor_weight", 4.0),
                )
            except Exception as exc:
                log.debug("filename_anchor tier skipped: %s", exc)

        # #552 tag-search: start the Tier-2 prefix and Tier-3 FTS MATCH
        # fetches on worker readers now; Tier 1 runs below on ``cur`` and the
        # merges stay at their original positions (see _resolve_overlap).
        # Tag clean fast path: on a store with no cold genes and no orphan
        # postings (snapshot keyed on the tag_clean_gen counter), the tag
        # tiers' per-gene validity check passes for every id; skip it. Never
        # with a party filter or prefilter (they are part of the check). Each
        # tier re-reads the key after its scan and redoes the scan validated
        # if a relevant write landed meanwhile.
        _tag_key = (
            self._tag_clean_snapshot()
            if not _party_filter.strip() and not _prefilter_aliased_clause.strip()
            else None
        )
        # The snapshot's cold documents, excluded by the tag tiers; read for
        # this exact key (a concurrent rebuild for another key -> validate).
        _tag_excl = self._tag_clean_excluded_for(_tag_key) if _tag_key is not None else None
        if _tag_excl is None:
            _tag_key = None
        _tag_clean = _tag_key is not None
        _tag_fell_back = False

        def _tag_key_moved() -> bool:
            return self._tag_clean_key() != _tag_key

        if _tag_clean:
            self._tag_fastpath_used = getattr(self, "_tag_fastpath_used", 0) + 1
        # Tag index sidecar: on a clean store unchanged since the sidecar's
        # build, both tag tiers read it instead of promoter_index (identical
        # output). Covered by the same after-scan key re-check.
        _ix_gen = self._tagidx_gen(_tag_key) if _tag_clean else 0
        _ix_path = f"{self.path}.tagidx"
        _ix_hits: List[int] = []
        _tp_sql, _tp_params = self._tag_prefix_sql(
            query_terms,
            _party_filter,
            tuple(_party_params),
            _prefilter_aliased_clause,
            tuple(_prefilter_params),
            # With cold documents to exclude, the SQL prefix scan keeps its
            # validating join (the sidecar reader excludes them itself).
            join_genes=not (_tag_clean and not _tag_excl),
        )
        # Build BM25/FTS terms cleanly from raw query_text when available so
        # tagger plural expansions ("handlings", "includings", "specifys") and
        # duplicate tag terms do not distort BM25 IDF weights or drop raw tokens.
        _fts_terms: List[str] = search_terms(query_text)
        if not _fts_terms:
            _fts_terms = list(dict.fromkeys(t for t in query_terms if len(t) > 2))
        _fts_df_cap_env = os.environ.get("CYMATIX_FTS_DF_CAP", "").strip()
        if _fts_df_cap_env and _fts_terms:
            try:
                _fts_df_cap = float(_fts_df_cap_env)
            except ValueError:
                _fts_df_cap = 0.0
            if 0.0 < _fts_df_cap < 1.0:
                _uniq_ft = list(dict.fromkeys(_fts_terms))
                _df_ph = ",".join("?" * len(_uniq_ft))
                try:
                    _corpus_n = max(self.corpus_size(), 1)
                    _max_df = int(_corpus_n * _fts_df_cap)
                    _df_rows = cur.execute(
                        f"SELECT tag_value, COUNT(*) FROM promoter_index "
                        f"WHERE tag_value IN ({_df_ph}) GROUP BY tag_value",
                        tuple(_uniq_ft),
                    ).fetchall()
                    _df_map = {r[0]: r[1] for r in _df_rows}
                    _kept = [t for t in _uniq_ft if _df_map.get(t, 0) <= _max_df]
                    if _kept:
                        _fts_terms = _kept
                    else:
                        # Safety fallback: never empty the FTS query if every term is common.
                        _fts_terms = sorted(_uniq_ft, key=lambda t: _df_map.get(t, 0))[:3]
                except Exception:
                    pass
        _fts_query = " OR ".join(f'"{t}"' for t in _fts_terms)
        # Long-query FTS5 escape & optional shortlist rescue switches.
        _env_rescue_min = os.environ.get("CYMATIX_SHORTLIST_RESCUE_MIN_TERMS")
        _rescue_min_terms = (
            int(_env_rescue_min or "0")
            if _env_rescue_min is not None
            else (self._long_query_fts5_min_terms if self._long_query_fts5_fallback else 0)
        )
        _rescue_tag_cap = int(os.environ.get("CYMATIX_SHORTLIST_RESCUE_TAG_CAP", "0") or "0")
        _rescue_fts_depth = int(os.environ.get("CYMATIX_SHORTLIST_RESCUE_FTS_DEPTH", "0") or "0")
        _env_fts5_fb = os.environ.get("CYMATIX_SHORTLIST_RESCUE_FTS5_FALLBACK")
        _rescue_fts5_fallback = (
            _env_fts5_fb.strip().lower() in ("1", "true", "on", "yes")
            if _env_fts5_fb is not None
            else self._long_query_fts5_fallback
        )
        _rescue_triggered = _rescue_min_terms > 0 and len(_fts_terms) >= _rescue_min_terms
        _eff_shortlist_size = (
            max(self._bm25_shortlist_size, _rescue_fts_depth)
            if (_rescue_triggered and _rescue_fts_depth > 0)
            else self._bm25_shortlist_size
        )
        if _rescue_triggered and _rescue_fts_depth > 0:
            _fts_fetch_depth = max(_fts_fetch_depth, _rescue_fts_depth)
        if _rescue_triggered and _rescue_tag_cap > 0:
            # Need materialized pre-shortlist tag scores to rescue top-K tag hits.
            _compact = False

        _fts_sql = _fts_match_sql(_prefilter_bare_clause)
        # #552: when bm25_shortlist is enabled (without prefilter), it runs the
        # exact same unfiltered genes_fts MATCH query as Tier 3. Fetch
        # max(_fts_fetch_depth, _eff_shortlist_size) rows once in Tier 3 and
        # slice for both consumers, eliminating a duplicate full-corpus FTS5 scan.
        _shortlist_can_reuse = (
            getattr(self, "_bm25_shortlist_enabled", False)
            and not self._bm25_prefilter_enabled
            and self._fts_available
            and isinstance(_eff_shortlist_size, int)
            and 0 < _eff_shortlist_size <= 0x7FFF_FFFF_FFFF_FFFF
        )
        _fts_sql_limit = (
            max(_fts_fetch_depth, _eff_shortlist_size)
            if _shortlist_can_reuse else _fts_fetch_depth
        )
        _fts_params = (_fts_query, *_prefilter_params, _fts_sql_limit)
        _shortlist_fts_rows: Optional[list] = None
        _tp_weight = self._tag_prefix_weight
        _native_target = self._native_scan_target()
        _tier_pool = self._tier_overlap_pool()
        if _native_target is None or _tier_pool is None or not (self._fts_available and _fts_query):
            _compact = False

        def _fetch_tag_prefix(conn_getter, sql: str = "", params: tuple = ()) -> Any:
            if not sql and _ix_gen:
                ix = _native.tagidx_prefix(
                    _ix_path, _ix_gen, self._tag_prefix_bounds(query_terms), _tp_weight,
                    handle=_compact, exclude=_tag_excl or (),
                )
                if ix is not None:
                    _ix_hits.append(1)
                    return ix
            if not sql:
                sql, params = _tp_sql, _tp_params
            if _native_target is not None:
                scored = _native.tag_prefix_scan(
                    _native_target[0], sql, params, _tp_weight, _native_target[1],
                    handle=_compact,
                )
                if scored is not None:
                    return scored
            return [
                (r["gene_id"], r["match_count"] * _tp_weight)
                for r in conn_getter().execute(sql, params).fetchall()
            ]

        _tantivy_src: Optional[Tuple[str, Any]] = (
            self._tantivy_source(_native_target[0], _tag_key)
            if (_native_target is not None and not (_rescue_triggered and _rescue_fts5_fallback))
            else None
        )

        _filing_scope_ids: Optional[set] = None
        _env_fs = os.environ.get("CYMATIX_FILING_SCOPE")
        _use_filing_scope = (
            _env_fs.strip().lower() in ("1", "true", "on", "yes")
            if _env_fs is not None
            else self._filing_scope_enabled
        )
        if query_text and _use_filing_scope:
            from .scoring.filing_scope import resolve_filing_scope_gene_ids
            _filing_scope_ids = resolve_filing_scope_gene_ids(self, query_text)

        # #620: a long query's title line, scored again on top of the full query.
        _title_weight = self._query_title_weight
        _title_terms = (
            query_title_terms(query_text, _fts_terms, self._query_title_min_terms)
            if _title_weight > 0 and query_text else []
        )
        if _dump is not None:
            _dump.put("fts_terms", list(_fts_terms))
            _dump.put("title_terms", list(_title_terms))

        def _tantivy_hits(n: int):
            if not _title_terms:
                return self._tantivy_search(_tantivy_src, _fts_terms, n)
            found = [
                self._tantivy_search(_tantivy_src, terms, max(n, TITLE_FETCH_DEPTH))
                for terms in (_fts_terms, _title_terms)
            ]
            if found[0] is None or found[1] is None:
                return None
            return fuse_title_hits(found[0], found[1], _title_weight, n)

        def _run_fts_fetch(conn):
            if _tantivy_src is not None:
                _fetch_n = max(_fts_sql_limit, self._bm25_prefilter_size) if _prefilter_set is not None else _fts_sql_limit
                if _filing_scope_ids is not None:
                    _fetch_n = max(_fetch_n, 2000)
                hits = _tantivy_hits(_fetch_n)
                if hits is not None:
                    if _filing_scope_ids is not None:
                        _scoped_hits = [(g, s) for g, s in hits if g in _filing_scope_ids]
                        if _scoped_hits:
                            hits = _scoped_hits
                    if _prefilter_set is not None:
                        hits = [(g, s) for g, s in hits if g in _prefilter_set][:_fts_sql_limit]
                    else:
                        hits = hits[:_fts_sql_limit]
                    return [{"gene_id": gid, "rank": neg_score} for gid, neg_score in hits]
            if _filing_scope_ids is not None and len(_filing_scope_ids) <= 2000:
                _fmarks = ",".join("?" * len(_filing_scope_ids))
                _scoped_rows = conn.execute(
                    f"SELECT gene_id, rank FROM genes_fts "
                    f"WHERE genes_fts MATCH ? AND gene_id IN ({_fmarks}) "
                    f"ORDER BY rank LIMIT ?",
                    (_fts_query, *sorted(_filing_scope_ids), _fts_sql_limit),
                ).fetchall()
                if _scoped_rows:
                    return _scoped_rows
            if _title_terms:
                _title_query = " OR ".join(f'"{t}"' for t in _title_terms)
                _depth = max(_fts_sql_limit, TITLE_FETCH_DEPTH)
                _full, _title = (
                    [(r["gene_id"], r["rank"])
                     for r in conn.execute(_fts_sql, (q, *_prefilter_params, _depth)).fetchall()]
                    for q in (_fts_query, _title_query)
                )
                return [
                    {"gene_id": gid, "rank": rank}
                    for gid, rank in fuse_title_hits(_full, _title, _title_weight, _fts_sql_limit)
                ]
            return conn.execute(_fts_sql, _fts_params).fetchall()

        _fts_fut = (
            self._tier_submit(_tier_pool, _run_fts_fetch)
            if self._fts_available and _fts_query else None
        )
        _tp_fut = None
        if _tier_pool is not None:
            try:
                _tp_fut = _tier_pool.submit(
                    bind_active_profile(_fetch_tag_prefix), lambda: self.read_conn)
            except RuntimeError:
                _tp_fut = None

        # ── Tier 1: exact tag match (weight: tag_exact_weight) ────
        _tag_exact_t0 = time.monotonic()
        placeholders = ",".join("?" * len(query_terms))
        _postings: Optional[Dict[str, List[str]]] = None
        _native_term_df: Optional[Dict[str, int]] = None
        _native_lex_anchor: Optional[List[Tuple[str, float]]] = None
        _native_lex_total_est: int = 0

        # #552 ABI v7 fast path: stream rows_sql once in Rust, sort integer-interned
        # gene_ids, validate against genes in contiguous 500-id batches (optionally
        # parallel), and score both tag_exact (including tag_idf + tag_df_cap) and
        # lex_anchor in dense Vecs.
        _fused_tag_res = None
        if _native_target is not None and query_terms:
            _uniq_t = sorted(set(query_terms))
            (_r_sql, _), (_r_p, _) = self._tag_postings_sql(
                _uniq_t, _party_filter, tuple(_party_params),
                _prefilter_aliased_clause, tuple(_prefilter_params),
            )
            _vp_sql = (
                f"SELECT g.gene_id FROM genes g "
                f"WHERE g.chromatin < ? {_party_filter} {_prefilter_aliased_clause} "
                f"AND g.gene_id IN ("
            )
            _vp_params = (
                int(ChromatinState.HETEROCHROMATIN),
                *_party_params, *_prefilter_params,
            )
            _native_lex_total_est = max(self.corpus_size(), 100)

            def _tag_exact_scan(skip: bool):
                if skip and _ix_gen:
                    ix = _native.tagidx_exact_and_lex(
                        _ix_path, _ix_gen, query_terms, self._tag_exact_weight,
                        self._lex_anchor_weight, _native_lex_total_est,
                        tag_idf_enabled=self._tag_idf_enabled,
                        tag_df_cap=self._tag_df_cap, handles=_compact,
                        exclude=_tag_excl or (),
                    )
                    if ix is not None:
                        _ix_hits.append(1)
                        return ix
                return _native.tag_exact_and_lex_scan(
                    _native_target[0], _r_sql, _r_p, _vp_sql, _vp_params,
                    query_terms, self._tag_exact_weight, self._lex_anchor_weight,
                    _native_lex_total_est, _native_target[1],
                    batch=_IN_BATCH_SIZE,
                    tag_idf_enabled=self._tag_idf_enabled,
                    tag_df_cap=self._tag_df_cap,
                    handles=_compact,
                    skip_validation=skip,
                    exclude=(_tag_excl or ()) if skip else (),
                )

            _fused_tag_res = _tag_exact_scan(_tag_clean)
            if _tag_clean and _fused_tag_res is not None and _tag_key_moved():
                _tag_fell_back = True
                _fused_tag_res = _tag_exact_scan(False)

        # Compact mode: the tag tiers' pairs stay in Rust as NativeTier
        # handles; only shortlisted documents are copied into gene_scores /
        # tier_contrib (at Tier 3, once the shortlist is known).
        _te_handle = _tp_handle = _lex_handle = None
        if _compact and _fused_tag_res is not None:
            _te_handle, _lex_handle = _fused_tag_res
            _tag_exact_ranked = None
        elif _compact:
            _compact = False

        if _te_handle is not None:
            pass
        elif _fused_tag_res is not None:
            _tag_exact_ranked, _native_lex_anchor = _fused_tag_res
            for _gid, tag_score in _tag_exact_ranked:
                gene_scores[_gid] = tag_score
                tier_contrib.setdefault(_gid, {})["tag_exact"] = tag_score
        else:
            # perf/tier-sql: ONE posting fetch shared by Tier 1 and the lexical
            # anchor (genes probed per distinct gene, not per posting row).
            _postings, _native_term_df = self._tag_postings_with_df(
                cur, query_terms, _party_filter, tuple(_party_params),
                _prefilter_aliased_clause, tuple(_prefilter_params),
            )
            _effective_terms = list(query_terms)
            if self._tag_df_cap > 0.0:
                # #327 iteration 2: membership relief. Tags covering more than
                # cap×N genes are index noise, not signal — they are removed
                # from the tier's term set entirely, so flood-tied genes whose
                # only match was the flooded tag drop out of the tier instead
                # of staying tied at a scaled score (the measured failure of
                # IDF scaling under RRF).
                _cap_df_rows = cur.execute(
                    f"""
                    SELECT tag_value, COUNT(DISTINCT gene_id) AS df
                    FROM promoter_index
                    WHERE tag_value IN ({placeholders})
                    GROUP BY tag_value
                    """,
                    tuple(query_terms),
                ).fetchall()
                _cap_n = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
                if _cap_n > 0:
                    _flooded = {r["tag_value"] for r in _cap_df_rows
                                if r["df"] / _cap_n > self._tag_df_cap}
                    if _flooded:
                        _effective_terms = [t for t in query_terms
                                            if t not in _flooded]
            if not _effective_terms:
                _tag_exact_ranked = []
            elif self._tag_idf_enabled:
                # Issue #327: per-tag selectivity scaling. A tag on 25%+ of
                # the corpus ('cymatix' on 1,596/6,276 genes — the verified
                # tag-flood mechanism, docs/benchmarks/2026-07-31-tagger-ab-
                # tag-flood.md) contributes ~0 instead of a full weight;
                # df=1 tags contribute the full weight. Scale, don't drop.
                _eff_placeholders = ",".join("?" * len(_effective_terms))
                _df_rows = cur.execute(
                    f"""
                    SELECT tag_value, COUNT(DISTINCT gene_id) AS df
                    FROM promoter_index
                    WHERE tag_value IN ({_eff_placeholders})
                    GROUP BY tag_value
                    """,
                    tuple(_effective_terms),
                ).fetchall()
                _n_genes = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
                _log_n = math.log(_n_genes) if _n_genes > 1 else 1.0
                _idf = {
                    r["tag_value"]: (
                        math.log(_n_genes / r["df"]) / _log_n
                        if _n_genes > 1 and r["df"] >= 1 else 1.0
                    )
                    for r in _df_rows
                }
                _idf_scores: Dict[str, float] = {}
                for _t in sorted(set(_effective_terms)):
                    _w = _idf.get(_t, 1.0) * self._tag_exact_weight
                    for _gid in _postings.get(_t, ()):
                        _idf_scores[_gid] = _idf_scores.get(_gid, 0.0) + _w
                _tag_exact_ranked = sorted(
                    _idf_scores.items(), key=lambda kv: kv[1], reverse=True
                )
                for gid, tag_score in _tag_exact_ranked:
                    gene_scores[gid] = tag_score
                    tier_contrib.setdefault(gid, {})["tag_exact"] = tag_score
            else:
                _match_counts: Dict[str, int] = {}
                for _t in set(_effective_terms):
                    for _gid in _postings.get(_t, ()):
                        _match_counts[_gid] = _match_counts.get(_gid, 0) + 1

                _tag_exact_ranked = []  # Stage 3 RRF
                # gene_id ascending == the legacy GROUP BY g.gene_id order.
                for _gid in sorted(_match_counts):
                    # #202: tag_exact_weight (default 3.0 == legacy literal).
                    tag_score = _match_counts[_gid] * self._tag_exact_weight
                    gene_scores[_gid] = tag_score
                    tier_contrib.setdefault(_gid, {})["tag_exact"] = tag_score
                    _tag_exact_ranked.append((_gid, tag_score))
        # Stage 3: count tier — rank by raw score (= match_count ×
        # tag_exact_weight)
        # which is monotone in match_count, so the rank order matches
        # the spec's "rank by match_count descending" rule (§4).
        if _te_handle is not None:
            fuser.add_tier_native("tag_exact", _te_handle, weight=self._tag_exact_weight)
        else:
            fuser.add_tier("tag_exact", _tag_exact_ranked, weight=self._tag_exact_weight)
        _sig("tag_exact", _tag_exact_t0)

        def _materialize_tag_exact() -> None:
            """Leave compact mode: replay Tier 1 as the materialized path does."""
            nonlocal _te_handle, _lex_handle, _native_lex_anchor
            if _te_handle is None:
                return
            for _gid, _ts in _te_handle.to_list():
                gene_scores[_gid] = _ts
                tier_contrib.setdefault(_gid, {})["tag_exact"] = _ts
            _native_lex_anchor = _lex_handle.to_list()
            _te_handle = _lex_handle = None

        # ── Tier 2: prefix tag match (weight: tag_prefix_weight) ───
        # "server" matches "serverconfig", "server_api", etc.
        _tag_prefix_t0 = time.monotonic()
        _tag_prefix_ranked = _resolve_overlap(
            _tp_fut, lambda: _fetch_tag_prefix(lambda: cur))
        if _tag_clean and (_tag_fell_back or _tag_key_moved()):
            _tag_fell_back = True
            _tp_v_sql, _tp_v_params = self._tag_prefix_sql(query_terms)
            _tag_prefix_ranked = _fetch_tag_prefix(
                lambda: cur, _tp_v_sql, _tp_v_params)
        if _tag_fell_back:
            self._tag_fastpath_fallbacks = getattr(self, "_tag_fastpath_fallbacks", 0) + 1
        elif _ix_hits:
            self._tagidx_used = getattr(self, "_tagidx_used", 0) + 1

        def _apply_tag_prefix(pairs) -> None:
            for gid, prefix_score in pairs:
                gene_scores[gid] = gene_scores.get(gid, 0) + prefix_score
                tier_contrib.setdefault(gid, {})["tag_prefix"] = prefix_score

        if not isinstance(_tag_prefix_ranked, list):
            if _te_handle is not None:
                _tp_handle = _tag_prefix_ranked
                _tag_prefix_ranked = None
                fuser.add_tier_native(
                    "tag_prefix", _tp_handle, weight=self._tag_prefix_weight)
            else:
                _tag_prefix_ranked = _tag_prefix_ranked.to_list()
        if _tag_prefix_ranked is not None:
            if _te_handle is not None:
                # Tier 1 stayed in Rust but Tier 2 fell back to Python.
                _materialize_tag_exact()
                _compact = False
            _apply_tag_prefix(_tag_prefix_ranked)
            fuser.add_tier("tag_prefix", _tag_prefix_ranked, weight=self._tag_prefix_weight)
        _sig("tag_prefix", _tag_prefix_t0)

        def _leave_compact() -> None:
            """Materialize both tag tiers into gene_scores / tier_contrib."""
            nonlocal _compact, _tp_handle
            _materialize_tag_exact()
            if _tp_handle is not None:
                _apply_tag_prefix(_tp_handle.to_list())
                _tp_handle = None
            _compact = False

        # Compact mode: settle the shortlist now (Tier 3 reuses these rows).
        _fts_prefetched: Optional[Tuple[Optional[list], Optional[BaseException]]] = None
        _compact_hits: set = set()
        _compact_ids: List[str] = []
        if _compact:
            try:
                _fts_prefetched = (
                    _resolve_overlap(_fts_fut, lambda: _run_fts_fetch(cur)), None)
            except Exception as _fts_exc:  # re-raised inside Tier 3's handler
                _fts_prefetched = (None, _fts_exc)
            _cp_rows = _fts_prefetched[0]
            _cp_union = _native.tier_union_len(
                [h for h in (_te_handle, _tp_handle) if h is not None])
            _bind_limit = _sqlite_variable_limit(getattr(cur, "connection", None))
            # Ids copied out of the handles: everything the shortlist or the
            # FTS tier can touch, plus documents an earlier tier (filename
            # anchor) already put in the pool, whose tag scores overwrite /
            # add exactly as in the materialized path.
            _cp_ids = list(dict.fromkeys(
                list(gene_scores)
                + [r["gene_id"] for r in (_cp_rows or [])[:max(
                    _fts_fetch_depth, _eff_shortlist_size)]]
            ))
            if (not _cp_rows
                    or self._shortlist_scope_set(
                        _cp_rows[:_eff_shortlist_size], query_terms) is None
                    or 2 * _cp_union <= _bind_limit
                    or max(self.corpus_size(), 100) < _cp_union + len(_cp_ids)):
                # The shortlist might not filter, the pool is small enough
                # for Tier 5 to read it, or lex_anchor's IDF total could move:
                # take the materialized path.
                _leave_compact()
            else:
                _te_hits = _ordered_hits(_te_handle, _cp_ids)
                _tp_hits = _ordered_hits(_tp_handle, _cp_ids) if _tp_handle is not None else []
                for _gid, _ts in _te_hits:
                    gene_scores[_gid] = _ts
                    tier_contrib.setdefault(_gid, {})["tag_exact"] = _ts
                _apply_tag_prefix(_tp_hits)
                _compact_hits = {g for g, _ in _te_hits} | {g for g, _ in _tp_hits}
                _compact_ids = _cp_ids

        # ── Tier 3: FTS5 content search (cap: 2.0 × fts5_weight) ───
        if self._fts_available:
            # Build FTS5 query: OR-join all terms
            _fts5_t0 = time.monotonic()
            if _fts_query:
                try:
                    if _fts_prefetched is not None:
                        if _fts_prefetched[1] is not None:
                            raise _fts_prefetched[1]
                        _fts_all_rows = _fts_prefetched[0]
                    else:
                        _fts_all_rows = _resolve_overlap(
                            _fts_fut,
                            lambda: _run_fts_fetch(cur),
                        )
                    if _shortlist_can_reuse:
                        _shortlist_fts_rows = _fts_all_rows[:_eff_shortlist_size]
                    fts_rows = _fts_all_rows[:_fts_fetch_depth]

                    # Filter by lifecycle tier (batch lookup)
                    if _measurement is not None:
                        _measurement.record(
                            "fts_raw", (r["gene_id"] for r in fts_rows),
                            fetch_depth=_fts_fetch_depth,
                            prefilter_applied=_prefilter_set is not None,
                            scope="bounded_fts_sql_before_lifecycle_and_party_filters",
                        )
                    if fts_rows:
                        fts_ids = [r["gene_id"] for r in fts_rows]
                        fts_ranks = {r["gene_id"]: r["rank"] for r in fts_rows}
                        id_ph = ",".join("?" * len(fts_ids))
                        valid = cur.execute(
                            f"SELECT gene_id FROM genes g "
                            f"WHERE g.gene_id IN ({id_ph}) AND g.chromatin < ?"
                            f" {_party_filter}",
                            (*fts_ids, int(ChromatinState.HETEROCHROMATIN), *_party_params),
                        ).fetchall()
                        valid_ids = {r["gene_id"] for r in valid}
                        if _measurement is not None:
                            _measurement.record("fts_eligible", valid_ids)

                        _fts5_ranked: List[Tuple[str, float]] = []  # Stage 3 RRF
                        for gid in fts_ids:
                            if gid not in valid_ids:
                                continue
                            # FTS5 rank is negative (lower = better match)
                            # Normalize: -rank gives positive. The additive
                            # tier has no leading coefficient -- it adds the
                            # raw BM25 magnitude -- so fts5_weight acts as a
                            # cap-only knob here (#202): cap = 2.0 ×
                            # fts5_weight (default 3.0 -> the legacy 6.0 cap;
                            # was 15*3=45 — drowned out tag matches at 3-9).
                            fts_score = min(-fts_ranks[gid], 2.0 * self._fts5_weight)
                            gene_scores[gid] = gene_scores.get(gid, 0) + fts_score
                            tier_contrib.setdefault(gid, {})["fts5"] = fts_score
                            # Stage 3: feed Fuser with the RAW
                            # negative-bm25 magnitude (-fts_ranks[gid])
                            # rather than the capped value, so the rank
                            # order matches FTS5's true ordering even at
                            # the score-cap saturation point.
                            _fts5_ranked.append((gid, -fts_ranks[gid]))
                        fuser.add_tier("fts5", _fts5_ranked, weight=self._fts5_weight)
                    elif _measurement is not None:
                        _measurement.record("fts_eligible", ())
                except Exception as exc:
                    if _measurement is not None:
                        failed_stage = (
                            "fts_eligible" if _measurement.stages["fts_raw"]["status"] == "captured"
                            else "fts_raw"
                        )
                        _measurement.unavailable(
                            failed_stage, status="failed", reason=type(exc).__name__,
                        )
                    log.warning("FTS5 query failed", exc_info=True)
                finally:
                    _sig("fts5", _fts5_t0)

        if not gene_scores:
            raise PromoterMismatch("Zero genes matched across all tiers")

        # ── Lexical anchoring: IDF-weighted rare-term boost ────────
        # Weight query terms by inverse document frequency — rare terms
        # are stronger discriminators. A document matching "conductor" (3 documents)
        # is much more likely the answer than one matching "biged" (200+ documents).
        # Use the real (memoized) knowledge store size, NOT len(gene_scores) — the
        # latter is the scored-candidate pool and collapses IDF to ~0 on
        # large knowledge stores, nullifying the boost.
        total_genes_est = max(self.corpus_size(), len(gene_scores), 100)
        _lex_anchor_t0 = time.monotonic()
        import math as _math
        # Stage 3: lex_anchor accumulates over multiple query terms.
        # We capture per-document total contribution after the loop and
        # rank-feed it as one tier (a single tier name covering all
        # IDF-anchored documents — same semantics as the existing
        # tier_contrib["lex_anchor"] aggregation).
        # #552: reuse term_df already counted during native tag_postings_scan,
        # or fetch all unique terms in one batched GROUP BY query instead of N
        # serial per-term queries.
        _lex_anchor_ranked: Optional[List[Tuple[str, float]]] = None
        if _lex_handle is not None:
            # Compact: the decision at Tier 2 guaranteed corpus_size() covers
            # the pool, so total_genes_est == _native_lex_total_est here.
            for gid, boost in _ordered_hits(_lex_handle, _compact_ids):
                gene_scores[gid] = gene_scores.get(gid, 0) + boost
                tier_contrib.setdefault(gid, {})["lex_anchor"] = boost
                _compact_hits.add(gid)
        elif (_native_lex_anchor is not None
                and total_genes_est == _native_lex_total_est):
            for gid, boost in _native_lex_anchor:
                gene_scores[gid] = gene_scores.get(gid, 0) + boost
                tier_contrib.setdefault(gid, {})["lex_anchor"] = boost
            _lex_anchor_ranked = _native_lex_anchor
        else:
            if _postings is None:
                _postings, _native_term_df = self._tag_postings_with_df(
                    cur, query_terms, _party_filter, tuple(_party_params),
                    _prefilter_aliased_clause, tuple(_prefilter_params),
                )
            if _native_term_df is not None:
                _la_df = _native_term_df
            else:
                _la_df = {}
                for _ph, _batch in _iter_in_batches(sorted(set(query_terms))):
                    for _tv, _df in cur.execute(
                        f"SELECT tag_value, COUNT(DISTINCT gene_id) "
                        f"FROM promoter_index WHERE tag_value IN ({_ph}) "
                        f"GROUP BY tag_value",
                        _batch,
                    ):
                        _la_df[_tv] = _df
            for term in query_terms:
                term_freq = _la_df.get(term, 0)
                if term_freq == 0:
                    continue
                # IDF boost: rare terms get up to the cap, common terms ~0.5.
                # #202: leading coefficient = lex_anchor_weight (default 1.5 ==
                # legacy literal); the cap scales proportionally at 2.0 × weight
                # (default 3.0 == the legacy cap, which had been lowered from
                # 5.0 to reduce tangential rare-term over-boost).
                idf = _math.log(total_genes_est / term_freq) if term_freq > 0 else 0
                boost = min(idf * self._lex_anchor_weight, 2.0 * self._lex_anchor_weight)
                if boost > 1.0:
                    for gid in _postings.get(term, ()):
                        gene_scores[gid] = gene_scores.get(gid, 0) + boost
                        # Anchor IDF can fire for multiple terms in same query; sum them.
                        tc = tier_contrib.setdefault(gid, {})
                        tc["lex_anchor"] = tc.get("lex_anchor", 0.0) + boost
            # Stage 3: feed accumulated lex_anchor totals into the Fuser.
            # Aggregated total IS the per-document strength of the IDF signal,
            # so ranking by it is the right thing.
            _lex_anchor_ranked = [
                (gid, contribs["lex_anchor"])
                for gid, contribs in tier_contrib.items()
                if "lex_anchor" in contribs
            ]
        if _lex_handle is not None:
            fuser.add_tier_native(
                "lex_anchor", _lex_handle, weight=self._lex_anchor_weight,
            )
        else:
            fuser.add_tier(
                "lex_anchor", _lex_anchor_ranked, weight=self._lex_anchor_weight,
            )
        _sig("lex_anchor", _lex_anchor_t0)

        # Compact: the pool size every pool reader below would have seen.
        _compact_pool_total: Optional[int] = None
        if _compact:
            _compact_pool_total = _native.tier_union_len(
                [h for h in (_te_handle, _tp_handle, _lex_handle) if h is not None]
            ) + sum(1 for g in gene_scores if g not in _compact_hits)

        # ── Authority boosts: distinguish "about X" from "mentions X" ──
        # Stage 3: thread rerank_additive + tier_contrib so RRF mode
        # can apply the authority bonus on top of the fused score.
        _authority_t0 = time.monotonic()
        # Shortlist scope: when the BM25 shortlist will restrict the RRF
        # ranking, authority and access-rate (post-fusion additives) only
        # matter for pool members inside it — compute them there alone.
        _scope_set = self._shortlist_scope_set(_shortlist_fts_rows, query_terms)
        _n_keys_at_authority = len(gene_scores)
        _authority_scope = (
            None if _scope_set is None
            else [g for g in gene_scores if g in _scope_set]
        )
        _prefetched_access_maybe = self._apply_authority_boosts(
            cur, gene_scores, query_terms,
            rerank_additive=rerank_additive,
            tier_contrib=tier_contrib,
            rerank_by_class=rerank_by_class,
            return_access_maybe=True,
            scope_ids=_authority_scope,
        )
        _sig("authority", _authority_t0)

        # ── Tier 5: harmonic co-activation boost ──────────────────
        # For each candidate, add a score bonus from documents that are
        # harmonically linked to OTHER candidates (mutual reinforcement).
        # Weight: harmonic_weight per link (default 1.0), capped at a
        # total bonus of 3.0 × harmonic_weight (default 3.0) — #202.
        _pool_total = (  # #493: pool reaching Tier 5
            len(gene_scores) if _compact_pool_total is None else _compact_pool_total
        )
        _harmonic_t0 = time.monotonic()
        if use_harmonic and _compact_pool_total is not None:
            # Compact mode is only taken when the pool binds more parameters
            # than SQLite allows and harmonic batching is off: Tier 5 skips.
            try:
                _has_harmonic = cur.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='table' AND name='harmonic_links'"
                ).fetchone()[0]
            except Exception:
                _has_harmonic = False
            if _has_harmonic and not self._harmonic_limit_warned:
                self._harmonic_limit_warned = True
                log.warning(
                    "Harmonic tier skipped: %d candidates would "
                    "bind %d parameters, over "
                    "SQLITE_LIMIT_VARIABLE_NUMBER=%d (#431); "
                    "further skips on this store are silent",
                    _pool_total, 2 * _pool_total,
                    _sqlite_variable_limit(getattr(cur, "connection", None)),
                )
        elif use_harmonic and gene_scores:
            try:
                _has_harmonic = cur.execute(
                    "SELECT COUNT(*) FROM sqlite_master "
                    "WHERE type='table' AND name='harmonic_links'"
                ).fetchone()[0]
            except Exception:
                _has_harmonic = False
            if _has_harmonic:
                try:
                    candidate_ids = list(gene_scores.keys())
                    # #431: both IN lists bind the full pool. Preserve the
                    # shipped warning/skip default; staging above the cap is
                    # opt-in pending populated-bed benchmark receipts.
                    _n_bound = 2 * len(candidate_ids)
                    _bind_limit = _sqlite_variable_limit(
                        getattr(cur, "connection", None)
                    )
                    _over_limit = _n_bound > _bind_limit
                    if _over_limit and not self._harmonic_batching_enabled:
                        if not self._harmonic_limit_warned:
                            self._harmonic_limit_warned = True
                            log.warning(
                                "Harmonic tier skipped: %d candidates would "
                                "bind %d parameters, over "
                                "SQLITE_LIMIT_VARIABLE_NUMBER=%d (#431); "
                                "further skips on this store are silent",
                                len(candidate_ids), _n_bound, _bind_limit,
                            )
                    else:
                        harmonic_bonus: Dict[str, float] = {}
                        with self._harmonic_candidate_rows(
                            cur, candidate_ids, batched=_over_limit,
                        ) as harmonic_rows:
                            for hr in harmonic_rows:
                                for gid in (hr["gene_id_a"], hr["gene_id_b"]):
                                    harmonic_bonus[gid] = min(
                                        harmonic_bonus.get(gid, 0)
                                        + self._harmonic_weight,
                                        3.0 * self._harmonic_weight,
                                    )
                        _harmonic_ranked: List[Tuple[str, float]] = []  # RRF
                        for gid, bonus in harmonic_bonus.items():
                            gene_scores[gid] = gene_scores.get(gid, 0) + bonus
                            tier_contrib.setdefault(gid, {})["harmonic"] = bonus
                            _harmonic_ranked.append((gid, bonus))
                        fuser.add_tier(
                            "harmonic", _harmonic_ranked,
                            weight=self._harmonic_weight,
                        )
                except Exception:
                    # #431: was log.debug — a swallowed OperationalError hid
                    # the tier's absence on every large bed.
                    log.warning("Harmonic boost failed", exc_info=True)
        _sig("harmonic", _harmonic_t0)

        # ── Tier 5.5: Successor Representation boost ──────────────
        # Discounted future-occupancy over the co-activation graph.
        # Generalises Tier 5's 1-hop harmonic pull-forward to a
        # gamma-discounted k-step horizon. See cymatix_context/sr.py and
        # docs/FUTURE/SUCCESSOR_REPRESENTATION.md. Feature-flagged
        # (retrieval.sr_enabled) so it can A/B before promotion.
        sr_enabled = self._sr_enabled if use_sr is None else bool(use_sr)
        if sr_enabled and gene_scores:
            try:
                from .retrieval.sr import sr_boost
                sr_bonus = sr_boost(
                    self,
                    list(gene_scores.keys()),
                    gamma=self._sr_gamma,
                    k_steps=self._sr_k_steps,
                    weight=self._sr_weight,
                    cap=self._sr_cap,
                )
                if _party_filter:
                    # SR reaches documents no tier matched, so none of them
                    # passed the tiers' party clause.
                    _sr_visible = self._party_visible_ids(cur, sr_bonus, party_id)
                    sr_bonus = {g: b for g, b in sr_bonus.items() if g in _sr_visible}
                _sr_ranked: List[Tuple[str, float]] = []  # Stage 3 RRF
                for gid, bonus in sr_bonus.items():
                    gene_scores[gid] = gene_scores.get(gid, 0) + bonus
                    tier_contrib.setdefault(gid, {})["sr"] = bonus
                    _sr_ranked.append((gid, bonus))
                # Reuse existing _sr_weight knob (spec §3).
                fuser.add_tier("sr", _sr_ranked, weight=self._sr_weight)
            except Exception:
                log.debug("SR Tier 5.5 failed", exc_info=True)

        # ── Tier 5b: entity graph co-occurrence boost ─────────────────────
        # Documents sharing entity nodes with query entities get a score boost.
        # Additive on top of Tier 5 harmonic; +entity_graph_weight per
        # row, capped at 4.0 × entity_graph_weight (default 2.0) — #202.
        # entity_graph schema: entity (TEXT), gene_id (TEXT) — no weight col.
        _eg_enabled = self._entity_graph_retrieval_enabled if use_entity_graph is None else bool(use_entity_graph)
        if _eg_enabled and entities and gene_scores:
            try:
                _eg_t0 = time.monotonic()
                eq_ph = ",".join("?" * len(entities))
                eg_rows = cur.execute(
                    f"SELECT gene_id FROM entity_graph "
                    f"WHERE entity IN ({eq_ph})",
                    entities,
                ).fetchall()
                _eg_ranked: List[Tuple[str, float]] = []  # Stage 3 RRF
                for row in eg_rows:
                    gid = row["gene_id"]
                    if gid in gene_scores:
                        # #202: per-row bonus = 1.0 × entity_graph_weight
                        # (default 0.5 == the legacy 1.0*0.5); cap scales at
                        # 4.0 × weight (default 2.0 == legacy cap).
                        bonus = min(
                            1.0 * self._entity_graph_weight,
                            4.0 * self._entity_graph_weight,
                        )
                        gene_scores[gid] += bonus
                        tier_contrib.setdefault(gid, {})["entity_graph"] = (
                            tier_contrib.get(gid, {}).get("entity_graph", 0.0) + bonus
                        )
                        _eg_ranked.append((gid, bonus))
                fuser.add_tier(
                    "entity_graph", _eg_ranked, weight=self._entity_graph_weight,
                )
                log.debug("tier 5b entity_graph: %d hits, %.1fms",
                          len(eg_rows), (time.monotonic() - _eg_t0) * 1000)
            except Exception:
                log.warning("entity_graph tier 5b failed", exc_info=True)

        # ── Party attribution bonus (+0.5) ────────────────────────
        # Runs whether or not the filter clause did: a store whose only
        # attributed documents are this party's still ranks them +0.5.
        if party_id is not None and gene_scores:
            try:
                # Batched IN-clause — see _iter_in_batches.
                _attr_ids = list(gene_scores.keys())
                attr_rows = []
                for _ph, _batch in _iter_in_batches(_attr_ids):
                    attr_rows.extend(cur.execute(
                        f"SELECT gene_id FROM gene_attribution "
                        f"WHERE party_id = ? AND gene_id IN ({_ph})",
                        (party_id, *_batch),
                    ).fetchall())
                for ar in attr_rows:
                    gid = ar["gene_id"]
                    gene_scores[gid] += 0.5
                    tier_contrib.setdefault(gid, {})["party_attr"] = 0.5
                    # Stage 3: post-fusion additive (re-rank class).
                    rerank_additive[gid] = rerank_additive.get(gid, 0.0) + 0.5
                    # Issue #255 (PR-2): mirror into per-class map.
                    _party_cls = rerank_by_class.setdefault("party_attr", {})
                    _party_cls[gid] = _party_cls.get(gid, 0.0) + 0.5
            except Exception:
                log.debug("Party attribution bonus failed", exc_info=True)

        # ── Access-rate tiebreaker ────────────────────────────────
        # Small bonus: score += 0.05 * min(rate * 3600, 5). Max 0.25.
        # Only a tiebreaker — breaks ties for documents with equal scores.
        _access_rate_t0 = time.monotonic()
        if gene_scores:
            try:
                self._apply_access_rate_boosts(
                    cur, gene_scores, tier_contrib, rerank_additive, rerank_by_class,
                    prefetched_access_maybe=_prefetched_access_maybe,
                    scope_ids=(
                        None if _scope_set is None
                        else [g for g in gene_scores if g in _scope_set]
                    ),
                )
            except Exception:
                log.debug("Access-rate tiebreaker failed", exc_info=True)
        _sig("access_rate", _access_rate_t0)

        # Layered fingerprints: inject parent-document aggregate scores when
        # ≥ 2 chunks of the same file surface in candidates. Opt-in via
        # CYMATIX_LAYERED_FINGERPRINTS=1. See docs/FUTURE/LAYERED_FINGERPRINTS.md.
        if os.environ.get("CYMATIX_LAYERED_FINGERPRINTS", "0") == "1":
            try:
                self._aggregate_parent_fingerprints(
                    gene_scores, tier_contrib,
                    party_id=party_id if _party_filter else None,
                )
            except Exception:
                log.warning("parent fingerprint aggregation failed", exc_info=True)

        if query_scope is not None and not query_scope.is_unrestricted and gene_scores:
            _allowed_scope_ids = filter_gene_ids_by_scope(
                cur, gene_scores.keys(), query_scope,
            )
            gene_scores = {g: s for g, s in gene_scores.items() if g in _allowed_scope_ids}
            tier_contrib = {g: c for g, c in tier_contrib.items() if g in _allowed_scope_ids}
            rerank_additive = {g: v for g, v in rerank_additive.items() if g in _allowed_scope_ids}
            rerank_by_class = {
                cls: {g: v for g, v in members.items() if g in _allowed_scope_ids}
                for cls, members in rerank_by_class.items()
            }
            if not gene_scores:
                with self._last_query_scores_lock:
                    self.last_signal_timings = dict(_sig_ms)
                return []

        # Expose scores + per-tier breakdown for score-gated retrieval in
        # context_manager + the activation profiler bench. Both writes
        # need to be under the same lock — concurrent /context calls
        # would otherwise read a (scores_from_call_A, tiers_from_call_B)
        # torn pair.
        _publish_t0 = time.monotonic()
        with self._last_query_scores_lock:
            self.last_query_scores = dict(gene_scores)
            self.last_tier_contributions = tier_contrib
            self.last_pool_total = _pool_total
        _sig("publish_scores", _publish_t0)

        # Emit per-tier contribution telemetry (OTel — no-op when off).
        # One histogram observation per (tier, document) pair; a single
        # counter tick per tier that fired at all, labelled by tier
        # name. Makes the bench_skill_activation heatmap live-observable
        # instead of a one-shot static file.
        _tier_tel_t0 = time.monotonic()
        try:
            from .telemetry import tier_contribution_histogram, tier_fired_counter
            from .telemetry.otel import _NoopInstrument
            hist = tier_contribution_histogram()
            cnt = tier_fired_counter()
            if not (isinstance(hist, _NoopInstrument) and isinstance(cnt, _NoopInstrument)):
                tiers_seen: set = set()
                for contribs in tier_contrib.values():
                    for tier, score in contribs.items():
                        hist.record(float(score), {"tier": tier})
                        tiers_seen.add(tier)
                for tier in tiers_seen:
                    cnt.add(1, {"tier": tier})
        except Exception:
            # Promoted to warning so silent histogram failures surface.
            # The tier-activation + per-tier-contribution panels go dark
            # when this swallows; matching the cwola/latency/gauges pattern.
            log.warning("tier telemetry emit failed", exc_info=True)
        _sig("tier_telemetry", _tier_tel_t0)

        if _measurement is not None:
            _measurement.record("pre_shortlist", gene_scores)
        # Pool-wide maps as published above (the shortlist rebinds the
        # locals); the scoped path backfills delivered documents into them.
        _pool_scores = gene_scores
        _pool_tc = tier_contrib
        _shortlist_status = "not_applied"
        # Why the filter did not run: a configuration gate that never opened
        # is a different fact from a query with no usable terms (#453).
        if not getattr(self, "_bm25_shortlist_enabled", False):
            _shortlist_reason = "disabled"
        elif self._bm25_prefilter_enabled:
            _shortlist_reason = "prefilter_owns"
        elif not self._fts_available:
            _shortlist_reason = "fts_unavailable"
        elif not gene_scores:
            _shortlist_reason = "no_candidates"
        else:
            _shortlist_reason = None

        # ── BM25 shortlist post-filter (research review 2026-04-22) ──
        # When enabled, restrict the final ranking to documents that cleared a
        # BM25 top-N pass. All tiers still accumulated scores above; this
        # drops candidates BM25 would never surface before the sort. Tests
        # the hypothesis that tier-based scoring on BM25-invisible documents
        # is pulling wrong answers into the top-k. Post-filter by design —
        # isolates the ranking-set question from candidate-generation
        # latency work. Soft-fails to the unfiltered ranking on any error.
        if (
            getattr(self, "_bm25_shortlist_enabled", False)
            and not self._bm25_prefilter_enabled  # don't double-filter
            and self._fts_available
            and gene_scores
        ):
            try:
                bm25_terms = [t for t in query_terms if len(t) > 2]
                if bm25_terms:
                    if _scope_set is not None:
                        # Same rows, already turned into the id set above.
                        shortlist = _scope_set
                    else:
                        if _shortlist_fts_rows is not None:
                            shortlist_rows = _shortlist_fts_rows
                        else:
                            bm25_match = " OR ".join(f'"{t}"' for t in bm25_terms)
                            shortlist_rows = cur.execute(
                                "SELECT gene_id FROM genes_fts "
                                "WHERE genes_fts MATCH ? ORDER BY rank LIMIT ?",
                                (bm25_match, self._bm25_shortlist_size),
                            ).fetchall()
                        shortlist = _shortlist_ids(shortlist_rows)
                    if _rescue_triggered and _rescue_tag_cap > 0 and shortlist:
                        # Rescue top-K tag-scored candidates outside BM25 top-N.
                        _tag_rescued = sorted(
                            (
                                (s, g)
                                for g, s in gene_scores.items()
                                if g not in shortlist
                                and ("tag_exact" in tier_contrib.get(g, {}) or "lex_anchor" in tier_contrib.get(g, {}))
                            ),
                            reverse=True,
                        )[:_rescue_tag_cap]
                        if _tag_rescued:
                            shortlist = set(shortlist) | {g for _, g in _tag_rescued}
                    # Empty shortlist (BM25 found nothing) → don't filter;
                    # the tier-only ranking is better than nothing.
                    if shortlist:
                        _shortlist_status = "applied"
                        before = len(gene_scores)
                        gene_scores = {
                            g: s for g, s in gene_scores.items() if g in shortlist
                        }
                        tier_contrib = {
                            g: c for g, c in tier_contrib.items() if g in shortlist
                        }
                        log.debug(
                            "bm25 shortlist: scored=%d shortlist=%d kept=%d",
                            before, len(shortlist), len(gene_scores),
                        )
                    else:
                        _shortlist_status = "empty_fallback"
                else:
                    _shortlist_reason = "no_usable_terms"
            except Exception:
                _shortlist_status = "failed"
                log.warning(
                    "bm25 shortlist filter failed — falling back to unfiltered ranking",
                    exc_info=True,
                )

        if _measurement is not None:
            _measurement.record(
                "post_shortlist", gene_scores, filter_status=_shortlist_status,
                **({"filter_reason": _shortlist_reason}
                   if _shortlist_status == "not_applied" else {}),
            )

        # -- Stage 3: final ranking --
        # Spec: docs/specs/2026-05-08-stage-3-rrf-fusion.md §5.
        # Take fused scores from the Fuser, add re-rank-class
        #   additives (sema_boost, authority, party_attr, access_rate)
        #   on top, restrict to documents that survived the bm25 shortlist
        #   filter (= present in gene_scores), then sort.
        #
        # Issue #341: when the pre-cap cross-encoder rerank is effective for
        # this call, the fusion emits a wider ranking (max(limit,
        # rerank_depth)) so the cross-encoder can see candidates the cut would
        # otherwise have dropped. The widened list is cut back to ``limit``
        # immediately after the seam below — including on the fallback path —
        # so the returned count is identical either way. Default-off leaves
        # _fuse_limit == limit, i.e. byte-identical to the pre-#341 branch.
        _rerank_on = self._rerank_effective(rerank_override) and query_text is not None
        _fuse_limit = max(limit, self._rerank_pool_depth()) if _rerank_on else limit
        _fusion_t0 = time.monotonic()
        # The bm25_shortlist filter mutated gene_scores above; honor
        # that filter under RRF too — only documents still in
        # gene_scores are eligible. Documents dense-recall surfaced but
        # bm25_shortlist dropped should not resurface in the fused
        # output.
        eligible_ids = set(gene_scores.keys())
        if _dump is not None:
            for _cls, _members in rerank_by_class.items():
                _dump.put_pairs(f"add.{_cls}", sorted(_members.items()))
            _dump.put("shortlist",
                      sorted(shortlist) if _shortlist_status == "applied" else None)
        # Restrict all three combinator inputs to the eligible set BEFORE
        # combining (issue #255, PR-2). scores_for_ids avoids materializing
        # 150k+ fused scores across PyO3 when bm25_shortlist narrowed the pool.
        fused = fuser.scores_for_ids(eligible_ids)
        rr = {gid: rerank_additive.get(gid, 0.0) for gid in eligible_ids}
        rr_by_class = {
            cls: {g: v for g, v in members.items() if g in eligible_ids}
            for cls, members in rerank_by_class.items()
        }
        # Combine fused + rerank via the selected operator. Default
        # "additive" reproduces the shipped fused + rerank_additive block
        # byte-for-byte; fused_tier / eps_band / off are bench-gated.
        # Issue #255 (classifier-gated combinator): a per-query override
        # (from the stage-0 query classifier, threaded through
        # context_manager) selects the combinator for THIS call; None falls
        # back to the store's configured global. The map is validated at
        # config load, so a non-None override is a VALID_COMBINATORS member
        # (combine_rerank still raises defensively on a direct mis-call).
        _effective_combinator = rerank_combinator or self._rerank_combinator
        # ── W2.2-narrow: distinct-term coverage for the band tie-break ──
        # Computed ONLY when this query's combinator is eps_band_coverage
        # (default map ships eps_band, so this block is inert at shipped
        # defaults). Coverage = number of DISTINCT expanded query terms
        # present in the candidate's content, over the top-D fused head —
        # the bands that can affect delivery live there. Evidence:
        # semantic_above_gold_947k_2026-08-31.json (gold out-covers the
        # interloper majority on 16/21 rank-reachable semantic misses).
        _coverage_map: Optional[Dict[str, float]] = None
        if _effective_combinator == "eps_band_coverage":
            _cov_t0 = time.monotonic()
            try:
                _cov_head = [
                    gid for gid, _cv_s in sorted(
                        fused.items(), key=lambda x: (-x[1], x[0])
                    )[:COVERAGE_TIEBREAK_DEPTH]
                ]
                _coverage_map = self._coverage_for(_cov_head, query_terms)
            except Exception:
                log.warning(
                    "coverage tie-break failed; falling back to eps_band "
                    "order", exc_info=True,
                )
                _coverage_map = None
            _sig("coverage_tiebreak", _cov_t0)
        _sig("fusion_prep", _fusion_t0)
        _combine_t0 = time.monotonic()
        from .retrieval.rerank_combinators import combine_rerank
        final_scores, ranked_ids = combine_rerank(
            _effective_combinator,
            fused,
            rr,
            rr_by_class,
            self._rrf_k,
            self._rerank_tier_weight,
            self._rerank_band_delta,
            _fuse_limit,
            coverage=_coverage_map,
        )
        _sig("rerank_combine", _combine_t0)
        if _dump is not None:
            _dump.put_scores("fused", dict(fused))
            _dump.put_scores("combined", final_scores)
        # last_query_scores semantics under RRF: the combined final
        # score, NOT the raw additive accumulator. This is what
        # context_manager reads for ratio gates. Also stash the
        # eligible-restricted pre-combination maps (issue #255 PR-2 debug
        # hooks) under the same lock so the desk-test can recover the
        # exact fused-vs-final inversion signature.
        with self._last_query_scores_lock:
            self.last_query_scores = dict(final_scores)
            self.last_fused_scores = dict(fused)
            self.last_rerank_additive = dict(rr)
        # RRF-distribution telemetry (spec §6). Attribute-less by
        # design: a per-gene_id label would mint one Prometheus series
        # set per document (unbounded on large genomes), and the
        # distribution panel aggregates across documents anyway.
        # No-op instrument when OTel is off.
        _rrf_tel_t0 = time.monotonic()
        try:
            from .telemetry import rrf_fused_score_histogram
            hist = rrf_fused_score_histogram()
            for score in final_scores.values():
                hist.record(float(score))
        except Exception:
            pass
        _sig("rrf_telemetry", _rrf_tel_t0)

        if _measurement is not None:
            _measurement.record(
                "final_scoring",
                final_scores,
                fusion_mode=self._fusion_mode,
                scope="eligible_scoring_map_before_rerank_and_return_expansion",
            )

        # ── Issue #341: pre-cap cross-encoder rerank ─────────────────────
        # Placed AFTER the fusion. Reorders the head of the (possibly
        # widened) ranking, then cuts back to ``limit`` — the cut is what
        # keeps ON and OFF the same length. On any scorer failure
        # (_score_rerank -> None) the untouched widened order is cut back to
        # exactly the OFF ranking, so a broken model costs latency, never
        # results.
        # Issue #342: snapshot the fusion-order top-``limit`` BEFORE the
        # rerank seam. Hebbian edge evidence must accrue from this order, not
        # the reranked one — the rerank changes both order and membership of
        # the delivered set, so writing evidence from ``ranked_ids`` after
        # the seam would make an ON arm mutate harmonic_links differently
        # from OFF on the identical query (persistent cross-arm
        # contamination on any shared A/B bed, plus a feedback loop between
        # the cross-encoder's opinions and the seeded-edge graph).
        _evidence_ids = list(ranked_ids[:limit])
        if _rerank_on and ranked_ids:
            _xenc_t0 = time.monotonic()
            depth = min(self._rerank_pool_depth(), len(ranked_ids))
            head_ids = ranked_ids[:depth]
            if self._cascade_active():
                # Depth cascade: only the scored prefix is reordered; the
                # unscored remainder of the head keeps its fused order.
                head_docs, xenc, depth, _passes = self._score_cascade(query_text, head_ids)
                head_ids = ranked_ids[:depth]
                head_docs_map = {d.gene_id: d for d in head_docs}
                _sig_ms["xenc_passes"] = _passes
            else:
                try:
                    head_docs_map = self._load_genes_by_ids(head_ids)
                    head_docs = [head_docs_map[g] for g in head_ids if g in head_docs_map]
                except Exception:
                    # Same containment contract as _score_rerank: nothing in this
                    # seam may raise out of retrieval. An empty candidate list
                    # scores to an empty reorder, i.e. the fused order untouched.
                    log.warning(
                        "rerank candidate load failed; falling back to fused order",
                        exc_info=True,
                    )
                    head_docs_map, head_docs = {}, []
                xenc = self._score_rerank(
                    query_text, head_docs,
                    texts=self._rerank_pair_texts(query_text, head_docs),
                )
            if xenc is not None:
                # gene_id is the secondary key so equal cross-encoder scores
                # break deterministically (same contract as the Fuser).
                order = sorted(
                    range(len(head_docs)), key=lambda i: (-xenc[i], head_docs[i].gene_id)
                )
                reordered = [head_docs[i].gene_id for i in order]
                # Position-preserving permutation: the reranked ids are written
                # back into the LOADABLE slots of the head, leaving unloadable
                # ids (ranked from a tier index whose genes row is gone — stale
                # dense matrix, deleted doc) exactly where the OFF arm has them.
                # Appending the reranked block and pushing unloadable ids to the
                # tail instead would move them out of the [:limit] window, so the
                # ON arm would deliver MORE bodies than OFF — a count-invariant
                # break. In a self-consistent store every slot is loadable and
                # this is byte-identical to a plain concatenation.
                slots = [i for i, g in enumerate(head_ids) if g in head_docs_map]
                new_head = list(head_ids)
                for slot, gid in zip(slots, reordered):
                    new_head[slot] = gid
                ranked_ids = new_head + ranked_ids[depth:]
                # Downstream re-sorts by last_query_scores (context_manager
                # candidate refiners, tier cuts), which would undo the rerank.
                # Permute the head's own score values onto the reranked
                # order: the multiset is unchanged, so ratio/abstain gates see
                # the same numbers, and the order now agrees. The head is the
                # top of the published order, so every head value still
                # outranks the tail.
                with self._last_query_scores_lock:
                    # own_last: THIS thread's publication. The plain attribute
                    # is whichever thread published last, so a concurrent
                    # query's map would be permuted and published as ours.
                    _pub = dict(own_last(self, "last_query_scores") or {})
                    _scored = [g for g in new_head if g in _pub]
                    for _gid, _val in zip(
                        _scored, sorted((_pub[g] for g in _scored), reverse=True)
                    ):
                        _pub[_gid] = _val
                    self.last_query_scores = _pub
            ranked_ids = ranked_ids[:limit]
            # Timing goes through the LOCAL per-signal collector: this
            # function publishes _sig_ms wholesale into last_signal_timings on
            # exit, so a direct merge here would be clobbered.
            _sig("xenc_rerank", _xenc_t0)

        # Issue #341: publish the final order unconditionally — both fusion
        # modes, rerank on or off — so an A/B always compares two orderings
        # produced the same way and the metric basis can never go stale.
        # Deliberately BEFORE the walking tie-break, matching the
        # last_query_scores publication point above.
        #
        # Depth caveat (see the __init__ declaration): this is the POST-CUT
        # list (max_genes * 2), NOT the full candidate pool. A consumer computing
        # rank-of-gold off this path reads a gold document below the cut as
        # absent, which is an unmeasurable, not a rank of zero.
        with self._last_query_scores_lock:
            self.last_ranked_ids = list(ranked_ids)
        if _dump is not None:
            _dump.put("ranked", list(ranked_ids))

        # Walking tie-break (opt-in via CYMATIX_WALKING_TIEBREAK=1).
        # When adjacent top-k documents have bitwise-identical fused scores,
        # re-order them using associative-graph signals (neighborhood
        # size, direct edge weight, NLI entailment, freshness) instead
        # of dict insertion order. Overall score ordering is preserved —
        # only within-tie ordering changes. Soft-fails: any exception in
        # the tie-break path falls through to the original ranking.
        # See docs/FUTURE/tie_break_walking.md for the empirical basis.
        try:
            from .retrieval import tie_break
            if tie_break.is_enabled():
                ranked_ids = tie_break.walking_reorder(
                    self.conn, ranked_ids, gene_scores,
                )
        except Exception:
            log.warning("walking tie-break failed, using insertion-order default", exc_info=True)

        # ── Sprint 4: Hebbian evidence accumulation on seeded edges ───
        # Fire-and-forget update to harmonic_links so seeded / co_retrieved
        # rows accrue co_count (both endpoints in top-k) or miss_count
        # (one endpoint retrieved, other in candidate pool but below the
        # cut — weighted by dense-rank distance to cutoff). Candidacy
        # gate: documents outside gene_scores are ignored (topical-orthogonal
        # queries should not punish the edge). Soft-fails — logger
        # hiccups never perturb the retrieval result.
        # Issue #342: evidence accrues from the pre-rerank fusion order
        # (_evidence_ids), keeping ON/OFF rerank arms byte-identical in
        # store mutations — the invariant the isolation receipts assume.
        if self._seeded_edges_enabled and _evidence_ids and not read_only:
            _hebbian_t0 = time.monotonic()
            try:
                from .retrieval.seeded_edges import update_edge_evidence
                # W2.3 Phase A: update_edge_evidence executes UPDATE/DELETE
                # + commit on genome.conn — lock at the store boundary (the
                # retrieval module stays store-agnostic). All SQLite work
                # plus trivial counter math; no model calls inside.
                with self._write_lock:
                    update_edge_evidence(
                        self, gene_scores, _evidence_ids, max_genes=max_genes,
                    )
            except Exception:
                log.debug("Hebbian edge update failed", exc_info=True)
            _sig("hebbian", _hebbian_t0)

        # Batch fetch document rows
        _body_fetch_t0 = time.monotonic()
        id_placeholders = ",".join("?" * len(ranked_ids))
        rows = cur.execute(
            f"SELECT * FROM genes WHERE gene_id IN ({id_placeholders})",
            ranked_ids,
        ).fetchall()

        # Preserve ranked order
        row_map = {r["gene_id"]: r for r in rows}
        genes = [self._row_to_gene(row_map[gid]) for gid in ranked_ids if gid in row_map]
        _sig("body_fetch", _body_fetch_t0)

        # Co-activation pull-forward
        _coact_t0 = time.monotonic()
        expanded = self._expand_coactivated(genes, limit=limit)
        if _party_filter and expanded:
            # Links are followed by id, so they never met the tiers' clause.
            _party_exp = self._party_visible_ids(
                cur, (g.gene_id for g in expanded), party_id,
            )
            expanded = [g for g in expanded if g.gene_id in _party_exp]
        if query_scope is not None and not query_scope.is_unrestricted and expanded:
            _allowed_exp = filter_gene_ids_by_scope(
                cur, (g.gene_id for g in expanded), query_scope,
            )
            expanded = [g for g in expanded if g.gene_id in _allowed_exp]
        _sig("coact_expand", _coact_t0)

        # Dedupe while preserving order
        seen: set[str] = set()
        result: List[Gene] = []
        for g in expanded:
            if g.gene_id not in seen:
                seen.add(g.gene_id)
                result.append(g)

        if _scope_set is not None:
            self._backfill_scoped_contribs(
                cur, [g.gene_id for g in result[:limit]], _scope_set,
                _pool_scores, _pool_tc, _n_keys_at_authority, query_terms,
                tier_handles=(
                    [(n, h) for n, h in (("tag_exact", _te_handle),
                                         ("tag_prefix", _tp_handle),
                                         ("lex_anchor", _lex_handle)) if h is not None]
                    if _compact else None
                ),
            )

        with self._last_query_scores_lock:
            self.last_signal_timings = dict(_sig_ms)

        if _measurement is not None:
            _measurement.record("retrieval_returned", (g.gene_id for g in result[:limit]))
        if _dump is not None:
            _dump.put("retrieved", [g.gene_id for g in result[:limit]])
        return result[:limit]

    def _note_commit(self) -> None:
        """``on_commit`` of the writer connection (W0.3)."""
        self.commit_count += 1

    def _load_genes_by_ids(self, gene_ids: list[str]) -> dict[str, Gene]:
        """Bulk-load Document objects by id (the lex rerank path fetches
        bodies through it exactly once).
        """
        if not gene_ids:
            return {}
        ph = ",".join("?" * len(gene_ids))
        rows = self.read_conn.cursor().execute(
            f"SELECT * FROM genes WHERE gene_id IN ({ph})",
            gene_ids,
        ).fetchall()
        out: dict[str, Gene] = {}
        for r in rows:
            try:
                out[r["gene_id"]] = self._row_to_gene(r)
            except Exception:
                log.debug("row_to_gene failed for %s", r["gene_id"], exc_info=True)
        return out

    # ── Entity graph: auto-link documents sharing entities ───────────────

    def _auto_link_by_entity(self, gene_id: str, entities: List[str], cur) -> None:
        """Delegate to storage.co_activation.auto_link_by_entity."""
        from .storage.co_activation import auto_link_by_entity
        auto_link_by_entity(
            gene_id, entities, cur,
            hub_cutoff=self._entity_autolink_hub_cutoff,
        )

    def _expand_by_entity_graph(
        self, gene_ids: List[str], limit: int, cur
    ) -> List[str]:
        """Delegate to storage.co_activation.expand_by_entity_graph."""
        from .storage.co_activation import expand_by_entity_graph
        return expand_by_entity_graph(gene_ids, limit, cur)

    # ── Co-activation expansion ─────────────────────────────────────

    def _expand_coactivated(self, genes: List[Gene], limit: int) -> List[Gene]:
        from .storage.co_activation import expand_coactivated
        # Perf slice 2: pure-read expansion belongs on the (per-thread)
        # reader, not the shared writer — two threads interleaving these
        # scans on one connection was the c=2 server wedge.
        # Council fix (flag-leak): the entity_graph sub-scan inside this
        # post-ranking expansion is a QUERY-time read and must be gated by
        # the retrieval-side flag (_entity_graph_retrieval_enabled — same
        # flag as Tier 5b at query_docs' entity-graph scoring block), not
        # the write/ingest-side _entity_graph_enabled ([ingestion]
        # entity_graph). Previously the ingest flag (default True) silently
        # authorized this scan on every query even when the retrieval flag
        # (default False) had Tier 5b's scoring disabled.
        return expand_coactivated(
            genes, limit, self.read_conn, self._entity_graph_retrieval_enabled,
            symbol_expansion_cap=getattr(self, "_symbol_expansion_cap", 8),
        )

    # ── Row → Document ──────────────────────────────────────────────────

    def _row_to_gene(self, row: sqlite3.Row) -> Gene:
        def _opt(key: str, default=None):
            try:
                return row[key]
            except (IndexError, KeyError):
                return default

        # Guard against NULL/corrupt metadata fields
        try:
            promoter = parse_promoter(row["promoter"]) if row["promoter"] else PromoterTags()
        except Exception:
            promoter = PromoterTags()
        try:
            epigenetics = parse_epigenetics(row["epigenetics"]) if row["epigenetics"] else EpigeneticMarkers()
        except Exception:
            epigenetics = EpigeneticMarkers()
        try:
            chromatin = ChromatinState(row["chromatin"]) if row["chromatin"] is not None else ChromatinState.OPEN
        except (ValueError, TypeError):
            chromatin = ChromatinState.OPEN

        # key_values may not exist in older databases before ALTER TABLE runs
        try:
            kv_raw = row["key_values"]
            key_values = json_loads(kv_raw) if kv_raw else []
        except (IndexError, KeyError):
            key_values = []

        return Gene(
            gene_id=row["gene_id"],
            content=row["content"] or "",
            # Heterochromatin-compressed documents have complement=NULL after
            # compress_to_heterochromatin(). Fall back to "" for Pydantic.
            complement=row["complement"] or "",
            codons=json_loads(row["codons"]) if row["codons"] else [],
            promoter=promoter,
            epigenetics=epigenetics,
            chromatin=chromatin,
            is_fragment=bool(row["is_fragment"]) if row["is_fragment"] is not None else False,
            embedding=decode_embedding(row["embedding"]),
            source_id=row["source_id"],
            repo_root=_opt("repo_root"),
            source_kind=_opt("source_kind"),
            observed_at=_opt("observed_at"),
            mtime=_opt("mtime"),
            content_hash=_opt("content_hash"),
            volatility_class=_opt("volatility_class"),
            authority_class=_opt("authority_class"),
            support_span=_opt("support_span"),
            last_verified_at=_opt("last_verified_at"),
            version=row["version"] if row["version"] is not None else 1,
            supersedes=row["supersedes"],
            key_values=key_values,
        )

    # ── Touch (update signals on access) ────────────────────────

    def touch_genes(self, gene_ids: List[str]) -> None:
        if self.read_only:
            log.debug("read_only: skipping touch_genes")
            return
        if not gene_ids:
            return

        # W2.3 Phase A: multi-statement read-modify-write transaction on the
        # shared writer — unlocked, a concurrent committer steals the
        # implicit transaction or hard-deadlocks inside an UPDATE on py3.14
        # sqlite3 (same class as log_health, Perf slice 2). Hold the write
        # lock for the whole SELECT→UPDATE*→commit section; the JSON
        # parse/dump inside is pure CPU (mirrors upsert_doc).
        with self._write_lock:
            cur = self.conn.cursor()
            now = clock.now()

            # Batch fetch all signals in one query
            placeholders = ",".join("?" * len(gene_ids))
            rows = cur.execute(
                f"SELECT gene_id, epigenetics FROM genes WHERE gene_id IN ({placeholders})",
                gene_ids,
            ).fetchall()

            # Individual UPDATEs — safe against column-swap corruption
            # (CASE WHEN batch was causing signals JSON to land in lifecycle tier)
            for row in rows:
                epi = _signals_to_update(row)
                if epi is None:
                    continue
                epi.last_accessed = now
                epi.access_count += 1
                epi.decay_score = min(1.0, epi.decay_score + 0.1)
                # Phase 1 slice 2 — populate the windowed access-rate buffer.
                # Bounded ring buffer of last 100 timestamps (~800 bytes).
                # The slice 1 schema added the field; this is where it gets
                # written. apply_density_gate consumes it via the rate signal.
                epi.recent_accesses.append(now)
                if len(epi.recent_accesses) > 100:
                    epi.recent_accesses = epi.recent_accesses[-100:]
                cur.execute(
                    "UPDATE genes SET epigenetics = ?, chromatin = ? WHERE gene_id = ?",
                    (epi.model_dump_json(), int(ChromatinState.OPEN), row["gene_id"]),
                )

            self.conn.commit()
        clear_parse_caches()

    # ── Update co-activation links (mutual) ─────────────────────────

    def link_coactivated(self, gene_ids: List[str]) -> None:
        """Create mutual co-activation links between all retrieved documents."""
        if self.read_only:
            log.debug("read_only: skipping link_coactivated")
            return
        if len(gene_ids) < 2:
            return

        # W2.3 Phase A: same shared-writer transaction shape as touch_genes
        # (SELECT→UPDATE*→commit) — hold the write lock for the whole
        # section so a concurrent committer can't steal the implicit
        # transaction or wedge the UPDATE (py3.14 sqlite3 deadlock class).
        with self._write_lock:
            cur = self.conn.cursor()

            # Batch fetch all signals in one query
            placeholders = ",".join("?" * len(gene_ids))
            rows = cur.execute(
                f"SELECT gene_id, epigenetics FROM genes WHERE gene_id IN ({placeholders})",
                gene_ids,
            ).fetchall()

            # Build individual updates (signals only, preserve lifecycle tier)
            for row in rows:
                epi = _signals_to_update(row)
                if epi is None:
                    continue
                gid = row["gene_id"]
                peers = [other for other in gene_ids if other != gid]

                # Existing links first, then new peers in ranked order. A set
                # here kept ten that depended on the process's hash seed.
                epi.co_activated_with = list(dict.fromkeys([*epi.co_activated_with, *peers]))[:10]

                cur.execute(
                    "UPDATE genes SET epigenetics = ? WHERE gene_id = ?",
                    (epi.model_dump_json(), gid),
                )

            self.conn.commit()
        clear_parse_caches()

    # ── Harmonic weights (cymatics) ──────────────────────────────────

    def store_harmonic_weights(self, weights: List[Tuple[str, str, float]]) -> None:
        """Delegate to storage.co_activation.store_harmonic_weights."""
        if self.read_only:
            log.debug("read_only: skipping store_harmonic_weights")
            return
        from .storage.co_activation import store_harmonic_weights
        # W2.3 Phase A: the delegate executes + commits on the shared
        # writer connection — serialize at the store boundary (the storage
        # module stays store-agnostic and must not know about the lock).
        with self._write_lock:
            store_harmonic_weights(self.conn, weights)

    # ── Typed document relations (NLI) ───────────────────────────────────

    def store_relation(
        self, gene_id_a: str, gene_id_b: str,
        relation: int, confidence: float,
    ) -> None:
        """Delegate to storage.co_activation.store_relation."""
        from .storage.co_activation import store_relation
        # W2.3 Phase A: delegate executes + commits on the shared writer —
        # same store-boundary lock rule as store_harmonic_weights.
        with self._write_lock:
            store_relation(self.conn, gene_id_a, gene_id_b, relation, confidence)

    def store_relations_batch(
        self, relations: list,
    ) -> None:
        """Delegate to storage.co_activation.store_relations_batch.

        WS2 review FIX-1: the delegate executes on the shared write
        connection. Hold the write lock for the whole operation (mirrors
        upsert_doc, bug bash 2026-07-18) so this commit can never publish
        another thread's half-written upsert. Issue #372: commit/rollback
        moved up into _write_unit (delegate called with commit=False) so
        the batch folds into a deferred_commits() document scope — the
        CHUNK_OF edges land in the SAME commit as the strands they join.
        """
        from .storage.co_activation import store_relations_batch
        with self._write_lock:
            with self._write_unit():
                store_relations_batch(self.conn, relations, commit=False)

    def get_relations(self, gene_id: str) -> list:
        """Delegate to storage.co_activation.get_relations."""
        from .storage.co_activation import get_relations
        return get_relations(self.conn, gene_id)

    # ── Symbol graph (WS2) ───────────────────────────────────────────

    def store_symbol_defs(self, rows: list) -> None:
        """Index symbol definitions. Each item: (symbol, gene_id, kind).

        WS2 review FIX-1: executes + commits on the shared write connection,
        so it must hold the write lock for the whole operation (mirrors
        upsert_doc, bug bash 2026-07-18) and roll back on failure — both
        via _write_unit since #372, so the rows fold into a
        deferred_commits() document scope when one is open.
        """
        if not rows:
            return
        with self._write_lock:
            with self._write_unit():
                self.conn.executemany(
                    "INSERT OR IGNORE INTO symbol_defs (symbol, gene_id, kind) VALUES (?, ?, ?)",
                    rows,
                )

    def resolve_symbol(self, symbol: str) -> list:
        """gene_ids of chunks that define ``symbol`` (for symbol-aware expansion)."""
        return [
            r[0] for r in self.conn.execute(
                "SELECT gene_id FROM symbol_defs WHERE symbol = ?", (symbol,)
            ).fetchall()
        ]

    # ── Layered fingerprints: query-time parent aggregation ──────────

    def _aggregate_parent_fingerprints(
        self,
        gene_scores: Dict[str, float],
        tier_contrib: Dict[str, Dict[str, float]],
        *,
        party_id: Optional[str] = None,
    ) -> None:
        """Inject parent-document aggregate scores into gene_scores + tier_contrib
        when ≥ 2 chunks of the same file hit current candidates. With
        ``party_id``, a parent another party owns is left out.

        Mutates the two dicts in place. Called only when
        CYMATIX_LAYERED_FINGERPRINTS=1. Errors are swallowed by the caller.

        Rules:
          - Candidates with a CHUNK_OF edge to parent P that has N≥2
            distinct children in gene_scores: parent P gets an
            aggregated score = sum(child_scores) * (1 + 0.1 * log1p(N)).
          - Parent tier_contributions = per-tier sum of child contributions.
          - If parent already in gene_scores (because it fired via its
            own content matching), add the aggregated bonus on top
            instead of replacing.
        """
        from math import log1p
        from .schemas import StructuralRelation as _SR

        if not gene_scores:
            return

        cand_ids = list(gene_scores.keys())
        # Batched edge lookup. SQLite IN clause capped at ~999 params;
        # chunk candidates if larger. Normal top-k is < 100 so a single
        # query is fine in practice.
        placeholders = ",".join("?" * len(cand_ids))
        rows = self.conn.execute(
            f"SELECT gene_id_a AS child, gene_id_b AS parent "
            f"FROM gene_relations "
            f"WHERE gene_id_a IN ({placeholders}) AND relation = ?",
            (*cand_ids, int(_SR.CHUNK_OF)),
        ).fetchall()
        if not rows:
            return

        # parent -> set of children hit
        from collections import defaultdict
        parent_children: Dict[str, set] = defaultdict(set)
        for r in rows:
            parent_children[r["parent"]].add(r["child"])
        if party_id is not None:
            visible = self._party_visible_ids(self.conn.cursor(), parent_children, party_id)
            parent_children = {p: c for p, c in parent_children.items() if p in visible}

        for parent_gid, children in parent_children.items():
            n_hits = len(children)
            if n_hits < 2:
                continue  # co-activation requires ≥ 2 children

            child_score_sum = sum(gene_scores.get(c, 0.0) for c in children)
            co_activation_bonus = 1.0 + 0.1 * log1p(n_hits)
            aggregated = child_score_sum * co_activation_bonus

            if parent_gid in gene_scores:
                # Parent fired on its own; add aggregated bonus instead of replacing.
                gene_scores[parent_gid] += aggregated
            else:
                gene_scores[parent_gid] = aggregated

            # Aggregate per-tier contributions from children.
            agg_tiers: Dict[str, float] = {}
            for child_gid in children:
                for tier, val in tier_contrib.get(child_gid, {}).items():
                    agg_tiers[tier] = agg_tiers.get(tier, 0.0) + val
            agg_tiers["parent_coactivation"] = round(aggregated, 3)
            agg_tiers["chunks_hit"] = n_hits

            existing = tier_contrib.get(parent_gid, {})
            for tier, val in agg_tiers.items():
                existing[tier] = existing.get(tier, 0.0) + val if tier not in ("chunks_hit",) else val
            tier_contrib[parent_gid] = existing

    # ── Layered fingerprints: parent-pull reassembly ──────────────────

    def reassemble(self, parent_gene_id: str, separator: str = "\n\n") -> dict:
        """Reassemble a file-level parent document into its full content.

        Reads the parent's ``codons`` field (ordered list of child gene_ids),
        fetches each child's content from the documents table, sorts by
        ``promoter.sequence_index`` for deterministic ordering, and joins
        with the given separator.

        See docs/FUTURE/LAYERED_FINGERPRINTS.md for the design.

        Returns:
            {
                "content":          <stitched text>,
                "source_id":        <original file path>,
                "chunk_count":      <N>,
                "reassembled_from": [<child gene_ids in sequence order>],
                "missing_children": [<child gene_ids that no longer exist>],
            }

        Raises:
            ValueError: gene_id does not exist, or is not a parent document.
        """
        from .schemas import StructuralRelation as _SR  # local import, cycle-safe

        cur = self.conn.cursor()
        row = cur.execute(
            "SELECT gene_id, content, codons, source_id, key_values "
            "FROM genes WHERE gene_id = ?",
            (parent_gene_id,),
        ).fetchone()
        if row is None:
            raise ValueError(f"gene_id {parent_gene_id!r} not found")

        # Parent detection: key_values contains "is_parent=true"
        kv_raw = row["key_values"] or "[]"
        try:
            kv = json_loads(kv_raw) if isinstance(kv_raw, str) else kv_raw
        except Exception:
            kv = []
        is_parent = any(
            isinstance(k, str) and k.lower() == "is_parent=true" for k in kv
        )
        if not is_parent:
            raise ValueError(
                f"gene_id {parent_gene_id!r} is not a parent gene "
                f"(missing is_parent=true marker in key_values)"
            )

        codons_raw = row["codons"] or "[]"
        try:
            child_ids = json_loads(codons_raw) if isinstance(codons_raw, str) else codons_raw
        except Exception:
            child_ids = []
        if not child_ids:
            raise ValueError(f"parent {parent_gene_id!r} has empty codons list")

        # Batched fetch of children.
        placeholders = ",".join("?" * len(child_ids))
        child_rows = cur.execute(
            f"SELECT gene_id, content, promoter FROM genes "
            f"WHERE gene_id IN ({placeholders})",
            tuple(child_ids),
        ).fetchall()

        found = {r["gene_id"]: r for r in child_rows}
        missing = [cid for cid in child_ids if cid not in found]
        if missing:
            log.warning(
                "reassemble(%s): %d missing children — stitched output will skip them",
                parent_gene_id, len(missing),
            )

        def _seq_index(r) -> int:
            try:
                p = json_loads(r["promoter"]) if r["promoter"] else {}
            except Exception:
                p = {}
            idx = p.get("sequence_index") if isinstance(p, dict) else None
            return idx if isinstance(idx, int) else 0

        ordered = sorted(
            (found[cid] for cid in child_ids if cid in found),
            key=_seq_index,
        )

        stitched = separator.join(r["content"] or "" for r in ordered)
        return {
            "content": stitched,
            "source_id": row["source_id"],
            "chunk_count": len(child_ids),
            "reassembled_from": [r["gene_id"] for r in ordered],
            "missing_children": missing,
        }

    # ── Compaction (decay stale documents) ──────────────────────────────

    def compact(self) -> int:
        """
        Check documents for source file changes. No time-based decay.

        Documents are NEVER removed by time alone. Knowledge doesn't expire.
        Only two things change a document's state:

        1. SOURCE CHANGED: if gene.source_id points to a file whose mtime
           is newer than last_accessed, decay_score drops to 0.5 (AGING)
           and lifecycle tier moves to EUCHROMATIN. The document is still queryable
           but the system knows it's outdated. Re-ingesting resets it.
           A document that is already hidden (HETEROCHROMATIN) stays so.

        2. EXPLICIT SPLICE: the compressor's splice operation cuts introns
           per-query (irrelevant fragments). This is the RNA splicing analog —
           relevance filtering happens at retrieval time, not storage time.

        Time since last access is used ONLY for retrieval priority
        (recently accessed documents rank higher in query results), never
        for deletion or decay.

        Returns the number of documents marked as source-changed.
        """
        if self.read_only:
            log.debug("read_only: skipping compact")
            return 0
        cur = self.conn.cursor()
        change_detected = 0

        # W2.3 Phase A: the mtime probes in the loop are filesystem I/O, so
        # the write lock is NOT held across the whole sweep — each UPDATE
        # is locked individually (write order and semantics unchanged; a
        # concurrent committer may publish a prefix of the sweep, which is
        # exactly as safe as the pre-lock behavior since every UPDATE here
        # is final-intent with no rollback path).
        with self._write_lock:
            rows = cur.execute(
                "SELECT gene_id, epigenetics, chromatin, source_id FROM genes "
                "WHERE chromatin < ?",
                (int(ChromatinState.HETEROCHROMATIN),),
            ).fetchall()

        for row in rows:
            source_id = row["source_id"]
            if not source_id or not os.path.exists(source_id):
                continue

            try:
                file_mtime = os.path.getmtime(source_id)
            except OSError:
                continue

            epi = parse_epigenetics(row["epigenetics"], use_cache=False)

            if file_mtime > epi.last_accessed:
                # Source changed — document is outdated but NOT removed
                epi.decay_score = min(epi.decay_score, 0.5)
                new_chromatin = int(ChromatinState.EUCHROMATIN)

                # Folder sync may have hidden it since the rows were read.
                with self._write_lock:
                    cur.execute(
                        "UPDATE genes SET epigenetics = ?, chromatin = ? "
                        "WHERE gene_id = ? AND chromatin < ?",
                        (epi.model_dump_json(), new_chromatin, row["gene_id"],
                         int(ChromatinState.HETEROCHROMATIN)),
                    )
                    change_detected += cur.rowcount

        # WS2 review FIX-2: orphaned symbol rows (genes removed out-of-band)
        # are swept as part of the same compaction commit.
        with self._write_lock:
            self._sweep_symbol_orphans()
            self.conn.commit()
        if change_detected:
            log.info("Compaction: %d source changes detected (genes marked EUCHROMATIN)",
                     change_detected)
        return change_detected

    # ── Stats ───────────────────────────────────────────────────────

    def total_genes(self, exact: bool = False) -> int:
        """Bare gene count for the request path.

        2026-08-03 ERB fix: every hot-path consumer of ``stats()``
        (_compute_health, _build_abstain_window, the proxy munge,
        /admin/swap-db) only ever read ``total_genes`` — but paid the
        SUM(LENGTH(content))/SUM(LENGTH(complement)) full scans too:
        11.1s warm / 72.7s cold per call on the 829k-gene / 49GB bed.
        COUNT(*) alone measured 29ms on the same bed.

        2026-12-03: the per-query COUNT(*) was still ~23 ms of a ~485 ms
        ERB 947k query, for a number that only feeds ``genes_available``
        and the empty-store check. By default this now shares the
        ``corpus_size()`` memo (exact after this store's own writes; other
        processes' writes seen within ``_CORPUS_SIZE_TTL``). ``exact=True``
        refreshes the snapshot and recounts, for admin routes.
        """
        if not exact:
            return self.corpus_size()
        self._refresh_snapshot()
        return int(
            self.read_conn.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
        )

    def stats(self) -> Dict:
        self._refresh_snapshot()  # See latest WAL state
        # Perf slice 2: pure-read aggregates on the (per-thread) reader.
        # These full-table scans ran on the shared writer ("authoritative")
        # and were the second c=2 livelock site after the co-activation
        # expansion (py-spy: both threads spinning here via
        # _compute_health). The WAL reader sees every committed row, and
        # _refresh_snapshot() above already advanced the snapshot — the
        # authority argument bought nothing but the collision.
        cur = self.read_conn.cursor()

        total = cur.execute("SELECT COUNT(*) FROM genes").fetchone()[0]
        by_chromatin = cur.execute(
            "SELECT chromatin, COUNT(*) FROM genes GROUP BY chromatin"
        ).fetchall()

        chromatin_counts = {}
        for r in by_chromatin:
            try:
                key = ChromatinState(int(r[0])).name if r[0] is not None else "UNKNOWN"
            except (ValueError, TypeError):
                key = "UNKNOWN"
            chromatin_counts[key] = chromatin_counts.get(key, 0) + r[1]

        total_raw = cur.execute(
            "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM genes"
        ).fetchone()[0]
        total_compressed = cur.execute(
            "SELECT COALESCE(SUM(LENGTH(complement)), 0) FROM genes"
        ).fetchone()[0]

        # Compression tier distribution
        tier_counts = {0: 0, 1: 0, 2: 0}
        try:
            by_tier = cur.execute(
                "SELECT COALESCE(compression_tier, 0), COUNT(*) FROM genes "
                "GROUP BY COALESCE(compression_tier, 0)"
            ).fetchall()
            for r in by_tier:
                tier_counts[int(r[0])] = r[1]
        except Exception:
            pass  # Column may not exist yet on old schemas

        return {
            "total_genes": total,
            "open": chromatin_counts.get("OPEN", 0),
            "euchromatin": chromatin_counts.get("EUCHROMATIN", 0),
            "heterochromatin": chromatin_counts.get("HETEROCHROMATIN", 0),
            "total_chars_raw": total_raw,
            "total_chars_compressed": total_compressed,
            "compression_ratio": total_raw / max(total_compressed, 1),
            "compression_tiers": {
                "open_full": tier_counts[0],
                "euchromatin_summary": tier_counts[1],
                "heterochromatin_cold": tier_counts[2],
            },
        }

    # ── Get single document ─────────────────────────────────────────────

    def get_doc(
        self,
        gene_id: str,
        *,
        query_scope: Optional[QueryScope] = None,
        party_id: Optional[str] = None,
    ) -> Optional[Gene]:
        """The document, or None if it is missing, out of scope, or owned by a
        party other than ``party_id`` (``None``: no party check)."""
        # read_conn, not the shared writer: /context calls this while another
        # request's touch_genes holds _write_lock mid-UPDATE on conn, and two
        # threads on one connection hard-deadlock on py3.14 sqlite3.
        if query_scope is not None and not query_scope.is_unrestricted:
            if gene_id not in filter_gene_ids_by_scope(
                self.read_conn.cursor(), [gene_id], query_scope,
            ):
                return None
        if party_id is not None and not self._party_visible_ids(
            self.read_conn.cursor(), [gene_id], party_id,
        ):
            return None
        row = self.read_conn.execute(
            "SELECT * FROM genes WHERE gene_id = ?", (gene_id,)
        ).fetchone()
        return self._row_to_gene(row) if row else None

    def get_source_documents(
        self,
        source_ids: List[str],
        *,
        party_id: Optional[str] = None,
        query_scope: Optional[QueryScope] = None,
    ) -> List[Gene]:
        """Read complete documents from selected sources using the source index."""
        if query_scope is not None and query_scope.deny_all:
            return []
        sources = sorted({source for source in source_ids if source})
        documents = []
        party_filter = ""
        party_params = []
        if party_id is not None:
            party_filter = (" AND (gene_id IN (SELECT gene_id FROM gene_attribution WHERE party_id = ?)"
                            " OR gene_id NOT IN (SELECT gene_id FROM gene_attribution))")
            party_params = [party_id]
        for start in range(0, len(sources), 400):
            batch = sources[start:start + 400]
            rows = self.read_conn.execute(
                "SELECT * FROM genes WHERE chromatin < 2 AND source_id IN (" + ",".join("?" for _ in batch) + ")" + party_filter,
                batch + party_params,
            ).fetchall()
            documents.extend(self._row_to_gene(row) for row in rows)
        if query_scope is not None and not query_scope.is_unrestricted and documents:
            allowed = filter_gene_ids_by_scope(
                self.read_conn.cursor(), (d.gene_id for d in documents), query_scope,
            )
            documents = [d for d in documents if d.gene_id in allowed]
        return sorted(documents, key=lambda d: (d.source_id, d.promoter.sequence_index or 0, d.gene_id))

    # ── Citation lookup (polymorphic with ShardedGenomeAdapter) ─────────

    def get_citation_rows(
        self,
        gene_ids: List[str],
        *,
        query_scope: Optional[QueryScope] = None,
    ) -> Dict[str, Dict]:
        """Return source_id + parsed promoter tags for a batch of gene_ids.

        Used by /context and packet-builder citation construction. Mirrors
        ``ShardedGenomeAdapter.get_citation_rows`` so callers don't need to
        branch on adapter type. Missing ids are simply absent from the
        return map.

        Return shape (per gene_id):
            ``{"source_id": str, "domains": list[str], "entities": list[str]}``
        """
        if not gene_ids:
            return {}
        scoped_ids = list(gene_ids)
        if query_scope is not None and not query_scope.is_unrestricted:
            allowed = filter_gene_ids_by_scope(
                self.read_conn.cursor(), scoped_ids, query_scope,
            )
            scoped_ids = [gid for gid in scoped_ids if gid in allowed]
            if not scoped_ids:
                return {}
        ph = ",".join("?" * len(scoped_ids))
        rows = self.read_conn.cursor().execute(
            f"SELECT gene_id, source_id, promoter FROM genes "
            f"WHERE gene_id IN ({ph})",
            scoped_ids,
        ).fetchall()
        out: Dict[str, Dict] = {}
        for r in rows:
            domains: List[str] = []
            entities: List[str] = []
            if r["promoter"]:
                try:
                    prom = parse_promoter(r["promoter"])
                    if prom is not None:
                        domains = list(prom.domains)
                        entities = list(prom.entities)
                except Exception:
                    pass
            out[r["gene_id"]] = {
                "source_id": r["source_id"] or "",
                "domains": domains,
                "entities": entities,
            }
        return out

    # ── Health logging ─────────────────────────────────────────────

    def log_health(
        self,
        query: str,
        ellipticity: float,
        coverage: float,
        density: float,
        freshness: float,
        genes_expressed: int,
        genes_available: int,
        status: str,
    ) -> None:
        """Record a health signal for historical tracking."""
        if self.read_only:
            log.debug("read_only: skipping log_health")
            return
        # Perf slice 2: log_health runs on EVERY build (intentionally
        # outside the read_only gate) — the first always-on unlocked
        # committer to be locked. Unlocked, two concurrent builds steal
        # each other's implicit transaction ("cannot commit - no
        # transaction is active") or hard-deadlock inside the INSERT on
        # py3.14 sqlite3. Remaining unlocked committers: W2.3 Phase A.
        with self._write_lock:
            self.conn.execute(
                "INSERT INTO health_log (timestamp, query, ellipticity, coverage, "
                "density, freshness, genes_expressed, genes_available, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (clock.now(), query, ellipticity, coverage, density, freshness,
                 genes_expressed, genes_available, status),
            )
            self.conn.commit()

    def health_history(self, limit: int = 50) -> List[Dict]:
        """Return recent health signals, newest first."""
        # read_conn: /health/history must not queue behind an ingest on the writer.
        rows = self.read_conn.execute(
            "SELECT timestamp, query, ellipticity, coverage, density, freshness, "
            "genes_expressed, genes_available, status "
            "FROM health_log ORDER BY id DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "timestamp": r[0],
                "query": r[1],
                "ellipticity": r[2],
                "coverage": r[3],
                "density": r[4],
                "freshness": r[5],
                "genes_expressed": r[6],
                "genes_available": r[7],
                "status": r[8],
            }
            for r in rows
        ]

    def health_summary(self) -> Dict:
        """Aggregate health stats across all logged queries."""
        # read_conn: /stats runs this on the event loop, so it must not wait on
        # an ingest that is using the writer.
        cur = self.read_conn.cursor()
        total = cur.execute("SELECT COUNT(*) FROM health_log").fetchone()[0]
        if total == 0:
            return {"total_queries": 0, "avg_ellipticity": 0, "status_counts": {}}

        avg = cur.execute(
            "SELECT AVG(ellipticity), AVG(coverage), AVG(density), AVG(freshness) "
            "FROM health_log"
        ).fetchone()

        status_counts = {}
        for row in cur.execute(
            "SELECT status, COUNT(*) FROM health_log GROUP BY status"
        ).fetchall():
            status_counts[row[0]] = row[1]

        return {
            "total_queries": total,
            "avg_ellipticity": round(avg[0], 4),
            "avg_coverage": round(avg[1], 4),
            "avg_density": round(avg[2], 4),
            "avg_freshness": round(avg[3], 4),
            "status_counts": status_counts,
        }

    # ── FTS5 index rebuild ────────────────────────────────────────────

    def rebuild_fts(self) -> int:
        """Rebuild the FTS5 index from all documents. Returns count indexed.

        Includes source_id + tags in the searchable content so
        tag-based knowledge survives rebuilds. At 100K+ documents this takes
        several seconds — prefer incremental sync for normal operation.
        """
        if not self._fts_available:
            log.warning("FTS5 not available — cannot rebuild")
            return 0

        import time as _time
        t0 = _time.time()
        cur = self.conn.cursor()

        # W2.3 Phase A: DELETE+INSERT+commit is one writer transaction —
        # hold the write lock for the whole section (all SQLite work).
        with self._write_lock:
            if self._fts_external:
                # Issue #338: external-content form — the special 'rebuild'
                # command repopulates the index from the backing view in one
                # pass (plain DELETE is not legal on this form).
                from .storage.indexes import rebuild_external_fts
                rebuild_external_fts(cur)
            else:
                # Clear and repopulate with enriched content
                cur.execute("DELETE FROM genes_fts")
                cur.execute(
                    "INSERT INTO genes_fts(gene_id, content, complement) "
                    "SELECT g.gene_id, "
                    "  COALESCE(g.source_id,'') || ' ' || "
                    "  COALESCE((SELECT GROUP_CONCAT(pi.tag_value, ' ') "
                    "    FROM promoter_index pi WHERE pi.gene_id = g.gene_id), '') "
                    "  || ' ' || g.content, "
                    "  COALESCE(g.complement, '') "
                    "FROM genes g"
                )
            self.conn.commit()
        count = cur.execute("SELECT COUNT(*) FROM genes_fts").fetchone()[0]
        elapsed = _time.time() - t0
        log.info("FTS5 index rebuilt: %d genes indexed in %.1fs", count, elapsed)
        return count

    # ── WAL refresh ────────────────────────────────────────────────

    def refresh(self) -> None:
        """Refresh WAL snapshot to see changes from external writers.

        Primary mechanism: commit() releases the implicit read transaction,
        forcing the next SELECT to start a new snapshot. This is the
        lightweight Tier 1 fix — no connection churn.

        Fallback: if the connection is in a bad state, close and reopen.
        """
        # External writers may have changed the row count: drop the
        # corpus_size()/total_genes() memo too.
        self._invalidate_corpus_size()
        try:
            self._refresh_snapshot()
            # Verify the connection is healthy. If another thread is writing
            # on it, skip: the probe would queue behind that statement.
            if self._write_lock.acquire(blocking=self.path == ":memory:"):
                try:
                    self.conn.execute("SELECT 1").fetchone()
                finally:
                    self._write_lock.release()
        except Exception:
            log.warning("Snapshot refresh failed, reopening connection", exc_info=True)
            # W2.3 Phase A: hold the write lock across the close→reopen so
            # no writer holds a cursor on a dying connection (same rule as
            # vacuum()).
            with self._write_lock:
                try:
                    self.conn.close()
                except Exception:
                    pass
                self.conn = self._open_writer_conn()

    # ── Close ───────────────────────────────────────────────────────

    def checkpoint(self, mode: str = "PASSIVE") -> None:
        """
        Force a WAL checkpoint to flush data from WAL to main database.

        Modes:
            PASSIVE  — non-blocking, skips frames held by readers (~5ms)
            FULL     — blocks until all frames are checkpointed
            TRUNCATE — like FULL, then truncates WAL file to zero bytes

        Call periodically during bulk ingest to prevent data loss on crash.
        Recommended cadence: PASSIVE every 50 documents, TRUNCATE every 500.
        """
        mode = mode.upper()
        if mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            mode = "PASSIVE"
        try:
            # Best-effort: release the reader's WAL snapshot before checkpointing
            # so a TRUNCATE can actually advance. Safe no-op when the reader is
            # already in autocommit mode (isolation_level=None).
            if self._reader is not None:
                try:
                    self._reader.commit()
                except Exception:
                    pass
            # W2.3 Phase A: wal_checkpoint writes on the shared writer
            # connection — unlocked it interleaves with an in-flight
            # writer's statements (py3.14 deadlock class). Lock exactly
            # the execute; the telemetry/log tail stays outside.
            with self._write_lock:
                row = self.conn.execute(
                    f"PRAGMA wal_checkpoint({mode})"
                ).fetchone()
            # Returns (busy, log_pages, checkpointed_pages). busy=1 means a
            # reader was holding a snapshot and the checkpoint was incomplete.
            if row and row[0]:
                log.warning(
                    "WAL checkpoint (%s) blocked by reader: %d/%d pages flushed",
                    mode, row[2] or 0, row[1] or 0,
                )
                try:
                    from .telemetry import genome_checkpoint_blocked_counter
                    genome_checkpoint_blocked_counter().add(
                        1, {"mode": mode}
                    )
                except Exception:
                    pass
            else:
                log.debug(
                    "WAL checkpoint (%s) completed: %d pages flushed",
                    mode, (row[2] if row else 0) or 0,
                )
        except Exception:
            log.warning("WAL checkpoint (%s) failed", mode, exc_info=True)

    def emit_wal_health_gauges(self) -> None:
        """Emit cymatix_genome_wal_size_bytes gauge for the current knowledge store WAL.

        Intended to be called from a background task every ~30 s. No-op for
        in-memory knowledge stores and when OTel is disabled (noop instruments drop the
        call silently). Never raises — failures are logged at DEBUG level.
        """
        if self.path == ":memory:":
            return
        try:
            wal_path = self.path + "-wal"
            wal_size = os.path.getsize(wal_path) if os.path.exists(wal_path) else 0
            from .telemetry import genome_wal_size_gauge
            genome_wal_size_gauge().set(wal_size)
        except Exception:
            log.debug("emit_wal_health_gauges failed", exc_info=True)

    def vacuum(self) -> Dict[str, int]:
        """
        Reclaim free pages from the knowledge store database.

        After large-scale operations (thinning, compaction, source-change
        repair) SQLite holds deleted pages until a VACUUM releases them.
        For a heavily-thinned knowledge store this can be 30-50% of the file size.

        This method:
          1. Checkpoints the WAL so all data is in the main DB file
          2. Closes the long-lived connection (VACUUM needs exclusive access)
          3. Runs VACUUM via a dedicated connection
          4. Reopens the long-lived connection

        Returns:
            dict with before/after sizes in bytes, and bytes reclaimed.

        Warning: VACUUM is a full-file rewrite — it temporarily doubles disk
        usage and blocks all writers. Run during maintenance windows.
        """
        import os
        path = self.path
        before = os.path.getsize(path) if os.path.exists(path) else 0

        # W2.3 Phase A: hold the write lock across the entire flush→close→
        # VACUUM→reopen sequence so no thread can be mid-statement on a
        # connection that is about to be closed underneath it. Everything
        # inside is SQLite work (VACUUM included) — the size probes stay
        # outside the lock.
        with self._write_lock:
            # Flush WAL and close the main connection
            try:
                self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                self.conn.commit()
            except Exception:
                log.warning("Pre-VACUUM WAL checkpoint failed", exc_info=True)
            try:
                _native.clear_scan_pool(self.path)
            except Exception:
                log.debug("Pre-VACUUM native scan pool release failed", exc_info=True)
            try:
                _native.clear_bm25_pool(f"{self.path}.tantivy")
            except Exception:
                log.debug("Pre-VACUUM native bm25 pool release failed", exc_info=True)
            try:
                self.conn.close()
            except Exception:
                pass

            # Run VACUUM on a fresh, autocommit connection
            try:
                vac_conn = sqlite3.connect(path)
                vac_conn.isolation_level = None  # autocommit — VACUUM requires it
                vac_conn.execute("VACUUM")
                vac_conn.close()
                log.info("VACUUM completed on %s", path)
            except Exception:
                log.warning("VACUUM failed", exc_info=True)

            # Reopen the long-lived connection
            self.conn = self._open_writer_conn()

        after = os.path.getsize(path) if os.path.exists(path) else 0
        reclaimed = before - after

        return {
            "before_bytes": before,
            "after_bytes": after,
            "reclaimed_bytes": reclaimed,
            "reclaimed_pct": round(reclaimed / max(before, 1) * 100, 1),
        }

    # ── Cold-storage compression (ΣĒMA-based lifecycle tier tiers) ──────

    TIER_OPEN = 0           # Full fidelity — hot retrieval pool
    TIER_EUCHROMATIN = 1    # Summary + ΣĒMA — warm, reduced storage
    TIER_HETEROCHROMATIN = 2  # ΣĒMA + metadata only — cold, ~90% smaller

    def compute_density_score(self, gene: Gene) -> float:
        """
        Information density score for a document. Higher = more valuable.

        Combines:
          - Entity/domain tag count (tags richness)
          - Key-value extraction count (factual density)
          - Content length efficiency (short + rich > long + sparse)
          - Access count (usage signal from signals)

        Uses a content-length floor (100 chars) in the denominator to
        prevent tiny-content documents from producing nonsensical tag-density
        scores of 20+. See _DENSITY_CONTENT_LENGTH_FLOOR above.
        """
        tag_count = len(gene.promoter.domains) + len(gene.promoter.entities)
        kv_count = len(gene.key_values) if gene.key_values else 0
        # Floor the content length so a 30-char document with 5 tags doesn't
        # produce tag_density = 166 and break all downstream thresholds
        effective_len = max(len(gene.content), _DENSITY_CONTENT_LENGTH_FLOOR)

        # Normalize: tags per KB of (effective) content
        tag_density = tag_count / (effective_len / 1000.0)
        kv_density = kv_count / (effective_len / 1000.0)
        access = gene.epigenetics.access_count

        # Weighted combination (tag density dominates)
        score = (
            tag_density * 0.4
            + kv_density * 0.3
            + min(access / 10.0, 1.0) * 0.2
            + (1.0 if gene.complement and len(gene.complement) > 50 else 0.0) * 0.1
        )
        return score

    def apply_density_gate(self, gene: Gene) -> tuple[ChromatinState, str]:
        """
        Decide the lifecycle tier for a document at ingest time.

        Returns (chromatin_state, reason) — reason is one of:
            "deny_list"           : source path matches structural deny list
            "low_score_hetero"    : score below heterochromatin threshold
            "low_score_euchro"    : score below euchromatin threshold
            "access_rate_override": active in the windowed-rate sense
                                    (Phase 1 slice 2 — preferred when the
                                    document's recent_accesses buffer has data)
            "access_override"     : accessed >= _DENSITY_ACCESS_OVERRIDE
                                    times monotonically (legacy fallback for
                                    documents whose rate buffer is empty)
            "open"                : high score or unknown source, keep OPEN

        Never raises. Never touches the database. Pure decision function.

        The gate has three stages:
          1. Path deny list (fast-reject for structural noise)
          2. Access override (never demote frequently-used documents)
             2a. Windowed access-rate (preferred — sharper signal)
             2b. Monotonic access-count (legacy fallback for empty buffers)
          3. Score-based demotion (tag + KV density with recalibrated thresholds)

        Stages 2a and 2b run BEFORE the score check so that a document
        that's been touched multiple times can't be killed by a batch
        compact_genome sweep just because its static content is sparse.

        Stage 2a is a strict improvement on Stage 2b: it distinguishes
        "actively used right now" from "popular at some point in the
        past." Stage 2b remains as the fallback because all documents that
        pre-date the slice 1 schema change have empty recent_accesses
        buffers and need the monotonic counter to remain a valid signal
        until they're touched again under the slice 2 wiring.
        """
        # Stage 1: structural deny list (#207 item 5: honors this store's
        # configured deny_list_extra / locale_demotion_enabled)
        if is_denied_source(gene.source_id, deny_re=self._deny_re):
            return ChromatinState.HETEROCHROMATIN, "deny_list"

        # Stage 2a: windowed access-rate override (preferred)
        # Empty buffer → access_rate returns 0.0 → falls through to 2b cleanly.
        if gene.epigenetics:
            rate_threshold = _DENSITY_RATE_MIN_HITS / _DENSITY_RATE_WINDOW
            if gene.epigenetics.access_rate(_DENSITY_RATE_WINDOW) >= rate_threshold:
                return ChromatinState.OPEN, "access_rate_override"

        # Stage 2b: monotonic access-count override (legacy fallback)
        access = gene.epigenetics.access_count if gene.epigenetics else 0
        if access >= _DENSITY_ACCESS_OVERRIDE:
            return ChromatinState.OPEN, "access_override"

        # Stage 3: score-based demotion
        score = self.compute_density_score(gene)
        if score < _DENSITY_HETEROCHROMATIN_THRESHOLD:
            return ChromatinState.HETEROCHROMATIN, "low_score_hetero"
        if score < _DENSITY_EUCHROMATIN_THRESHOLD:
            return ChromatinState.EUCHROMATIN, "low_score_euchro"
        return ChromatinState.OPEN, "open"

    def compress_to_euchromatin(self, gene_id: str) -> bool:
        """
        Compress a document to EUCHROMATIN tier: drop raw content, keep summary.

        Keeps: complement, fragments, tags, signals, embedding, key_values
        Drops: content (replaced with pointer to source_id for unwinding)

        The FTS5 index keeps the full text, so the document stays findable by
        it; ``storage.indexes.fetch_indexed_fts_row`` is what removes it later.
        """
        from .storage.indexes import COMPRESSED_PREFIX
        # W2.3 Phase A: check-then-write + commit on the shared writer —
        # hold the write lock for the whole section (see log_health).
        with self._write_lock:
            cur = self.conn.cursor()
            row = cur.execute(
                "SELECT source_id, complement FROM genes WHERE gene_id = ?",
                (gene_id,),
            ).fetchone()
            if not row or not row["complement"]:
                return False

            # Issue #372: _write_unit = commit here standalone, SAVEPOINT
            # inside a deferred_commits() document scope (per-strand tier
            # demotion folds into the document's single commit).
            with self._write_unit():
                cur.execute(
                    "UPDATE genes SET content = ?, compression_tier = 1 WHERE gene_id = ?",
                    (f"{COMPRESSED_PREFIX}{row['source_id'] or 'unknown'}", gene_id),
                )
        log.debug("Compressed gene %s to EUCHROMATIN", gene_id)
        return True

    def compress_to_heterochromatin(self, gene_id: str) -> bool:
        """
        Move a document to HETEROCHROMATIN tier (cold storage).

        As of 2026-04-10 (C.1 of B→C), this is **non-destructive**. The
        function only flips the ``chromatin`` and ``compression_tier``
        flags — it does NOT drop ``content``, ``complement``, ``codons``,
        SPLADE terms, or FTS5 index entries.

        Rationale: the lifecycle tier flag + ``WHERE chromatin < HETEROCHROMATIN``
        filter on all hot-tier retrieval paths already excludes demoted
        documents from normal ``/context`` queries. Destroying the underlying
        content eliminated any possibility of cold-tier retrieval (via
        ΣĒMA cosine similarity on the retained embedding) actually
        returning useful data — you'd match the embedding but have
        nothing to show.

        With content preserved, the cold-tier retrieval path added in C.2
        can reactivate demoted documents on-demand for queries that specifically
        need them. The storage cost is modest — SPLADE terms and FTS5
        index entries are small per-document — and the optional nature of
        cold-tier retrieval means hot queries are unaffected.

        Callers who explicitly want to reclaim disk space on a known-dead
        document can call ``delete_gene()`` instead. Heterochromatin is now
        strictly a **tier flag**, not a destructive compression.

        Keeps: everything (content, complement, fragments, SPLADE, FTS5)
        Flips: ``chromatin = 2``, ``compression_tier = 2``
        """
        if self.read_only:
            log.debug("read_only: skipping compress_to_heterochromatin")
            return False
        # W2.3 Phase A: check-then-write + commit on the shared writer —
        # hold the write lock for the whole section. Cache invalidation stays
        # OUTSIDE the lock (mirrors upsert_doc / delete_gene).
        with self._write_lock:
            cur = self.conn.cursor()
            row = cur.execute(
                "SELECT source_id FROM genes WHERE gene_id = ?",
                (gene_id,),
            ).fetchone()
            if not row:
                return False

            # Issue #372: _write_unit = commit here standalone, SAVEPOINT
            # inside a deferred_commits() document scope.
            with self._write_unit():
                cur.execute(
                    "UPDATE genes SET chromatin = 2, compression_tier = 2 "
                    "WHERE gene_id = ?",
                    (gene_id,),
                )
        log.debug("Moved gene %s to HETEROCHROMATIN (non-destructive)", gene_id)
        return True

    def live_gene_ids_for_source(self, source_id: str) -> List[str]:
        """gene_ids of this source still in a hot tier (chromatin < 2)."""
        with self._write_lock:
            rows = self.conn.execute(
                "SELECT gene_id FROM genes WHERE source_id = ? AND chromatin < 2",
                (source_id,),
            ).fetchall()
        return [r[0] for r in rows]

    def tombstone_genes(self, gene_ids: Iterable[str]) -> List[str]:
        """Soft-tombstone each gene (``compress_to_heterochromatin``: tier
        flag only, content kept). Returns the ids actually demoted; a gene
        that fails is logged and skipped so one bad row cannot strand the
        rest."""
        done: List[str] = []
        for gid in gene_ids:
            try:
                if self.compress_to_heterochromatin(gid):
                    done.append(gid)
            except Exception:
                log.warning("Tombstone failed for gene %s", gid, exc_info=True)
        return done

    def delete_gene(self, gene_id: str) -> bool:
        """Hard-delete a document and every row that references it.

        The reclaim-disk-space counterpart to the non-destructive
        ``compress_to_heterochromatin()`` (whose docstring has promised this
        API since 2026-04-10). Removes, in one locked transaction:

          - the ``genes`` row itself
          - per-gene index rows: FTS5, promoter_index, entity_graph,
            path_key_index, filename_index, splade_terms
          - ``symbol_defs`` rows (WS2 review FIX-2 — symbol rows must not
            outlive their gene)
          - ``gene_relations`` edges touching the gene in EITHER direction
            (SYMBOL_REF, CHUNK_OF, and typed relations alike — any edge
            touching a dead gene is an orphan edge)
          - ``harmonic_links`` edges in either direction

        Returns True if a genes row was deleted, False if the id was unknown
        (index cleanup still runs, so calling this on an already-deleted
        gene sweeps any leftover rows).
        """
        # Optional tables (old schemas / disabled features) — guarded so a
        # missing table degrades to a no-op instead of aborting the delete.
        optional_tables = (
            "promoter_index", "entity_graph", "path_key_index",
            "filename_index", "splade_terms", "symbol_defs",
        )
        with self._write_lock:
            cur = self.conn.cursor()
            try:
                if self._fts_available:
                    if self._fts_external:
                        # Issue #338: external-content delete discipline —
                        # hand the index the prior indexed values via the
                        # special 'delete' insert, read from the backing
                        # view BEFORE the genes/promoter rows go away
                        # (afterwards the token stream is unrecoverable).
                        from .storage.indexes import (
                            fetch_indexed_fts_row,
                            fts_delete_row,
                        )
                        prior_fts_row = fetch_indexed_fts_row(cur, gene_id)
                        if prior_fts_row is not None:
                            fts_delete_row(cur, prior_fts_row)
                    else:
                        from .storage.indexes import fts_delete_gene_legacy
                        fts_delete_gene_legacy(cur, gene_id)
                for table in optional_tables:
                    try:
                        cur.execute(
                            f"DELETE FROM {table} WHERE gene_id = ?", (gene_id,)
                        )
                    except sqlite3.OperationalError:
                        pass  # table absent on this schema
                cur.execute(
                    "DELETE FROM gene_relations "
                    "WHERE gene_id_a = ? OR gene_id_b = ?",
                    (gene_id, gene_id),
                )
                try:
                    cur.execute(
                        "DELETE FROM harmonic_links "
                        "WHERE gene_id_a = ? OR gene_id_b = ?",
                        (gene_id, gene_id),
                    )
                except sqlite3.OperationalError:
                    pass
                res = cur.execute(
                    "DELETE FROM genes WHERE gene_id = ?", (gene_id,)
                )
                deleted = bool(res.rowcount)
                self.conn.commit()
            except Exception:
                # Mirror upsert_doc: discard the partial transaction so it
                # cannot ride along with the next caller's commit.
                self.conn.rollback()
                raise

        if deleted:
            self._invalidate_corpus_size()
            log.debug("Deleted gene %s (+ index, symbol, and edge rows)", gene_id)
        return deleted

    def _sweep_symbol_orphans(self) -> int:
        """Delete symbol rows whose gene no longer exists (WS2 review FIX-2).

        Genes removed out-of-band (external cleanup scripts, raw SQL) leave
        ``symbol_defs`` rows and SYMBOL_REF ``gene_relations`` edges behind;
        this sweep runs from both compaction passes (``compact()`` /
        ``compact_genome()``, i.e. the /admin/compact path). Caller owns the
        commit. Returns rows deleted.
        """
        from .schemas import StructuralRelation as _SR

        cur = self.conn.cursor()
        swept = 0
        try:
            swept += cur.execute(
                "DELETE FROM symbol_defs "
                "WHERE gene_id NOT IN (SELECT gene_id FROM genes)"
            ).rowcount or 0
        except sqlite3.OperationalError:
            pass  # symbol_defs absent on this schema
        swept += cur.execute(
            "DELETE FROM gene_relations WHERE relation = ? AND ("
            "  gene_id_a NOT IN (SELECT gene_id FROM genes)"
            "  OR gene_id_b NOT IN (SELECT gene_id FROM genes))",
            (int(_SR.SYMBOL_REF),),
        ).rowcount or 0
        if swept:
            log.info("Compaction: swept %d orphaned symbol rows", swept)
        return swept

    def compact_genome(self, dry_run: bool = False) -> Dict:
        """
        Run a compaction sweep: apply the density gate to every currently-OPEN
        document and demote those that fail it.

        Shares gate logic with ingest-time `apply_density_gate()`, so a document
        that would be demoted by a fresh ingest will also be demoted by a
        retroactive sweep. The three stages are the same:
          1. Structural deny list (Steam, build artifacts, lockfiles, etc.)
          2. Access-count override (access_count >= 5 keeps document OPEN)
          3. Score-based thresholds (< 0.5 hetero, < 1.0 euchro, else open)

        Only operates on documents currently at compression_tier = 0 (OPEN).
        Already-demoted documents are left alone.

        When ``dry_run=True``, returns the same stats without writing to
        the DB. Useful for previewing the impact before running the sweep
        against a live knowledge store.

        Returns a dict with:
            scanned               : number of OPEN documents examined
            to_heterochromatin    : count that would go to HETEROCHROMATIN
            to_euchromatin        : count that would go to EUCHROMATIN
            kept_open             : count that would stay OPEN
            skipped_no_embedding  : count skipped because no ΣĒMA vector exists
            by_reason             : dict of reason counts (deny_list, low_score_*, etc.)
        """
        cur = self.conn.cursor()
        # W2.3 Phase A: the scan is one execute on the shared writer — lock
        # it. The gate loop below is NOT held under the lock (pure-CPU row
        # parsing); the per-row demotions go through compress_to_* which
        # each take the lock around their own execute+commit.
        with self._write_lock:
            rows = cur.execute(
                "SELECT gene_id, content, complement, codons, promoter, "
                "epigenetics, chromatin, embedding, source_id, key_values, "
                "compression_tier "
                "FROM genes WHERE compression_tier = 0"
            ).fetchall()

        stats = {
            "scanned": len(rows),
            "to_euchromatin": 0,
            "to_heterochromatin": 0,
            "kept_open": 0,
            "skipped_no_embedding": 0,
            "by_reason": {},
        }

        for r in rows:
            gene = self._compact_row_to_gene(r)
            if gene is None:
                continue

            new_state, reason = self.apply_density_gate(gene)
            stats["by_reason"][reason] = stats["by_reason"].get(reason, 0) + 1

            if new_state == ChromatinState.OPEN:
                stats["kept_open"] += 1
                continue

            # Deny-listed documents ALWAYS demote — with or without embedding.
            # The whole point of the deny list is "this is structural
            # noise we never want to retrieve again." compress_to_heterochromatin
            # only needs source_id (it strips content, complement, fragments,
            # SPLADE, and FTS). The pre-existing no-embedding guard below
            # was a safety for score-based demotions, where a document might
            # later turn out to be useful and we want the ΣĒMA vector
            # available for reactivation. That reasoning doesn't apply
            # to structural deny-list hits. Previously this guard cost
            # us ~40% of expected demotions on the 2026-04-10 knowledge store
            # (3358 documents with no embeddings, mostly from pre-ΣĒMA
            # bulk ingests like ingest_steam.py).
            if reason == "deny_list":
                if not dry_run:
                    self.compress_to_heterochromatin(gene.gene_id)
                stats["to_heterochromatin"] += 1
                continue

            # Score-based demotions keep the embedding guard — these
            # documents might turn out to be useful later, so we want the
            # ΣĒMA vector available for reactivation via cosine similarity.
            has_embedding = r["embedding"] is not None
            if not has_embedding:
                stats["skipped_no_embedding"] += 1
                stats["kept_open"] += 1
                continue

            if new_state == ChromatinState.EUCHROMATIN:
                if gene.complement and len(gene.complement) > 30:
                    if not dry_run:
                        self.compress_to_euchromatin(gene.gene_id)
                    stats["to_euchromatin"] += 1
                else:
                    # No summary available to preserve; fall through to
                    # heterochromatin which doesn't need one
                    if not dry_run:
                        self.compress_to_heterochromatin(gene.gene_id)
                    stats["to_heterochromatin"] += 1
            elif new_state == ChromatinState.HETEROCHROMATIN:
                if not dry_run:
                    self.compress_to_heterochromatin(gene.gene_id)
                stats["to_heterochromatin"] += 1

        if not dry_run:
            # WS2 review FIX-2: sweep orphaned symbol rows (genes removed
            # out-of-band) whenever the /admin/compact sweep runs for real.
            # W2.3 Phase A: orphan sweep + commit is one writer transaction.
            with self._write_lock:
                self._sweep_symbol_orphans()
                self.conn.commit()
            self.checkpoint("PASSIVE")

        log.info(
            "Compaction sweep (%s): scanned=%d open=%d euchromatin=%d heterochromatin=%d skipped_no_emb=%d",
            "dry-run" if dry_run else "applied",
            stats["scanned"], stats["kept_open"],
            stats["to_euchromatin"], stats["to_heterochromatin"],
            stats["skipped_no_embedding"],
        )
        return stats

    def _compact_row_to_gene(self, row) -> Optional[Gene]:
        """Convert a compact database row to a Document object. Returns None on error.

        Pre-existing bug fix (2026-04-10): the original version passed
        key_values=None when the DB column was NULL, but Gene.key_values
        is declared as list[str] and Pydantic rejects None. Any document
        without extracted KVs (~35% of the 2026-04-10 knowledge store sample)
        silently failed parsing, causing compact_genome to skip them.
        Now we pass [] as the empty-list fallback, matching how other
        list fields (fragments) are handled.
        """
        try:
            def _opt(key: str, default=None):
                try:
                    return row[key]
                except (IndexError, KeyError):
                    return default

            return Gene(
                gene_id=row["gene_id"],
                content=row["content"] or "",
                complement=row["complement"],
                codons=json_loads(row["codons"]) if row["codons"] else [],
                promoter=parse_promoter(row["promoter"]),
                epigenetics=parse_epigenetics(row["epigenetics"]),
                chromatin=ChromatinState(row["chromatin"]),
                embedding=decode_embedding(row["embedding"]),
                source_id=row["source_id"],
                repo_root=_opt("repo_root"),
                source_kind=_opt("source_kind"),
                observed_at=_opt("observed_at"),
                mtime=_opt("mtime"),
                content_hash=_opt("content_hash"),
                volatility_class=_opt("volatility_class"),
                authority_class=_opt("authority_class"),
                support_span=_opt("support_span"),
                last_verified_at=_opt("last_verified_at"),
                key_values=json_loads(row["key_values"]) if row["key_values"] else [],
            )
        except Exception:
            log.debug("Failed to parse gene row %s", row["gene_id"], exc_info=True)
            return None

    def close(self) -> None:
        # Abort an in-flight background index build first (interrupt rolls the
        # CREATE INDEX back); bounded join so close() never hangs on it.
        _b = getattr(self, "_cover_index_builder", None)
        if _b is not None:
            _b.stop()
        self._close_tag_snapshot()
        # #552: stop the Tier-2/3 overlap workers BEFORE clearing the native
        # scan pool, so no worker can open a fresh pooled handle after clear.
        _pool = getattr(self, "_tier_pool", None)
        if _pool is not None:
            self._tier_pool = None
            _pool.shutdown(wait=True, cancel_futures=True)
        # #552: release the native scan's pooled connections to this file, so
        # it can be deleted or replaced after close (Windows refuses while open).
        try:
            _native.clear_scan_pool(self.path)
            self.__dict__.pop("_tantivy_overlay", None)
            _native.clear_bm25_pool(f"{self.path}.tantivy")
            _native.tagidx_release(f"{self.path}.tagidx")
        except Exception:
            log.debug("native scan pool release failed", exc_info=True)
        self.checkpoint("TRUNCATE")  # Flush all WAL data before closing
        if self._reader is not None:
            try:
                self._reader.close()
            except Exception:
                pass
        # Perf slice 2: close every per-thread reader minted by read_conn.
        for _c in getattr(self, "_thread_reader_registry", []) or []:
            try:
                _c.close()
            except Exception:
                pass
        self.conn.close()

    # ── Legacy method aliases (R3 Stage C; see docs/ROSETTA.md) ─────
    # Each alias points to the *same function object* as the canonical
    # method ("upsert_gene is upsert_doc" is True). External callers
    # that still call .upsert_doc() / .query_docs() / .get_doc()
    # keep working unchanged (notably api.py::gene_get and the
    # cross_store_import / sharding paths).
    #
    # SQL column names (gene_id, etc.) are unchanged — only the Python
    # method-name surface moved.
    upsert_gene              = upsert_doc
    query_genes              = query_docs
    get_gene                 = get_doc


# Per-request retrieval profiles: every allowlisted query-time attribute
# (``_fts5_weight``, ``_tantivy_boosts``, ...) reads through the active
# profile, if any, without the store ever being written. See
# retrieval/profiles.py.
install_profiled_knobs(KnowledgeStore)


# R3 legacy alias — pre-R3 callers still import Genome. Identity preserved:
# Genome is KnowledgeStore. SQL table/column names (genes, gene_id, etc) are
# the on-disk contract and remain untouched. See docs/ROSETTA.md.
Genome = KnowledgeStore
