"""Agent-safe context packet builder.

Additive surface for the Cymatix index work: it reuses existing tags
retrieval, then labels results by freshness/authority so callers can
decide whether to trust, reread, or refresh before acting.
"""

from __future__ import annotations

import math
import os
import sqlite3
from pathlib import PurePath
from types import SimpleNamespace
from typing import Optional

from . import clock
from .request_scoped import own_last
from .accel import extract_query_signals
from .exceptions import PromoterMismatch
from .retrieval.stage_dump import current_dump
from .genome import file_tokens, path_tokens
from .schemas import (
    ContextItem,
    ContextPacket,
    DeliveryBlock,
    Gene,
    RefreshTarget,
)

_HALF_LIFE_SECONDS = {
    "stable": 7 * 24 * 60 * 60,
    "medium": 12 * 60 * 60,
    "hot": 15 * 60,
}

_AUTHORITY_WEIGHTS = {
    "primary": 1.0,
    "derived": 0.75,
    "inferred": 0.45,
}

_TASK_RISK = {
    "plan": 0.30,
    "explain": 0.45,
    "review": 0.60,
    "edit": 0.85,
    "debug": 0.90,
    "ops": 1.00,
    "quote": 0.95,
}

_HIGH_RISK_TASKS = {"edit", "debug", "ops", "quote"}
_LITERAL_SOURCE_KINDS = {"code", "config", "db", "benchmark", "tool_output"}
_DOC_LIKE_SOURCE_KINDS = {
    "doc", "log", "session_note", "html", "pdf",
    "office", "spreadsheet", "transcript",
}
_MEDIA_SOURCE_KINDS = {"image", "audio", "video"}


def _row_value(row: sqlite3.Row | None, key: str):
    if row is None:
        return None
    try:
        return row[key]
    except (IndexError, KeyError):
        return None


def _lookup_source_row(
    main_conn: sqlite3.Connection | None,
    gene_id: str,
) -> sqlite3.Row | None:
    """Fetch the most-recently-verified source_index row for this gene_id.

    source_index PK is composite (gene_id, shard_name) — the same
    content-addressed gene_id can live in multiple shards (identical
    content under different source roots). For packet-builder purposes
    we want the freshest provenance copy, so we order by
    ``last_verified_at`` (then ``updated_at`` as tiebreaker) descending
    and take the first row. Falls back to ``updated_at`` when the row
    has never been verified. Returns None if the table is unavailable
    or no row matches.
    """
    if main_conn is None:
        return None
    try:
        return main_conn.execute(
            "SELECT * FROM source_index WHERE gene_id = ? "
            "ORDER BY COALESCE(last_verified_at, 0) DESC, updated_at DESC "
            "LIMIT 1",
            (gene_id,),
        ).fetchone()
    except sqlite3.OperationalError:
        return None


def _effective_meta(gene: Gene, source_row: sqlite3.Row | None) -> dict:
    observed_at = _row_value(source_row, "observed_at")
    if observed_at is None:
        observed_at = gene.observed_at
    if observed_at is None and gene.epigenetics is not None:
        observed_at = gene.epigenetics.created_at

    last_verified_at = _row_value(source_row, "last_verified_at")
    if last_verified_at is None:
        last_verified_at = gene.last_verified_at
    if last_verified_at is None:
        last_verified_at = observed_at

    return {
        "source_id": _row_value(source_row, "source_id") or gene.source_id,
        "repo_root": _row_value(source_row, "repo_root") or gene.repo_root,
        "source_kind": _row_value(source_row, "source_kind") or gene.source_kind,
        "observed_at": observed_at,
        "mtime": _row_value(source_row, "mtime") or gene.mtime,
        "content_hash": _row_value(source_row, "content_hash") or gene.content_hash,
        "volatility_class": (
            _row_value(source_row, "volatility_class")
            or gene.volatility_class
            or "medium"
        ),
        "authority_class": (
            _row_value(source_row, "authority_class")
            or gene.authority_class
            or "primary"
        ),
        "support_span": _row_value(source_row, "support_span") or gene.support_span,
        "last_verified_at": last_verified_at,
        "invalidated_at": _row_value(source_row, "invalidated_at"),
    }


def _freshness_score(last_verified_at: float | None, volatility_class: str, now_ts: float) -> float:
    if last_verified_at is None:
        return 0.0
    half_life = _HALF_LIFE_SECONDS.get(volatility_class or "medium", _HALF_LIFE_SECONDS["medium"])
    age_seconds = max(0.0, now_ts - float(last_verified_at))
    return math.exp(-age_seconds / max(half_life, 1.0))


# [context] freshness_basis="source": per-process mtime cache for
# revalidate_source (in-memory, not a store write; same TTL as /context).
_SOURCE_MTIME_CACHE: dict[str, tuple[float, float]] = {}


