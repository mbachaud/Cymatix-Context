"""Path layout, routing helpers, and KnowledgeStore-shape adapter for the
filesystem-mirroring shard scheme.

The sharded knowledge store layout mirrors the source filesystem so that (a) a shard
filename is self-identifying in backups and (b) a fresh clone can map a
file path back to its owning shard without consulting ``main.genome.db``:

    genomes/
      main.genome.db                          # routing + source_index + registry
      agent/
        laude.genome.db                       # per-handle agent shard
        raude.genome.db
        ...
      <drive>/<mirrored source path>/<label>.genome.db

Categories used in this layout:
  - ``corpus`` — one shard per ingest source root (F:/Projects, F:/Factorio, ...)
  - ``agent``  — one shard per session handle (laude/raude/taude/gemini)

The spec's participant/reference/org categories (see
``docs/specs/2026-04-17-genome-sharding-plan.md``) are orthogonal to this
axis and can be layered in later without moving files.
"""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path, PurePath
from typing import Optional

# Filename characters that Windows + most Unix tools handle cleanly when
# preserved verbatim. Drive letter colons and backslashes are the only
# things that need remapping.
_WIN_DRIVE_RE = re.compile(r"^([A-Za-z]):[\\/]?")


def drive_prefix(path: str) -> Optional[str]:
    """Extract the drive letter prefix from a Windows path.

    Returns ``"C"``, ``"F"``, etc. for ``"C:/..."`` / ``"F:\\..."`` paths,
    or ``None`` for drive-less / POSIX paths.
    """
    m = _WIN_DRIVE_RE.match(path)
    return m.group(1).upper() if m else None


def strip_drive(path: str) -> str:
    """Return the path with any drive letter prefix removed, using ``/`` separators."""
    no_drive = _WIN_DRIVE_RE.sub("", path)
    return no_drive.replace("\\", "/").lstrip("/")


def corpus_shard_dir(
    source_root: str,
    genomes_root: os.PathLike[str] | str,
) -> Path:
    """Compute the shard directory that mirrors ``source_root`` under ``genomes_root``.

    ``F:/Projects``            -> ``genomes/F/Projects/``
    ``C:/Program Files (x86)/Steam/steamapps/common/Stationeers``
        -> ``genomes/C/Program Files (x86)/Steam/steamapps/common/Stationeers/``
    ``D:/SteamLibrary/steamapps/common/Turing Complete``
        -> ``genomes/D/SteamLibrary/steamapps/common/Turing Complete/``
    ``/home/alice/projects`` (POSIX) -> ``genomes/home/alice/projects/``
    """
    root = Path(genomes_root)
    drive = drive_prefix(source_root)
    rel = strip_drive(source_root)
    if drive is not None:
        return root / drive / rel
    # POSIX or drive-less input: just mirror path segments under genomes_root.
    return root / rel


# Windows' classic MAX_PATH is 260; the mirrored layout can exceed it when a
# deep source root (e.g. a pytest tmp dir under
# ``C:/Users/<u>/AppData/Local/Temp/pytest-of-<u>/pytest-NNNN/...``) is
# mirrored under an already-deep ``genomes_root``. sqlite3's C layer does not
# reliably honour long-path opt-in, so we cap conservatively and fall back to
# a compact deterministic location. Overridable for tests / long-path-enabled
# hosts via ``CYMATIX_SHARD_PATH_MAX``.
_SHARD_PATH_MAX_DEFAULT = 240


def _shard_path_max() -> int:
    raw = os.environ.get("CYMATIX_SHARD_PATH_MAX", "").strip()
    try:
        return int(raw) if raw else _SHARD_PATH_MAX_DEFAULT
    except ValueError:
        return _SHARD_PATH_MAX_DEFAULT


def corpus_shard_db(
    source_root: str,
    label: str,
    genomes_root: os.PathLike[str] | str,
) -> Path:
    """Return ``<corpus_shard_dir>/<label>.genome.db``.

    MAX_PATH guard: when the mirrored path would exceed
    ``CYMATIX_SHARD_PATH_MAX`` (default 240) characters, return
    ``<genomes_root>/_overflow/<label>-<digest10>.genome.db`` instead, where
    ``digest10`` is a stable sha1 of the mirrored relative path. The
    function stays deterministic in ``(source_root, label, genomes_root)``,
    so resume/salvage paths recompute identically; the full source root is
    still recoverable from the ``main.genome.db`` registration, which is
    the routing source of truth (``IngestTargetRouter`` takes explicit
    pairs and is unaffected). Only the overflow case trades away the
    self-identifying filename.
    """
    mirrored = corpus_shard_dir(source_root, genomes_root) / f"{label}.genome.db"
    if len(str(mirrored)) <= _shard_path_max():
        return mirrored
    drive = drive_prefix(source_root)
    rel = strip_drive(source_root)
    digest = hashlib.sha1(
        f"{drive or ''}/{rel}".encode("utf-8")
    ).hexdigest()[:10]
    return Path(genomes_root) / "_overflow" / f"{label}-{digest}.genome.db"


def agent_shard_db(
    handle: str,
    genomes_root: os.PathLike[str] | str,
) -> Path:
    """Return ``<genomes_root>/agent/<handle>.genome.db``."""
    return Path(genomes_root) / "agent" / f"{handle}.genome.db"


def main_db_path(genomes_root: os.PathLike[str] | str) -> Path:
    """Return ``<genomes_root>/main.genome.db`` — the routing + registry DB."""
    return Path(genomes_root) / "main.genome.db"


class IngestTargetRouter:
    """Maps an individual ingested file to its target shard DB.

    Given a set of registered ``(source_root, shard_db_path)`` pairs, the
    router returns the longest-prefix-matching shard DB for any file path.
    Used by ``scripts/ingest_all.py`` to decide where each document is written.
    """

    def __init__(self) -> None:
        # List of (normalized_root, shard_db_path) — sorted longest first
        # so that nested sources (e.g., F:/Projects/cymatix-context inside
        # F:/Projects) would route to the more specific shard.
        self._registered: list[tuple[str, Path]] = []

    @staticmethod
    def _normalize(path: str) -> str:
        return os.path.normpath(path).replace("\\", "/").rstrip("/").lower()

    def register(self, source_root: str, shard_db: Path) -> None:
        norm = self._normalize(source_root)
        # Replace if already present; otherwise insert sorted.
        self._registered = [
            (r, p) for (r, p) in self._registered if r != norm
        ]
        self._registered.append((norm, shard_db))
        self._registered.sort(key=lambda rp: len(rp[0]), reverse=True)

    def resolve(self, file_path: str) -> Optional[Path]:
        """Return the shard DB path that owns ``file_path``, or ``None``.

        Longest matching registered root wins. File path need not exist.
        """
        norm = self._normalize(file_path)
        for root, shard_db in self._registered:
            if norm == root or norm.startswith(root + "/"):
                return shard_db
        return None

    def __len__(self) -> int:
        return len(self._registered)

    def __iter__(self):
        return iter(self._registered)


# ── Read-only KnowledgeStore-shape adapter ────────────────────────────────────


import logging
import threading
from typing import Any, List

from .request_scoped import LastQueryValue, own_last

log = logging.getLogger(__name__)