def _source_freshness(meta: dict, now_ts: float) -> tuple[bool, float]:
    """(freshness_known, freshness_score) from the source itself (#482).

    Unchanged on disk since verification -> (True, 1.0); changed after it ->
    (True, 0.0), i.e. needs_refresh; not on this disk, no path, a URL, or never
    verified -> (False, 0.0): unknown, which _status_for treats as stale_risk
    for ordinary tasks and needs_refresh for high-risk ones.
    """
    from .retrieval.freshness import revalidate_source

    source = meta.get("source_id")
    root = meta.get("repo_root")
    if source and root and not os.path.isabs(source) and "://" not in source[:32]:
        source = os.path.join(root, source)
    verdict = revalidate_source(
        SimpleNamespace(source_id=source, last_verified_at=meta.get("last_verified_at")),
        mtime_cache=_SOURCE_MTIME_CACHE,
        now_ts=now_ts,
    )
    if verdict == "fresh":
        return True, 1.0
    if verdict == "stale":
        return True, 0.0
    return False, 0.0


def _authority_score(authority_class: str | None) -> float:
    return _AUTHORITY_WEIGHTS.get(authority_class or "primary", 0.75)


def _specificity_score(meta: dict) -> float:
    source_kind = meta.get("source_kind")
    source_id = meta.get("source_id")
    support_span = meta.get("support_span")

    if source_kind in _LITERAL_SOURCE_KINDS and source_id:
        return 1.0
    if support_span and source_id:
        return 0.9
    if source_kind in _DOC_LIKE_SOURCE_KINDS and source_id:
        return 0.75
    if source_kind in _MEDIA_SOURCE_KINDS and source_id:
        return 0.50
    if source_kind == "user_assertion":
        return 0.45
    return 0.60


def _status_for(
    *,
    task_type: str,
    freshness_score: float,
    authority_score: float,
    invalidated_at: float | None,
    freshness_known: bool,
) -> str:
    if invalidated_at is not None:
        return "needs_refresh"

    if not freshness_known:
        return "needs_refresh" if task_type in _HIGH_RISK_TASKS else "stale_risk"

    if authority_score < 0.55:
        return "needs_refresh" if task_type in _HIGH_RISK_TASKS else "stale_risk"

    if task_type in _HIGH_RISK_TASKS:
        if freshness_score >= 0.70:
            return "verified"
        if freshness_score >= 0.35:
            return "stale_risk"
        return "needs_refresh"

    if task_type == "review":
        if freshness_score >= 0.55:
            return "verified"
        if freshness_score >= 0.20:
            return "stale_risk"
        return "needs_refresh"

    if freshness_score >= 0.35:
        return "verified"
    if freshness_score >= 0.12:
        return "stale_risk"
    return "needs_refresh"


def _action_risk_score(task_type: str, freshness_score: float, source_kind: str | None) -> float:
    base = _TASK_RISK.get(task_type, 0.50)
    exactness_penalty = 0.0
    if task_type in _HIGH_RISK_TASKS and source_kind not in _LITERAL_SOURCE_KINDS:
        exactness_penalty = 0.15
    return min(1.0, base * (1.0 - freshness_score) + exactness_penalty)


def _item_title(gene: Gene, meta: dict) -> str:
    source_id = meta.get("source_id")
    if source_id:
        name = PurePath(source_id).name
        if name:
            return name
        return source_id
    if gene.promoter.summary:
        return gene.promoter.summary[:80]
    return gene.gene_id


_DEFAULT_MAX_ITEM_CHARS = 280
# Opt-in raw cap: when callers pass include_raw=True they're signalling
# they want the full gene.content (not the compressor-compressed summary)
# for direct consumption as LLM context. 48k chars ~ 12k tokens per item
# — a single item can't exceed a typical context window by itself, but a
# packet of 8 max_genes × 48k would be 384k chars. Callers that need a
# smaller per-item cap override via `max_item_chars`.
_RAW_MAX_ITEM_CHARS = 48000


def _item_content(
    gene: Gene,
    *,
    max_chars: int = _DEFAULT_MAX_ITEM_CHARS,
    prefer_raw: bool = False,
) -> str:
    """Per-item content string for the packet.

    The default 280-char cap uses ``gene.complement`` (the compressor
    compressed summary) and truncates aggressively — appropriate when the
    packet is itself routing metadata and the LLM will re-fetch on demand.

    When ``prefer_raw=True`` the full ``gene.content`` is returned instead,
    bounded by ``max_chars``. This is the "cymatix_only gives me the real
    content, not a thumbnail" path — opt-in via the ``include_raw`` flag
    on ``/context/packet`` (research-review Proposal 3, 2026-04-22).
    """
    if prefer_raw:
        text = (gene.content or gene.complement or "").strip()
    else:
        text = (gene.complement or gene.content or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 3)] + "..."


def _item_citations(gene: Gene, meta: dict) -> list[str]:
    citations = [f"gene:{gene.gene_id}"]
    if meta.get("source_id"):
        citations.insert(0, str(meta["source_id"]))
    return citations


def document_identity(gene, meta=None):
    """Stable per-gene document identity. Route-invariant: reads gene.source_id
    (set identically by knowledge_store._row_to_gene on both blob and sharded
    routes), NOT meta/source_row (which diverges between routes at L101).
    Corpus-agnostic: returns the raw source_id; does not know about ERB/dsid."""
    sid = getattr(gene, "source_id", None)
    return sid if sid else None


def _coordinate_signals(query: str, genes: list[Gene]) -> tuple[float, float]:
    """Folder-grain + file-grain path overlap between query and delivered documents.

    Returns ``(folder_coverage, file_coverage)`` — both in [0, 1]. Each is
    the fraction of delivered documents whose path/file tokens intersect the
    query's significant tokens.

    - **folder_coverage** uses ``path_tokens()`` (folder + file tokens mixed).
      Coarse signal. Introduced as Step 1b-iter2 (2026-04-18).
    - **file_coverage** uses ``file_tokens()`` (basename only). Narrower
      signal; designed to catch the "same-folder-wrong-file" failure mode
      where the delivered set is all in the right project directory but
      none of the files actually contain the queried concept.
    """
    if not genes:
        return (0.0, 0.0)
    domains, entities = extract_query_signals(query)
    q_set = {t.lower() for t in (domains + entities) if t}
    if not q_set:
        return (0.0, 0.0)
    folder_hits = 0
    file_hits = 0
    for g in genes:
        sid = getattr(g, "source_id", None)
        if not sid:
            continue
        if path_tokens(sid) & q_set:
            folder_hits += 1
        if file_tokens(sid) & q_set:
            file_hits += 1
    n = len(genes)
    return (folder_hits / n, file_hits / n)


def _coordinate_confidence(query: str, genes: list[Gene]) -> float:
    """Composite folder + file grain confidence in [0, 1].

    Blends ``_coordinate_signals`` into a single number suitable for
    threshold-based downgrades. File-grain is weighted higher because
    same-folder-wrong-file is the dominant silent-miss mode (see
    2026-04-18 session-close handoff). A document whose filename tokens
    match the query is much more likely to be the right coordinate
    than one that just happens to share a project folder.
    """
    folder_cov, file_cov = _coordinate_signals(query, genes)
    return 0.4 * folder_cov + 0.6 * file_cov


_COORDINATE_CONFIDENCE_FLOOR = 0.30
_FILE_GRAIN_FLOOR = 0.15


def _apply_coordinate_confidence(
    status: str,
    task_type: str,
    coordinate_confidence: float,
    file_coverage: float = 1.0,
) -> str:
    """Downgrade status when coordinate confidence is below the floor.

    Freshness answers "is what we resolved to trustworthy?" — but if the
    resolution itself landed in the wrong region, freshness is a category
    error. Low coordinate confidence forces a refresh cue regardless of
    how fresh the delivered content is.

    File-grain acts as an independent downgrade trigger: if the delivered
    set passed folder-grain (composite ≥ floor) but no delivered file
    names mention the queried concept, we're in "same folder, wrong file"
    territory and still shouldn't trust the packet for high-risk tasks.
    """
    composite_ok = coordinate_confidence >= _COORDINATE_CONFIDENCE_FLOOR
    file_ok = file_coverage >= _FILE_GRAIN_FLOOR
    if composite_ok and file_ok:
        return status
    if task_type in _HIGH_RISK_TASKS:
        return "needs_refresh"
    if status == "verified":
        return "stale_risk"
    return status


def _build_item(
    gene: Gene,
    *,
    relevance_score: float,
    meta: dict,
    task_type: str,
    now_ts: float,
    coordinate_confidence: float = 1.0,
    file_coverage: float = 1.0,
    max_item_chars: int = _DEFAULT_MAX_ITEM_CHARS,
    prefer_raw: bool = False,
    freshness_basis: str = "clock",
) -> tuple[ContextItem, str]:
    if freshness_basis == "source":
        freshness_known, freshness_score = _source_freshness(meta, now_ts)
    else:
        freshness_known = meta.get("last_verified_at") is not None
        freshness_score = _freshness_score(
            meta.get("last_verified_at"),
            meta.get("volatility_class") or "medium",
            now_ts,
        )
    authority_score = _authority_score(meta.get("authority_class"))
    specificity_score = _specificity_score(meta)
    live_truth_score = freshness_score * authority_score * specificity_score

    if meta.get("invalidated_at") is not None:
        live_truth_score *= 0.25

    status = _status_for(
        task_type=task_type,
        freshness_score=freshness_score,
        authority_score=authority_score,
        invalidated_at=meta.get("invalidated_at"),
        freshness_known=freshness_known,
    )
    status = _apply_coordinate_confidence(
        status, task_type, coordinate_confidence, file_coverage,
    )

    item = ContextItem(
        kind="gene",
        gene_id=gene.gene_id,
        title=_item_title(gene, meta),
        content=_item_content(
            gene, max_chars=max_item_chars, prefer_raw=prefer_raw,
        ),
        relevance_score=float(relevance_score),
        live_truth_score=float(live_truth_score),
        source_id=meta.get("source_id"),
        source_kind=meta.get("source_kind"),
        volatility_class=meta.get("volatility_class"),
        authority_class=meta.get("authority_class"),
        last_verified_at=meta.get("last_verified_at"),
        status=status,
        citations=_item_citations(gene, meta),
        document_id=document_identity(gene, meta),
    )
    return item, status