class ShardedGenomeAdapter:
    """Present a ``ShardRouter`` with the subset of the ``Genome`` API that
    ``CymatixContextManager`` uses on the read path.

    Writes are logged no-ops: the adapter is intended for read-heavy serving
    (benchmarks, agent retrieval) until ingest-time sharding (spec Task 6)
    lands. Enable via the ``CYMATIX_USE_SHARDS=1`` env flag — the factory
    ``open_read_source`` below wires this in for callers.

    Limitations (V1):
      - ``upsert_gene`` / ``store_*`` / ``touch_*`` etc. are silent no-ops;
        anything that needs to write hot state (persistence, session delivery)
        will not persist.
      - ``query_cold_tier`` returns empty; cold-tier fan-out across shards
        is deferred.
      - ``conn`` returns the main-routing connection. Callers that expect a
        full knowledge store schema (session_delivery tables, documents table) will see
        SQLite ``no such table`` errors; guard those paths with
        ``hasattr(genome, '_sharded_adapter')``.
    """

    # Score-scale label consumed by the downstream gates via
    # ``getattr(self.genome, "_fusion_mode", "additive")`` —
    # ``pipeline/tier_logic.py`` (abstain / TIGHT / FOCUSED floors) and,
    # transitively, ``scoring/know_calibration.py``.
    #
    # Tier-0 PR-3 (2026-05-16) — Decision 2 Option (b): this is now
    # ``"additive"``, and that is the *honest* label. The ShardRouter
    # builds an RRF ``Fuser`` (shard_router.py), but it uses the RRF
    # ``all_scores()`` map *only* as a secondary sort tiebreaker — the
    # primary sort key and the published ``last_query_scores`` map are the
    # IDF-corrected *additive*-scale ``corrected`` scores (BM25-ish:
    # ``additive × IDF[0.5,3.0] × doc-boost[1.0,1.15]``). The router never
    # publishes RRF-scale numbers.
    #
    # The previous ``"rrf"`` label (issue #115) was a misdiagnosis: it made
    # ``tier_logic`` skip its absolute floors on every sharded query
    # because RRF-scale scores would have tripped the BM25-calibrated 2.5
    # floor. But the scores were never RRF-scale — so skipping the floors
    # treated a symptom. With the correct ``"additive"`` label the gates
    # interpret the BM25-ish scores on the scale they were calibrated for:
    # ``skip_absolute_floors`` is False and the absolute floors run, and
    # ``compute_confidence``'s BM25 betas (``s_ref = 1.0``) match the
    # input. Fully reversible — one string.
    _fusion_mode: str = "additive"

    last_query_scores = LastQueryValue()
    last_tier_contributions = LastQueryValue()

    def __init__(self, main_path: str, **genome_kwargs: Any) -> None:
        from .shard_router import ShardRouter

        self._router = ShardRouter(main_path=main_path, **genome_kwargs)
        self.last_query_scores: dict = {}
        self.last_tier_contributions: dict = {}
        self._sharded_adapter = True  # sentinel for callers to detect

        # Mirror the KnowledgeStore attributes that context_manager._retrieve
        # and routes_admin read directly off self.genome. The adapter itself
        # doesn't run dense or entity-graph retrieval — each per-shard
        # Genome handles those internally during fan-out — so the
        # adapter-level flags default to False.
        self._dense_embedding_enabled: bool = False
        self._entity_graph_retrieval_enabled: bool = False
        # context_manager._build_signals uses this lock when fanning sub-queries
        # across threads to read last_query_scores atomically.
        self._last_query_scores_lock = threading.Lock()

    @property
    def path(self) -> str:
        """Routing-DB path. Mirrors ``KnowledgeStore.path`` so
        ``/admin/swap-db`` and other callers reading ``genome.path`` work
        on a sharded knowledge store."""
        return self._router.main_path

    # ── Reads ─────────────────────────────────────────────────────────

    def query_docs(self, *args: Any, **kwargs: Any) -> List:
        """Federated read across shards. R3 canonical name.

        The router still exposes its read API under the legacy
        ``query_genes`` name; bridge to it here so renaming the router
        and renaming the adapter can ship independently.
        """
        # A per-request retrieval_profile is activated here for the whole
        # fan-out (every per-shard store reads it), not forwarded.
        from .retrieval.profiles import use_retrieval_profile

        with use_retrieval_profile(kwargs.pop("retrieval_profile", None)):
            genes = self._router.query_genes(*args, **kwargs)
        # Snapshot router state under both locks (router's writes are
        # held inside ShardRouter.query_genes; ours guards readers on
        # the adapter itself). Without this, concurrent /context calls
        # can clobber each other's last_query_scores between the
        # router-finishes-write and adapter-finishes-copy gap.
        with self._last_query_scores_lock:
            self.last_query_scores = dict(own_last(self._router, "last_query_scores") or {})
            self.last_tier_contributions = dict(
                own_last(self._router, "last_tier_contributions") or {})
        return genes

    # Back-compat alias so older callers (and the existing shard-router
    # tests) keep working after the canonical rename.
    query_genes = query_docs

    def query_cold_tier(self, *args: Any, **kwargs: Any) -> list:
        """Cold-tier queries aren't fanned out in V1; return empty."""
        return []

    # ── BM25 IDF aggregation (issue #118) ─────────────────────────────
    # These methods aggregate per-shard BM25 vocabulary statistics so a
    # caller that holds a `ShardedGenomeAdapter` (rather than the bare
    # `ShardRouter`) can answer "what's the global doc count?" /
    # "what's the per-term DF across all shards?" without reaching
    # through to `_router._shards` manually. The router itself uses the
    # per-shard methods directly during `query_genes`; these wrappers
    # exist for surface-parity with `KnowledgeStore.fts_doc_count` /
    # `term_doc_frequencies`.

    def fts_doc_count(self) -> int:
        """Sum of FTS doc counts across all routed shards.

        Lazy-opens shards via the router; safe to call repeatedly.
        Soft-fails to 0 on per-shard errors so a single broken shard
        doesn't tank the aggregate.
        """
        total = 0
        for shard_name in self._router.known_shards():
            try:
                shard = self._router._open_shard(shard_name)
                total += int(shard.fts_doc_count())
            except Exception:
                continue
        return total

    def term_doc_frequencies(self, terms: list[str]) -> dict:
        """Sum of per-term DFs across all routed shards.

        Returns a ``{term: df_global}`` dict. Per-shard probe failures
        contribute 0 for that shard (soft-fail) so a single broken
        shard doesn't poison the aggregate.
        """
        result: dict = {t: 0 for t in (terms or [])}
        if not terms:
            return result
        for shard_name in self._router.known_shards():
            try:
                shard = self._router._open_shard(shard_name)
                per = shard.term_doc_frequencies(terms)
                for t, df in per.items():
                    if t in result:
                        result[t] += int(df)
            except Exception:
                continue
        return result

    def resolve_symbol(self, symbol: str) -> list:
        """gene_ids of chunks defining ``symbol``, across all routed shards.

        Mirrors ``KnowledgeStore.resolve_symbol`` (symbol-aware expansion,
        WS2). Same soft-fail contract as ``term_doc_frequencies``: a broken
        shard contributes nothing rather than poisoning the aggregate.
        Dedups while preserving shard iteration order.
        """
        seen: dict = {}
        for shard_name in self._router.known_shards():
            try:
                shard = self._router._open_shard(shard_name)
                for gid in shard.resolve_symbol(symbol):
                    seen.setdefault(gid, None)
            except Exception:
                continue
        return list(seen)

    def total_genes(self, exact: bool = False) -> int:
        """Bare gene count (2026-08-03 hot-path accessor, blob parity).

        Sharded stats() is already registry-sums — cheap — so this simply
        narrows it; the method exists so every hot-path consumer works
        against either backend. ``exact`` is accepted for signature parity
        with KnowledgeStore; the registry sum is always current.
        """
        return int(self.stats().get("total_genes", 0))

    def stats(self) -> dict:
        rows = self._router.main_conn.execute(
            "SELECT category, shard_name, gene_count, byte_size "
            "FROM shards WHERE health='ok'"
        ).fetchall()
        total = sum((r["gene_count"] or 0) for r in rows)
        by_cat: dict = {}
        for r in rows:
            by_cat.setdefault(r["category"], 0)
            by_cat[r["category"]] += r["gene_count"] or 0
        return {
            "total_genes": total,
            "by_category": by_cat,
            "shards": [
                {"name": r["shard_name"], "category": r["category"],
                 "genes": r["gene_count"], "bytes": r["byte_size"]}
                for r in rows
            ],
            # Per-shard compression ratios aren't persisted to main.db in V1;
            # return 0.0 as a sentinel so numeric consumers don't crash.
            "compression_ratio": 0.0,
        }

    def health_summary(self) -> dict:
        rows = self._router.main_conn.execute(
            "SELECT shard_name, category, gene_count, health FROM shards"
        ).fetchall()
        return {"status": "ok", "shards": [dict(r) for r in rows]}

    @property
    def conn(self):
        """Direct SQL callers see the main routing DB.

        Queries against per-shard tables (``genes``, session-delivery) will
        raise ``sqlite3.OperationalError: no such table``; callers in
        sharded mode should guard or feature-flag those paths.
        """
        return self._router.main_conn

    @property
    def read_conn(self):
        """Read-only SQL callers share the main routing DB connection.

        Same caveat as ``conn``: per-shard tables aren't reachable.
        """
        return self._router.main_conn

    def get_doc(self, gene_id: str, *, query_scope: Any = None):
        """Fetch a document by id across shards (R3 canonical name).

        Uses ``fingerprint_index`` to locate the owning shard, then opens
        that shard and delegates. Returns ``None`` if the gene_id is not
        in any registered shard.
        """
        if query_scope is not None and getattr(query_scope, "deny_all", False):
            return None
        row = self._router.main_conn.execute(
            "SELECT shard_name FROM fingerprint_index WHERE gene_id = ? ORDER BY shard_name ASC LIMIT 1",
            (gene_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            shard = self._router._open_shard(row["shard_name"])
        except Exception:
            log.warning("get_doc: shard %s unavailable", row["shard_name"], exc_info=True)
            return None
        if query_scope is None:
            return shard.get_doc(gene_id)
        return shard.get_doc(gene_id, query_scope=query_scope)

    # Back-compat alias for callers still using the pre-R3 name.
    get_gene = get_doc

    def get_source_documents(
        self,
        source_ids: List[str],
        *,
        party_id: Optional[str] = None,
        query_scope: Any = None,
    ) -> list:
        """Resolve selected sources through the fingerprint index, then read owners."""
        if query_scope is not None and getattr(query_scope, "deny_all", False):
            return []
        sources = sorted({source for source in source_ids if source})
        owners = {}
        for start in range(0, len(sources), 400):
            batch = sources[start:start + 400]
            rows = self._router.main_conn.execute(
                "SELECT DISTINCT shard_name, source_id FROM fingerprint_index WHERE source_id IN ("
                + ",".join("?" for _ in batch) + ")", batch,
            ).fetchall()
            for row in rows:
                owners.setdefault(row["shard_name"], set()).add(row["source_id"])
        documents = {}
        for name, scoped in sorted(owners.items()):
            shard = self._router._open_shard(name)
            # Forward the scope only when set: unscoped calls keep the
            # pre-scope shard signature.
            scope_kw = {} if query_scope is None else {"query_scope": query_scope}
            for doc in shard.get_source_documents(
                sorted(scoped), party_id=party_id, **scope_kw,
            ):
                if doc.source_id in scoped:
                    documents.setdefault(doc.gene_id, doc)
        return sorted(documents.values(), key=lambda d: (d.source_id, d.promoter.sequence_index or 0, d.gene_id))

    def get_citation_rows(self, gene_ids: List[str], *, query_scope: Any = None) -> dict:
        """Resolve source_id + promoter tags for a batch of gene_ids.

        Polymorphic with ``Genome.get_citation_rows``. Reads from
        ``fingerprint_index`` only — never opens a shard, so this stays
        on the main routing connection's read path. Missing ids are
        absent from the returned map.

        Determinism contract (PR #103 + #106 follow-up):
            ``fingerprint_index`` PK is composite ``(gene_id, shard_name)``,
            so the same content-addressed gene_id may appear in multiple
            shards. We ``ORDER BY shard_name ASC`` and use ``setdefault``
            in the dict-build loop, so the lexicographically minimum
            ``shard_name`` always wins. Content is byte-identical across
            shards (gene_id is sha256 of content), so the picked
            ``source_id`` is a valid citation regardless — but the choice
            is now stable across re-runs against the same fixture, which
            matters for bench reproducibility.

        Return shape (per gene_id):
            ``{"source_id": str, "domains": list[str], "entities": list[str]}``
        """
        if not gene_ids:
            return {}
        if query_scope is not None and not query_scope.is_unrestricted:
            if getattr(query_scope, "deny_all", False):
                return {}
            ph = ",".join("?" * len(gene_ids))
            fp_rows = self._router.main_conn.execute(
                f"SELECT gene_id, shard_name FROM fingerprint_index WHERE gene_id IN ({ph}) "
                f"ORDER BY shard_name ASC",
                gene_ids,
            ).fetchall()
            by_shard: dict = {}
            chosen: dict = {}
            for r in fp_rows:
                gid = r["gene_id"]
                if gid not in chosen:
                    chosen[gid] = r["shard_name"]
                    by_shard.setdefault(r["shard_name"], []).append(gid)
            scoped_out: dict = {}
            for sn, gids in by_shard.items():
                try:
                    shard = self._router._open_shard(sn)
                    scoped_out.update(shard.get_citation_rows(gids, query_scope=query_scope))
                except Exception:
                    continue
            return scoped_out
        import json as _json
        ph = ",".join("?" * len(gene_ids))
        rows = self._router.main_conn.execute(
            f"SELECT gene_id, source_id, domains, entities "
            f"FROM fingerprint_index WHERE gene_id IN ({ph}) "
            f"ORDER BY shard_name ASC",
            gene_ids,
        ).fetchall()
        out: dict = {}
        for r in rows:
            # First-seen wins: rows are sorted by shard_name ASC above,
            # so setdefault keeps the lexicographically minimum shard.
            if r["gene_id"] in out:
                continue
            domains: List = []
            entities: List = []
            if r["domains"]:
                try:
                    domains = list(_json.loads(r["domains"]) or [])
                except Exception:
                    pass
            if r["entities"]:
                try:
                    entities = list(_json.loads(r["entities"]) or [])
                except Exception:
                    pass
            out[r["gene_id"]] = {
                "source_id": r["source_id"] or "",
                "domains": domains,
                "entities": entities,
            }
        return out

    def query_docs_ann(self, *args: Any, **kwargs: Any) -> List:
        """ANN-dense retrieval is per-shard, not adapter-level.

        ``context_manager._retrieve`` only calls this when
        ``self.genome._dense_embedding_enabled`` is true; that flag is
        False on the adapter, so the path is unreachable in V1. Provide
        an empty list anyway so future callers don't ``AttributeError``.
        """
        return []

    # Back-compat alias for callers still using the pre-R3 name.
    query_genes_ann = query_docs_ann

    def get_calibration_provenance(self):
        """No cross-shard calibration record in V1 — return None.

        Mirrors ``KnowledgeStore.get_calibration_provenance`` which can
        also return None when no calibration has been recorded.
        """
        return None

    def health_history(self, limit: int = 10) -> list:
        """No cross-shard health log in V1 — return empty."""
        return []

    # ── Write surface (no-ops in V1) ──────────────────────────────────

    def upsert_doc(self, gene, **_kw) -> str:
        log.debug("sharded-adapter: upsert_doc no-op for %s", getattr(gene, "gene_id", "?"))
        return getattr(gene, "gene_id", "")

    # Back-compat alias for callers still using the pre-R3 name.
    upsert_gene = upsert_doc

    def delete_gene(self, gene_id: str, **_kw) -> bool:
        """V1 no-op — per-shard hard-delete is ingest-time-sharding work.
        Returns False (KnowledgeStore's 'nothing deleted' value) so admin
        callers don't believe a hard-delete happened."""
        log.debug("sharded-adapter: delete_gene no-op for %s", gene_id)
        return False

    def store_symbol_defs(self, *_a, **_kw) -> None: pass
    def _sweep_symbol_orphans(self, *_a, **_kw) -> int: return 0
    def touch_genes(self, *_a, **_kw) -> None: pass
    def link_coactivated(self, *_a, **_kw) -> None: pass
    def store_harmonic_weights(self, *_a, **_kw) -> None: pass
    def store_relations_batch(self, *_a, **_kw) -> None: pass
    def log_health(self, *_a, **_kw) -> None: pass
    def compress_to_heterochromatin(self, *_a, **_kw) -> None: pass
    # Delta-sync / tombstone helpers: tiers are per-shard in V1, so like
    # compress_to_heterochromatin these report nothing live and demote nothing.
    def live_gene_ids_for_source(self, *_a, **_kw) -> list: return []
    def tombstone_genes(self, *_a, **_kw) -> list: return []
    def compress_to_euchromatin(self, *_a, **_kw) -> None: pass
    def compact(self, *_a, **_kw) -> None: pass
    def refresh(self) -> None: pass
    def set_replication_manager(self, *_a, **_kw) -> None: pass
    def checkpoint(self, *_a, **_kw) -> None: pass
    def token_counter_flush(self, *_a, **_kw) -> None: pass
    def vacuum(self, *_a, **_kw) -> dict: return {"vacuumed": 0, "sharded": True}
    def compact_genome(self, *_a, **_kw) -> dict: return {"compacted": 0, "sharded": True}
    def invalidate_sema_cache(self, *_a, **_kw) -> None: pass
    # #339 rider: routes_admin now invalidates the cold-tier cache beside
    # the hot one on /admin/sema/rebuild + /admin/reload; cold-tier state
    # is per-shard in V1, so the adapter mirrors this as a no-op too.
    def invalidate_cold_sema_cache(self, *_a, **_kw) -> None: pass
    def _build_sema_cache(self, *_a, **_kw) -> None: pass
    # Sema is main-only in V1 (see _sema_cache below), so the vectorless
    # auto-gate probe has nothing to scan here — no-op shim for surface parity.
    def _probe_sema_vectorless(self, *_a, **_kw) -> None: pass
    def _invalidate_dense_matrix(self, *_a, **_kw) -> None: pass
    # #372: document-scoped transactions are per-connection; V1 sharding has
    # no cross-shard transaction, so both seams are no-op scopes — each shard
    # store keeps the historical commit-per-call behavior (the same semantics
    # context_manager's nullcontext fallback provided before these existed).
    def deferred_commits(self):
        import contextlib
        return contextlib.nullcontext()
    def _write_unit(self, *_a, **_kw):
        import contextlib
        return contextlib.nullcontext()

    # SEMA cache is main-only (not per-shard in V1); expose an empty one.
    _sema_cache: dict = {}

    # ── Lifecycle ─────────────────────────────────────────────────────

    def close(self) -> None:
        self._router.close()


def build_genome_kwargs(config, sema_codec=None) -> dict:
    """Every config-driven ``KnowledgeStore`` constructor kwarg, in one place.

    Single source of truth for BOTH store-construction paths — boot
    (``ContextManager.__init__``) and hot-swap (``/admin/swap-db``). Before
    this existed each path hand-listed the kwargs and the swap copy kept
    drifting behind boot, silently resetting knobs to their constructor
    defaults after a fixture swap (the 2026-08-09 receipt-invalidation
    class: filename_anchor/bm25; earlier instances: dense/ANN 2026-05-18,
    #214, #222/#223, #260). A knob added here reaches both paths; a knob
    added to ``KnowledgeStore.__init__`` but not here fails
    tests/test_swap_db_knob_sync.py's structural guard.

    Returns everything except ``genome_path`` (caller-specific) and the
    non-config plumbing args (``read_only``, ``main_conn``, ``shard_name``,
    ``mem_plan``, ``rerank_scorer``).
    """
    retrieval = config.retrieval
    ingestion = config.ingestion
    return dict(
        synonym_map=config.synonym_map,
        sema_codec=sema_codec,
        synchronous=config.genome.synchronous,  # #372: writer PRAGMA synchronous
        cover_index_autobuild=config.genome.cover_index_autobuild,
        splade_enabled=ingestion.splade_enabled,
        splade_model=ingestion.splade_model,  # #207 item 1
        splade_content_cap=ingestion.splade_content_cap,  # #207 item 3
        dense_model=retrieval.dense_model,  # #207 dense fast-follow
        dense_passage_char_cap=ingestion.dense_passage_char_cap,  # #207
        deny_list_extra=ingestion.deny_list_extra,  # #207 item 5
        locale_demotion_enabled=ingestion.locale_demotion_enabled,  # #207 item 5
        # Issue #164: size-aware SPLADE auto-toggle thresholds.
        splade_auto_enable_below_genes=ingestion.splade_auto_enable_below_genes,
        splade_auto_disable_above_genes=ingestion.splade_auto_disable_above_genes,
        entity_graph=ingestion.entity_graph,
        entity_autolink_hub_cutoff=ingestion.entity_autolink_hub_cutoff,
        # Tier-0 PR-1 (2026-05-16): inline BGE-M3 dense write at ingest.
        dense_embed_on_ingest=ingestion.dense_embed_on_ingest,
        sr_enabled=retrieval.sr_enabled,
        sr_gamma=retrieval.sr_gamma,
        sr_k_steps=retrieval.sr_k_steps,
        sr_weight=retrieval.sr_weight,
        sr_cap=retrieval.sr_cap,
        seeded_edges_enabled=retrieval.seeded_edges_enabled,
        filename_anchor_enabled=(
            retrieval.filename_anchor_enabled
            or os.environ.get("CYMATIX_FILENAME_ANCHOR_ENABLED", "").lower()
            in {"1", "true", "yes", "on"}
        ),
        filename_anchor_weight=retrieval.filename_anchor_weight,
        bm25_shortlist_enabled=retrieval.bm25_shortlist_enabled,
        bm25_shortlist_size=retrieval.bm25_shortlist_size,
        bm25_prefilter_enabled=retrieval.bm25_prefilter_enabled,
        bm25_prefilter_size=retrieval.bm25_prefilter_size,
        fts5_candidate_depth=retrieval.fts5_candidate_depth,
        entity_graph_retrieval_enabled=retrieval.entity_graph_retrieval_enabled,
        dense_embedding_enabled=retrieval.dense_embedding_enabled,
        dense_embedding_dim=retrieval.dense_embedding_dim,
        ann_similarity_threshold=retrieval.ann_similarity_threshold,
        ann_threshold_min_genes=retrieval.ann_threshold_min_genes,
        ann_threshold_max_genes=retrieval.ann_threshold_max_genes,
        # Stage 4 (2026-05-08): margin-over-random calibration mode.
        ann_threshold_mode=retrieval.ann_threshold_mode,
        ann_threshold_sigma_multiplier=retrieval.ann_threshold_sigma_multiplier,
        # Issue #214: dense pool floor.
        dense_pool_floor_genes=retrieval.dense_pool_floor_genes,
        dense_pool_size=retrieval.dense_pool_size,
        # Stage 3 (2026-05-08): RRF fusion + per-tier weights.
        fusion_mode=retrieval.fusion_mode,
        rrf_k=retrieval.rrf_k,
        # Issue #260: rank/confidence-gated RRF. Default-inert.
        rrf_gate_enabled=retrieval.rrf_gate_enabled,
        rrf_gate_top_m=retrieval.rrf_gate_top_m,
        rrf_gate_min_score=retrieval.rrf_gate_min_score,
        # W2.1: COVER-edge walk. Default-inert.
        cover_walk_enabled=retrieval.cover_walk_enabled,
        cover_walk_seed_m=retrieval.cover_walk_seed_m,
        cover_walk_hops=retrieval.cover_walk_hops,
        cover_walk_gamma=retrieval.cover_walk_gamma,
        cover_walk_degree_cap=retrieval.cover_walk_degree_cap,
        cover_walk_frontier_cap=retrieval.cover_walk_frontier_cap,
        cover_walk_append_slots=retrieval.cover_walk_append_slots,
        cover_walk_append_min_mass=retrieval.cover_walk_append_min_mass,
        cover_walk_band_weight=retrieval.cover_walk_band_weight,
        # Issue #255 (PR-2): post-fusion rerank combinator + knobs.
        rerank_combinator=retrieval.rerank_combinator,
        rerank_band_delta=retrieval.rerank_band_delta,
        rerank_tier_weight=retrieval.rerank_tier_weight,
        # Issue #341 (Task 6): query-time cross-encoder rerank seam.
        # rerank_scorer is deliberately NOT threaded — test-only DI seam.
        rerank_enabled=retrieval.rerank_enabled,
        rerank_depth=retrieval.rerank_depth,
        rerank_model=retrieval.rerank_model,
        rerank_cascade_depths=tuple(int(d) for d in retrieval.rerank_cascade_depths),
        rerank_cascade_tau=retrieval.rerank_cascade_tau,
        rerank_pair_text=retrieval.rerank_pair_text,
        filing_scope_enabled=retrieval.filing_scope_enabled,
        long_query_fts5_min_terms=retrieval.long_query_fts5_min_terms,
        long_query_fts5_fallback=retrieval.long_query_fts5_fallback,
        tantivy_boosts=(
            float(retrieval.tantivy_exact_boost),
            float(retrieval.tantivy_stem_boost),
            float(retrieval.tantivy_meta_boost),
        ),
        fts5_weight=retrieval.fts5_weight,
        splade_weight=retrieval.splade_weight,
        tag_exact_weight=retrieval.tag_exact_weight,
        tag_prefix_weight=retrieval.tag_prefix_weight,
        # Issue #327: tag-tier IDF discipline (flag-gated, default off).
        tag_idf_enabled=retrieval.tag_idf_enabled,
        tag_df_cap=retrieval.tag_df_cap,
        splade_df_cap_fraction=retrieval.splade_df_cap_fraction,
        # Issue #202: ΣĒMA boost knobs (additive-mode Tier 4A).
        sema_boost_weight=retrieval.sema_boost_weight,
        sema_cold_weight=retrieval.sema_cold_weight,
        lex_anchor_weight=retrieval.lex_anchor_weight,
        harmonic_weight=retrieval.harmonic_weight,
        harmonic_batching_enabled=retrieval.harmonic_batching_enabled,
        entity_graph_weight=retrieval.entity_graph_weight,
        dense_weight=retrieval.dense_weight,
        # Tier-0 PR-3 (2026-05-16): additive-mode dense merge weight + floor.
        dense_additive_weight=retrieval.dense_additive_weight,
        dense_additive_min_cosine=retrieval.dense_additive_min_cosine,
        # Semantic-wiring arm (2026-06-02): scoped dense weight + broaden
        # routing for query_type=="semantic" under CYMATIX_SEMANTIC_ARM.
        semantic_dense_additive_weight=retrieval.semantic_dense_additive_weight,
        semantic_broaden_routing=retrieval.semantic_broaden_routing,
        pki_weight=retrieval.pki_weight,
        # Tier-0 PKI read gate (PR #361): threaded here so boot AND
        # /admin/swap-db inherit it via the shared builder.
        pki_enabled=retrieval.pki_enabled,
        # Issues #222/#223: sharded per-shard fetch depth + co-activation
        # reserved budget (router-only; per-shard Genomes ignore them).
        shard_fetch_multiplier=retrieval.shard_fetch_multiplier,
        shard_fetch_scale_with_shards=retrieval.shard_fetch_scale_with_shards,
        coact_reserved_slots=retrieval.coact_reserved_slots,
        coact_link_boost=retrieval.coact_link_boost,
        # #264: doc-type boost mode (router-only; binds on cross-shard merge).
        doc_type_boost_mode=retrieval.doc_type_boost_mode,
        authority_path_selectivity=retrieval.authority_path_selectivity,
    )


def open_read_source(genome_path: str, **genome_kwargs: Any):
    """Factory: return a ``Genome`` or a ``ShardedGenomeAdapter``.

    If ``CYMATIX_USE_SHARDS=1`` and ``genome_path`` ends with
    ``main.genome.db``, open a ``ShardedGenomeAdapter``. Otherwise open
    a regular ``Genome`` at ``genome_path``.
    """
    from .genome import Genome
    from .shard_router import use_shards_enabled

    is_routing_db = os.path.basename(genome_path) == "main.genome.db"
    if use_shards_enabled() and is_routing_db:
        log.info("CYMATIX_USE_SHARDS=1 and path is routing DB — opening ShardedGenomeAdapter")
        return ShardedGenomeAdapter(main_path=genome_path, **genome_kwargs)
    return Genome(path=genome_path, **genome_kwargs)