def _refresh_target(item: ContextItem, task_type: str) -> RefreshTarget | None:
    if not item.source_id:
        return None
    if item.status == "verified":
        return None
    priority = _action_risk_score(task_type, item.live_truth_score, item.source_kind)
    reason = "stale_risk"
    if item.status == "needs_refresh":
        reason = "fresh verification required before action"
    elif item.status == "stale_risk":
        reason = "relevant evidence is aging or weakly grounded"
    return RefreshTarget(
        target_kind=item.source_kind or "source",
        source_id=item.source_id,
        reason=reason,
        priority=priority,
    )


def _snapshot_retrieval_state(handle) -> tuple[dict, dict]:
    """Atomic request-scoped snapshot of the handle's last-query maps.

    Issue #350 (W1.6b): ``last_query_scores`` / ``last_tier_contributions``
    are handle-global and republished by EVERY retrieval, so they must be
    captured under ``_last_query_scores_lock`` immediately after THIS
    request's ``query_docs()`` — a concurrent request publishing between
    retrieval and the read would otherwise hand the packet another
    request's numbers. Copies, taken in ONE lock hold, so the
    (scores, tier_contributions) pair comes from the same query. The
    ``getattr`` defaults keep this graceful for handles without the lock
    or the attributes (fakes/older stores) — same shape as the /context
    route reader at server/routes_context.py.
    """
    lock = getattr(handle, "_last_query_scores_lock", None)
    if lock is not None:
        with lock:
            return (
                dict(own_last(handle, "last_query_scores") or {}),
                dict(own_last(handle, "last_tier_contributions") or {}),
            )
    return (
        dict(own_last(handle, "last_query_scores") or {}),
        dict(own_last(handle, "last_tier_contributions") or {}),
    )


def _query_genes(
    query: str,
    *,
    genome=None,
    router=None,
    max_genes: int = 8,
    read_only: bool = False,
    query_scope=None,
    party_id: str | None = None,
) -> tuple[list[Gene], dict, dict]:
    domains, entities = extract_query_signals(query)
    if not domains and not entities and query.strip():
        fallback = query.strip().lower()
        if len(fallback) > 2:
            domains = [fallback]
    dump = current_dump()
    if dump is not None:
        dump.put("signals", {"domains": list(domains), "entities": list(entities)})

    handle = router if router is not None else genome
    if handle is None:
        raise ValueError("build_context_packet requires a genome or router")

    # Kept in the fallback below: a store that cannot filter by party must
    # fail rather than answer with every party's documents.
    party_kw = {} if party_id is None else {"party_id": party_id}
    try:
        try:
            genes = handle.query_docs(
                domains=domains,
                entities=entities,
                max_genes=max_genes,
                read_only=read_only,
                query_scope=query_scope,
                **party_kw,
            )
        except TypeError:
            if query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                raise
            genes = handle.query_docs(
                domains=domains,
                entities=entities,
                max_genes=max_genes,
                read_only=read_only,
                **party_kw,
            )
    except PromoterMismatch:
        # Issue #462: zero genes matched across all tiers. /context swallows
        # this (context_manager); the packet must too, so the n_genes == 0
        # branch emits MissBlock(reason="no_promoter_match") instead of a
        # 500. Empty maps, not a snapshot: the handle's last-query maps
        # still hold the PREVIOUS query's scores.
        return [], {}, {}
    score_map, tier_contributions = _snapshot_retrieval_state(handle)
    return genes, score_map, tier_contributions


def build_context_packet(
    query: str,
    *,
    task_type: str = "explain",
    genome=None,
    router=None,
    main_conn: sqlite3.Connection | None = None,
    max_genes: int = 8,
    now_ts: float | None = None,
    read_only: bool = False,
    include_raw: bool = False,
    max_item_chars: int | None = None,
    budget_config=None,
    freshness_basis: str = "clock",
    query_scope=None,
    party_id: str | None = None,
) -> ContextPacket:
    """Return a freshness-labeled packet for the given query.

    A supplied budget_config enables the configured full-text/companion policy.
    Companion items remain separate from the primary freshness groups and carry
    their own freshness labels; they do not acquire primary retrieval scores.
    Without a budget_config this low-level helper retains legacy item rendering.

    ``include_raw=True`` switches each item's content from the compressor-
    compressed summary to the full ``gene.content``, and bumps the per-item
    cap to ``_RAW_MAX_ITEM_CHARS`` (48k) unless ``max_item_chars`` overrides.
    This is the "cymatix_only ships the real content" path from the
    2026-04-22 research review (Proposal 3) — use when the packet is the
    only context source and the downstream LLM needs real bytes, not
    thumbnails.

    ``party_id`` limits items, companions and refresh targets to documents
    that belong to that party or to nobody. ``None`` applies no party filter.
    """
    policy_enabled = budget_config is not None and budget_config.full_text_delivery
    full_text = policy_enabled and max_item_chars is None
    if full_text:
        include_raw = True
    effective_max_chars = (
        max_item_chars
        if max_item_chars is not None
        else (_RAW_MAX_ITEM_CHARS if include_raw else _DEFAULT_MAX_ITEM_CHARS)
    )
    if not query or not query.strip():
        raise ValueError("query must be non-empty")

    effective_main_conn = main_conn
    if effective_main_conn is None and router is not None:
        effective_main_conn = getattr(router, "main_conn", None)

    now_ts = float(now_ts) if now_ts is not None else 0.0
    if now_ts <= 0.0:
        now_ts = clock.now()

    # Issue #350 (W1.6b): _query_genes captures (score_map,
    # tier_contributions) atomically under _last_query_scores_lock right
    # after query_docs() — the packet's top_score / score_gap / agreement
    # signals and the delivery block below all read THIS request's maps,
    # not whatever a concurrent request last published to the
    # genome/router-global attributes.
    genes, score_map, tier_contributions = _query_genes(
        query,
        genome=genome,
        router=router,
        max_genes=max_genes,
        read_only=read_only,
        query_scope=query_scope,
        party_id=party_id,
    )
    packet = ContextPacket(task_type=task_type, query=query)
    # #350: attach the request-scoped snapshot for the server-layer
    # readers (the /context/packet route's PLR query-confidence head).
    # exclude=True fields — never serialized into responses.
    packet.retrieval_scores = score_map
    packet.tier_contributions = tier_contributions

    if effective_main_conn is None:
        packet.notes.append("source_index unavailable; using gene-local metadata only")

    # Step 1b-iter2 + file-grain: coordinate_confidence downgrades status
    # when retrieval lands outside the coordinate region the query names.
    # folder_cov is coarse (project/module level); file_cov is narrow
    # (basename level). The composite is a weighted blend; file_cov is
    # surfaced separately so "same folder, wrong file" still triggers
    # a downgrade even when the composite passes.
    folder_cov, file_cov = _coordinate_signals(query, genes)
    coordinate_confidence = 0.4 * folder_cov + 0.6 * file_cov

    # Stage 6 (§9): promote coordinate_confidence + file_coverage
    # from prose-in-notes to first-class packet fields. The notes
    # entries below remain (humans read them; the threshold-trigger
    # form is more readable than the raw numbers).
    packet.coordinate_confidence = float(coordinate_confidence)
    packet.file_coverage = float(file_cov)

    if coordinate_confidence < _COORDINATE_CONFIDENCE_FLOOR:
        packet.notes.append(
            f"coordinate_confidence={coordinate_confidence:.2f} below "
            f"{_COORDINATE_CONFIDENCE_FLOOR:.2f} floor "
            f"(folder={folder_cov:.2f}, file={file_cov:.2f}) — retrieval "
            "may not have located the right coordinate region"
        )
    elif file_cov < _FILE_GRAIN_FLOOR:
        packet.notes.append(
            f"file_coverage={file_cov:.2f} below {_FILE_GRAIN_FLOOR:.2f} "
            f"floor (folder={folder_cov:.2f}) — delivered set is in the "
            "right folder but no filenames match the queried concept"
        )

    for doc in genes:
        source_row = _lookup_source_row(effective_main_conn, doc.gene_id)
        meta = _effective_meta(doc, source_row)
        item, status = _build_item(
            doc,
            relevance_score=score_map.get(doc.gene_id, 0.0),
            meta=meta,
            task_type=task_type,
            now_ts=now_ts,
            coordinate_confidence=coordinate_confidence,
            file_coverage=file_cov,
            max_item_chars=max(1, len(doc.content)) if full_text else effective_max_chars,
            prefer_raw=include_raw,
            freshness_basis=freshness_basis,
        )
        if full_text:
            item.content = doc.content
        if status == "verified":
            packet.verified.append(item)
        elif status == "stale_risk":
            packet.stale_risk.append(item)
        else:
            packet.stale_risk.append(item)

        target = _refresh_target(item, task_type)
        if target is not None:
            packet.refresh_targets.append(target)

    packet.verified.sort(
        key=lambda item: (item.live_truth_score, item.relevance_score),
        reverse=True,
    )
    packet.stale_risk.sort(
        key=lambda item: (item.status == "needs_refresh", item.live_truth_score, item.relevance_score),
        reverse=True,
    )
    packet.refresh_targets.sort(key=lambda target: target.priority, reverse=True)

    if full_text and budget_config.companion_chunks:
        from .companions import rank_companions
        lookup = getattr(genome if genome is not None else router, "get_source_documents", None)
        if callable(lookup):
            def accept_companion(doc):
                item, _ = _build_item(doc, relevance_score=0.0,
                    meta=_effective_meta(doc, _lookup_source_row(effective_main_conn, doc.gene_id)),
                    task_type=task_type, now_ts=now_ts,
                    coordinate_confidence=coordinate_confidence, file_coverage=file_cov,
                    max_item_chars=max(1, len(doc.content)), prefer_raw=True,
                    freshness_basis=freshness_basis)
                item.content = doc.content
                packet.companions.append(item)
                target = _refresh_target(item, task_type)
                if target is not None:
                    packet.refresh_targets.append(target)
                from .accel import estimate_tokens
                if (len(packet.model_dump_json()) > budget_config.context_max_chars
                    or estimate_tokens(packet.model_dump_json()) > budget_config.ribosome_tokens + budget_config.expression_tokens):
                    packet.companions.pop()
                    if target is not None:
                        packet.refresh_targets.pop()
                    return False
                return True

            _src_ids = [d.source_id for d in genes if d.source_id]
            _party_kw = {} if party_id is None else {"party_id": party_id}
            try:
                _companion_docs = lookup(_src_ids, query_scope=query_scope, **_party_kw)
            except TypeError:
                if query_scope is not None and not getattr(query_scope, "is_unrestricted", True):
                    raise
                _companion_docs = lookup(_src_ids, **_party_kw)
            rank_companions(query, genes, _companion_docs,
                accept=accept_companion, max_added=budget_config.companion_chunks)
            packet.refresh_targets.sort(key=lambda target: target.priority, reverse=True)

    # ── Stage 6: machine-tagged know/miss block on the packet ─────
    # The /context/packet route lifts this to the top of the response.
    # Soft-fail: any exception leaves know/miss as None and the
    # contract degrades cleanly (consumers that don't know about
    # Stage 6 see no change).
    try:
        _attach_know_or_miss(
            packet,
            query=query,
            genes=genes,
            score_map=score_map,
            coordinate_confidence=coordinate_confidence,
            tier_contributions=tier_contributions,
        )
    except Exception:
        import logging
        logging.getLogger("cymatix.context_packet").warning(
            "Stage-6 know/miss attach failed", exc_info=True
        )

    # ── Phase 0.1 serve-side (2026-08-12 refinement campaign): delivery-
    # visibility block. ``delivered_gene_ids`` is the packet's FINAL item
    # order (verified then stale_risk, post-sort) so a harness can compute
    # delivered-gold / pool_delivery_gap by joining with its gold set.
    # ``pool_size`` is the scored candidate pool (``last_query_scores``
    # covers every scored candidate, not just the returned top-k).
    #
    # cap_binding on this path: the packet's assembly cap is the
    # ``max_genes`` parameter — build_context_packet applies no classifier
    # cap and no token budget (see benchmarks/cb_dpacket_clamp_rescore.py),
    # so "token_budget" is never emitted here; it is reserved for the
    # pipeline surface (window.metadata["delivery"] / the /context route),
    # where [budget] expression_tokens actually binds. Soft-fail: any
    # exception leaves ``delivery`` as None and old consumers see no change.
    try:
        delivered_ids = [
            item.gene_id
            for item in (*packet.verified, *packet.stale_risk, *packet.companions)
            if item.gene_id
        ]
        pool_size = max(len(score_map), len(genes))
        if len(genes) >= max(1, int(max_genes)) and pool_size > len(genes):
            cap_binding = "assembly_cap"
        else:
            cap_binding = "none"
        packet.delivery = DeliveryBlock(
            pool_size=pool_size,
            delivered_count=len(delivered_ids),
            delivered_gene_ids=delivered_ids,
            cap_binding=cap_binding,
        )
    except Exception:
        import logging
        logging.getLogger("cymatix.context_packet").warning(
            "delivery block attach failed", exc_info=True
        )

    if policy_enabled:
        from .accel import estimate_tokens
        # Include all serialized metadata in the hard packet cap. Remove whole
        # supplements first, then trailing primary items; never clip a body.
        token_cap = budget_config.ribosome_tokens + budget_config.expression_tokens
        trimmed_ids: set[str] = set()
        while (len(packet.model_dump_json()) > budget_config.context_max_chars
               or estimate_tokens(packet.model_dump_json()) > token_cap):
            items = packet.companions or packet.stale_risk or packet.verified
            if not items:
                raise ValueError("context_max_chars is too small for packet metadata")
            removed = items.pop()
            if items is not packet.companions:
                # A trimmed primary item may be the one know points at, so
                # re-decide on the survivors: the packet keeps exactly one of
                # know/miss, and the loop re-measures it in the cap.
                trimmed_ids.add(removed.gene_id)
                try:
                    _attach_know_or_miss(
                        packet,
                        query=query,
                        genes=[g for g in genes if g.gene_id not in trimmed_ids],
                        score_map={k: v for k, v in score_map.items() if k not in trimmed_ids},
                        coordinate_confidence=coordinate_confidence,
                        tier_contributions={k: v for k, v in tier_contributions.items() if k not in trimmed_ids},
                    )
                except Exception:
                    import logging
                    logging.getLogger("cymatix.context_packet").warning(
                        "Stage-6 know/miss re-attach after budget trim failed", exc_info=True
                    )
                    packet.know = None
                    packet.miss = None
            surviving_sources = {i.source_id for i in (*packet.verified, *packet.stale_risk, *packet.companions)}
            packet.refresh_targets = [t for t in packet.refresh_targets if t.source_id in surviving_sources]
            if packet.delivery is not None:
                packet.delivery.delivered_gene_ids = [i.gene_id for i in (*packet.verified, *packet.stale_risk, *packet.companions)]
                packet.delivery.delivered_count = len(packet.delivery.delivered_gene_ids)
                packet.delivery.cap_binding = "token_budget"
    dump = current_dump()
    if dump is not None:
        dump.put("items", [
            [i.gene_id, i.status, i.relevance_score, i.live_truth_score]
            for i in (*packet.verified, *packet.stale_risk, *packet.companions)])
        block = packet.know or packet.miss
        dump.put("know", None if block is None else block.model_dump())
    return packet


# ─────────────────────────────────────────────────────────────────────
# Stage 6 know/miss helper (kept here so the knowledge store read for
# tier_contributions stays close to the score_map fetch above).
# ─────────────────────────────────────────────────────────────────────

def _attach_know_or_miss(
    packet: "ContextPacket",
    *,
    query: str,
    genes: list,
    score_map: dict,
    coordinate_confidence: float,
    tier_contributions: dict | None = None,
) -> None:
    """Compute decide_know_or_miss and stash on packet.know / packet.miss.

    Mirror of the /context route logic in server._compute_know_or_miss_block
    but works directly with the locals already accumulated in
    ``build_context_packet`` instead of re-fetching from the knowledge store.

    ``tier_contributions`` is the ``{gene_id: {tier_name: score}}`` map
    ``build_context_packet`` lifts off the genome/router after the query
    (``genome.last_tier_contributions``). It drives the
    ``lexical_dense_agree`` discriminator signal. Defaults to ``None``
    (treated as empty) so direct callers / older tests keep working —
    they just get the no-agreement-signal direction, which is safe.
    """
    from .scoring.know_calibration import load_calibration_and_inputs
    from .scoring.know_decision import (
        _agree_or_unknown,
        decide_know_or_miss,
    )
    from .schemas import ContextHealth, ContextWindow, KnowBlock, MissBlock

    # Compute discriminator inputs from the post-fusion score map.
    if score_map:
        sorted_scores = sorted(score_map.values(), reverse=True)
        top_score = float(sorted_scores[0])
        score_gap = (
            float(sorted_scores[0] - sorted_scores[1])
            if len(sorted_scores) > 1
            else float(sorted_scores[0])
        )
        if len(sorted_scores) > 1 and sorted_scores[1] > 0:
            ratio = float(sorted_scores[0] / sorted_scores[1])
        else:
            ratio = float(sorted_scores[0])
    else:
        top_score = 0.0
        score_gap = 0.0
        ratio = 0.0

    # Build a shim ContextWindow so decide_know_or_miss can reuse the
    # same input shape as the /context route. Fields beyond
    # context_health.status / genes_expressed are not read by the
    # discriminator (verified by inspection of know_decision.py).
    n_genes = len(genes)
    if n_genes == 0:
        # No candidates returned: route to the no_promoter_match branch
        # of the discriminator. We use status="sparse" + genes_expressed=0
        # because (1) "denatured" is reserved for "knowledge store shape is bad"
        # which we cannot detect from the packet builder, and (2) the
        # discriminator ordering (§5) checks genes_expressed==0 ahead
        # of any sparse-confidence floor, so this routes to
        # MissBlock(reason="no_promoter_match"). The packet builder
        # does not emit ABSTAIN; that's the /context endpoint's
        # responsibility.
        status = "sparse"
    else:
        status = "aligned"
    health = ContextHealth(
        ellipticity=0.0,
        coverage=0.0,
        density=0.0,
        freshness=0.0,
        genes_available=0,
        genes_expressed=n_genes,
        status=status,
    )
    shim_window = ContextWindow(
        ribosome_prompt="",
        expressed_context="",
        context_health=health,
        metadata={"query": query, "ratio": ratio},
    )

    # Freshness verdict → trust decision (2026-07-18 bugbash). The packet
    # already labeled every item verified / stale_risk / needs_refresh
    # above, but the know gate never saw that verdict — a packet whose
    # ONLY evidence was needs_refresh still shipped know=true at high
    # confidence. Surgical (issue #287 HOLD — no gate redesign, no beta
    # refit): an all-needs_refresh packet threads the existing Stage-7
    # ``freshness_status="stale"`` branch (demotes to
    # MissBlock(reason="stale") with the top source as refresh target);
    # a no-verified packet that still yields a KnowBlock is flagged
    # soft_stale and confidence-capped at emit_floor below.
    _items = list(packet.verified) + list(packet.stale_risk)
    _has_verified = bool(packet.verified)
    _all_needs_refresh = bool(_items) and all(
        item.status == "needs_refresh" for item in _items
    )

    # Tier contributions for lex/dense agreement. ``build_context_packet``
    # surfaces the genome/router's ``last_tier_contributions`` (the
    # {gene_id: {tier_name: score}} map set by knowledge_store.py /
    # shard_router.py after the query) and plumbs it through here. This
    # mirrors the /context route at server/helpers.py:265. When the
    # caller passes nothing (older direct callers / tests), we fall back
    # to an empty dict — the safe no-agreement-signal direction.
    tier_contrib = tier_contributions or {}
    # #482: None (unknown) when no dense lane ran, not False.
    lex_dense_agree = _agree_or_unknown(tier_contrib, k=3)

    # #482: one config read gives the calibration and the inputs the enabled
    # lanes can produce, so a lane toggle needs no calibration edit.
    cal, live_inputs = load_calibration_and_inputs()
    top_gene = genes[0] if genes else None
    # #482: [know] model = "lanes" -- same dense-free confidence as /context.
    from .scoring import know_lanes as _kl

    confidence_override = None
    lanes_model = _kl.load_lanes_model()
    if score_map:
        if lanes_model is not None:
            try:
                order = _kl.fused_order(score_map)
                by_id = {g.gene_id: g for g in genes}
                top1 = by_id.get(order[0]) if order else None
                confidence_override = _kl.served_lanes_confidence(
                    lanes_model, scores=score_map, tier_contributions=tier_contrib, query=query,
                    top1_text=getattr(top1, "content", None), coordinate_confidence=coordinate_confidence,
                    text_of=lambda gid: getattr(by_id.get(gid), "content", None),
                )
            except Exception:  # noqa: BLE001 -- intentional recovery boundary
                import logging
                logging.getLogger("cymatix.context_packet").warning(
                    "know lanes model failed; using the legacy logistic", exc_info=True)
                confidence_override = None
    block = decide_know_or_miss(
        window=shim_window,
        query=query,
        top_score=top_score,
        score_gap=score_gap,
        lexical_dense_agree=lex_dense_agree,
        coordinate_confidence=coordinate_confidence,
        top_gene=top_gene,
        ratio=ratio,
        calibration=cal,
        freshness_status="stale" if _all_needs_refresh else None,
        live_inputs=live_inputs,
        confidence_override=confidence_override,
        store_calibrated=True if lanes_model is not None else None,
    )
    if isinstance(block, KnowBlock) and _items and not _has_verified:
        # Unverified-fresh evidence only (stale_risk / needs_refresh with
        # no source_id to demote on): keep the pointer but flag it and
        # cap confidence at the emission floor so it cannot read as a
        # high-confidence know=true.
        block = block.model_copy(
            update={
                "soft_stale": True,
                "confidence": min(float(block.confidence), float(cal.emit_floor)),
            }
        )
    if isinstance(block, KnowBlock):
        packet.know = block
        packet.miss = None
    elif isinstance(block, MissBlock):
        packet.miss = block
        packet.know = None


def get_refresh_targets(
    query: str,
    *,
    task_type: str = "edit",
    genome=None,
    router=None,
    main_conn: sqlite3.Connection | None = None,
    max_genes: int = 8,
    now_ts: float | None = None,
    read_only: bool = False,
    query_scope=None,
    party_id: str | None = None,
) -> list[RefreshTarget]:
    """Convenience helper for just the reread plan."""
    packet = build_context_packet(
        query,
        task_type=task_type,
        genome=genome,
        router=router,
        main_conn=main_conn,
        max_genes=max_genes,
        now_ts=now_ts,
        read_only=read_only,
        query_scope=query_scope,
        party_id=party_id,
    )
    return packet.refresh_targets
