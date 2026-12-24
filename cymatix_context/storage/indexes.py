"""Index population helpers used during upsert_doc.

Extracted from knowledge_store.py (approach C: standalone functions).
These run inside the upsert transaction on the write ``conn`` -- they
take a cursor so the caller controls commit boundaries.

Covers:
    - promoter_index rebuild for a single document
    - FTS5 sync for a single document
    - entity_graph index for a single document
    - path_key_index population
    - filename_index population
"""

from __future__ import annotations

import hashlib
import logging
import sqlite3
from typing import Dict, List, Optional

from ..schemas import Gene

log = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# promoter_index
# ---------------------------------------------------------------------------

def rebuild_promoter_index(
    cur: sqlite3.Cursor,
    gene_id: str,
    gene: Gene,
    delete_first: bool = True,
    seen: Optional[set] = None,
) -> None:
    """Delete + re-insert promoter_index rows for *gene_id*.

    ``delete_first=False`` skips the delete for a gene the caller knows is new
    (bulk mode, storage.bulk): it has no rows to remove.
    ``seen`` (file-tag dedup, opt-in): the (kind, tag) pairs already indexed
    for earlier chunks of this gene's source file. Pairs in it are skipped;
    new pairs are added to it. None = legacy (write everything).
    """
    if delete_first:
        cur.execute("DELETE FROM promoter_index WHERE gene_id = ?", (gene_id,))

    for kind, tags in (("domain", gene.promoter.domains),
                       ("entity", gene.promoter.entities)):
        for t in tags:
            v = t.lower()
            if seen is not None:
                if (kind, v) in seen:
                    continue
                seen.add((kind, v))
            cur.execute(
                "INSERT INTO promoter_index VALUES (?, ?, ?)",
                (gene_id, kind, v),
            )


# ---------------------------------------------------------------------------
# FTS5 sync
# ---------------------------------------------------------------------------

def fetch_fts_source_row(
    cur: sqlite3.Cursor, gene_id: str,
) -> Optional[tuple]:
    """Current ``(rowid, gene_id, content, complement)`` for *gene_id* from
    the external-content backing view, or None.

    Issue #338: on an external-content table the FTS index stores no text
    of its own, so a delete must re-supply the EXACT token stream that was
    indexed. For that, use :func:`fetch_indexed_fts_row` BEFORE mutating
    ``genes`` / ``promoter_index`` (both feed the view).
    """
    try:
        row = cur.execute(
            "SELECT rowid, gene_id, content, complement "
            "FROM genes_fts_source WHERE gene_id = ?",
            (gene_id,),
        ).fetchone()
    except Exception:
        log.warning(
            "FTS5 source-view read failed for gene %s", gene_id, exc_info=True,
        )
        return None
    return tuple(row) if row is not None else None


# What ``compress_to_euchromatin`` leaves in ``genes.content``, before the
# source. The index keeps the full text of such a document, so for it the
# view does NOT say what was indexed.
COMPRESSED_PREFIX = "[COMPRESSED:euchromatin] source="


def fetch_indexed_fts_row(
    cur: sqlite3.Cursor, gene_id: str, incoming: Optional[str] = None,
) -> Optional[tuple]:
    """The row to hand to :func:`fts_delete_row`: like
    :func:`fetch_fts_source_row`, but with the text that was really indexed
    when *gene_id* is a compressed document.

    *incoming* is the text about to replace it. If it hashes to the stored
    ``content_hash`` it is the text that was compressed (a file ingested
    again). Otherwise the text is read back from the index, which takes one
    pass over all of it. Errors there propagate: a delete with other text
    damages the index.
    """
    row = fetch_fts_source_row(cur, gene_id)
    if row is None:
        return None
    stored, digest = cur.execute(
        "SELECT content, content_hash FROM genes WHERE gene_id = ?", (gene_id,),
    ).fetchone()
    if not stored.startswith(COMPRESSED_PREFIX) or not fts_index_has_rowid(cur, row[0]):
        return row
    # An imported or rebuilt row can have the pointer line itself indexed, and
    # a text can quote one: only a miss proves that the full text is indexed.
    # A NUL would cut the query short, so it counts as a hit.
    pointer = stored.replace('"', '""')
    maybe_pointer = "\x00" in stored or cur.execute(
        "SELECT 1 FROM genes_fts WHERE genes_fts MATCH ? AND rowid = ?",
        (f'content : "{pointer}"', row[0]),
    ).fetchone() is not None
    if (
        not maybe_pointer and incoming
        and hashlib.sha256(incoming.encode("utf-8")).hexdigest() == digest
    ):
        text = row[2][: -len(stored)] + incoming
    else:
        _ensure_fts_vocab(cur)
        text = " ".join(r[0] for r in cur.execute(
            "SELECT term FROM genes_fts_vocab WHERE doc = ? AND col = 'content' "
            "ORDER BY offset", (row[0],)))
    return (row[0], row[1], text, row[3])


def _ensure_fts_vocab(cur: sqlite3.Cursor) -> None:
    cur.execute(
        "CREATE VIRTUAL TABLE IF NOT EXISTS genes_fts_vocab "
        "USING fts5vocab(genes_fts, instance)"
    )


def rebuild_external_fts(cur: sqlite3.Cursor) -> None:
    """FTS5 'rebuild' that keeps the full text of compressed documents.

    'rebuild' reads the view, which has only their pointer lines. The index
    is the one place that still has their words, so they are read from it
    first and put back after. All or nothing; the caller commits.
    """
    _ensure_fts_vocab(cur)
    cur.execute("SAVEPOINT rebuild_fts")
    try:
        cur.execute(
            "CREATE TEMP TABLE compressed_fts_text AS "
            "SELECT doc, GROUP_CONCAT(term, ' ') AS content FROM ("
            "  SELECT doc, term FROM genes_fts_vocab WHERE col = 'content' AND doc IN ("
            "    SELECT g.rowid FROM genes g JOIN genes_fts_docsize d ON d.id = g.rowid "
            "    WHERE substr(g.content, 1, ?) = ?) "
            "  ORDER BY doc, offset) GROUP BY doc",
            (len(COMPRESSED_PREFIX), COMPRESSED_PREFIX),
        )
        cur.execute("INSERT INTO genes_fts(genes_fts) VALUES ('rebuild')")
        kept = "FROM temp.compressed_fts_text t JOIN genes_fts_source v ON v.rowid = t.doc"
        cur.execute(
            "INSERT INTO genes_fts(genes_fts, rowid, gene_id, content, complement) "
            f"SELECT 'delete', v.rowid, v.gene_id, v.content, v.complement {kept}"
        )
        cur.execute(
            "INSERT INTO genes_fts(rowid, gene_id, content, complement) "
            f"SELECT v.rowid, v.gene_id, t.content, v.complement {kept}"
        )
        cur.execute("DROP TABLE temp.compressed_fts_text")
    except BaseException:
        cur.execute("ROLLBACK TO rebuild_fts")
        cur.execute("RELEASE rebuild_fts")
        raise
    cur.execute("RELEASE rebuild_fts")


def fts_index_has_rowid(cur: sqlite3.Cursor, rowid: int) -> bool:
    """True if the external-content FTS *index* contains *rowid*.

    ``SELECT ... FROM genes_fts WHERE rowid = ?`` resolves through the
    backing view, not the index, so it cannot answer this. The
    ``genes_fts_docsize`` shadow (one row per indexed doc at the default
    columnsize=1) can. Issuing a 'delete' for a rowid the index never
    absorbed corrupts it, so when the shadow is unreadable we err on the
    side of assuming membership (the common case by far).
    """
    try:
        return cur.execute(
            "SELECT 1 FROM genes_fts_docsize WHERE id = ?", (rowid,)
        ).fetchone() is not None
    except Exception:
        log.warning(
            "genes_fts_docsize probe failed — assuming rowid %d is indexed",
            rowid, exc_info=True,
        )
        return True


def fts_delete_row(cur: sqlite3.Cursor, prior_row: tuple) -> None:
    """Remove one row from the external-content FTS index.

    A plain ``DELETE FROM genes_fts`` is NOT legal on an external-content
    table — the index must be handed the prior row's indexed values via
    the special 'delete' insert so it can locate and remove the postings.
    *prior_row* is the ``(rowid, gene_id, content, complement)`` tuple
    captured by :func:`fetch_indexed_fts_row` before the mutation.
    """
    if not fts_index_has_rowid(cur, prior_row[0]):
        # Drift (a soft-failed insert whose gene row committed): nothing
        # to remove, and a bogus 'delete' would corrupt the index.
        return
    cur.execute(
        "INSERT INTO genes_fts(genes_fts, rowid, gene_id, content, complement) "
        "VALUES ('delete', ?, ?, ?, ?)",
        prior_row,
    )


def fts_insert_from_source(cur: sqlite3.Cursor, gene_id: str) -> None:
    """Index *gene_id*'s CURRENT view row into the external-content index.

    Values are read from the backing view (not rebuilt in Python) so the
    indexed token stream is exactly what a later delete-time view read
    will reproduce.
    """
    row = fetch_fts_source_row(cur, gene_id)
    if row is None:
        return
    cur.execute(
        "INSERT INTO genes_fts(rowid, gene_id, content, complement) "
        "VALUES (?, ?, ?, ?)",
        row,
    )


def _legacy_fts_rowids(cur: sqlite3.Cursor, gene_id: str) -> List[int]:
    """Rowids of *gene_id*'s rows in a legacy contentful ``genes_fts``.

    ``WHERE gene_id = ?`` scans the whole table, but ``gene_id`` is itself an
    indexed FTS column, so a phrase match on it finds the rows through the
    index. The phrase also matches longer ids and other letter case, hence the
    exact comparison. Returns [] when the index cannot answer: an id with no
    token in it ("---"), a ``gene_id UNINDEXED`` table, or a missing row.
    """
    if "\x00" in gene_id:  # would cut the query string short
        return []
    phrase = gene_id.replace('"', '""')
    try:
        rows = cur.execute(
            "SELECT rowid, gene_id FROM genes_fts WHERE genes_fts MATCH ?",
            (f'gene_id : "{phrase}"',),
        ).fetchall()
    except sqlite3.Error:
        log.debug("FTS5 gene_id lookup failed for %s", gene_id, exc_info=True)
        return []
    return [r[0] for r in rows if r[1] == gene_id]


def fts_delete_gene_legacy(cur: sqlite3.Cursor, gene_id: str) -> None:
    """Delete every row of *gene_id* from a legacy contentful ``genes_fts``.

    By rowid when the index finds the rows; otherwise the full scan this
    replaces (0.3 s per gene on a 54k-chunk store, under the write lock).
    """
    rowids = _legacy_fts_rowids(cur, gene_id)
    if rowids:
        cur.executemany(
            "DELETE FROM genes_fts WHERE rowid = ?", [(r,) for r in rowids],
        )
    else:
        cur.execute("DELETE FROM genes_fts WHERE gene_id = ?", (gene_id,))


def sync_fts5(
    cur: sqlite3.Cursor,
    gene_id: str,
    gene: Gene,
    fts_available: bool,
    delete_first: bool = True,
    fts_external: bool = False,
    prior_fts_row: Optional[tuple] = None,
) -> None:
    """Sync one document into the FTS5 index.  No-op if FTS5 is unavailable.

    Legacy contentful form: ``genes_fts`` is a plain FTS5 virtual table —
    FTS5 has no UNIQUE constraints, so ``INSERT OR REPLACE`` silently
    *appends* a second row on re-upsert: stale terms stay searchable and
    BM25 doc counts inflate (bug bash 2026-07-18). Delete any prior row(s)
    for this gene_id first; both statements run inside the caller's upsert
    transaction so the swap stays atomic. ``delete_first=False`` lets the
    caller skip the delete when it knows the gene is new — the bulk-ingest
    fast path.

    External-content form (issue #338, ``fts_external=True``): the index
    stores no text, so the delete must re-supply the PRIOR row's indexed
    values — the caller captures ``prior_fts_row`` via
    :func:`fetch_indexed_fts_row` BEFORE writing ``genes`` /
    ``promoter_index`` (an INSERT OR REPLACE changes the genes rowid and
    the new tag/content text, so a post-write view read cannot reproduce
    what was indexed). The new row is then read back from the view so the
    indexed stream matches future delete-time reads. ``delete_first``
    keeps the same fast-path meaning: False skips the delete for known-new
    genes.
    """
    if not fts_available:
        return
    try:
        if fts_external:
            if delete_first and prior_fts_row is not None:
                fts_delete_row(cur, prior_fts_row)
            fts_insert_from_source(cur, gene_id)
            return
        tag_text = " ".join(
            [d.lower() for d in gene.promoter.domains]
            + [e.lower() for e in gene.promoter.entities]
        )
        fts_content = f"{gene.source_id or ''} {tag_text} {gene.content}"
        if delete_first:
            fts_delete_gene_legacy(cur, gene_id)
        cur.execute(
            "INSERT INTO genes_fts(gene_id, content, complement) "
            "VALUES (?, ?, ?)",
            (gene_id, fts_content, gene.complement or ""),
        )
    except Exception:
        log.warning(
            "FTS5 sync failed for gene %s", gene_id, exc_info=True,
        )


# ---------------------------------------------------------------------------
# Entity graph index
# ---------------------------------------------------------------------------

def sync_entity_graph(
    cur: sqlite3.Cursor,
    gene_id: str,
    gene: Gene,
    entity_graph_enabled: bool,
    autolink_enabled: bool = True,
    hub_cutoff: int = 0,
    bulk: bool = False,
    bulk_prior_entities: Optional[List[str]] = None,
) -> None:
    """Index entities and auto-link by shared entities.

    ``bulk=True`` (storage.bulk: ``idx_entity_graph_gene`` is dropped) replaces
    the ``WHERE gene_id = ?`` delete, which would scan the table, with
    primary-key deletes over ``bulk_prior_entities`` (the prior row's entity
    tags, a superset of its entity_graph rows); ``None`` means a new gene with
    nothing to delete.

    ``autolink_enabled=False`` (2026-08-30 ingest-decay receipt) writes the
    entity rows but skips COVER-edge formation — the per-insert
    ``auto_link_by_entity`` GROUP BY sweeps every posting row of the gene's
    entities, O(hub size) per insert, and hub postings grow with the corpus.

    ``hub_cutoff`` — posting-count bound for the auto-link probe set
    ([ingestion] entity_autolink_hub_cutoff); 0 = legacy behavior. See
    :func:`co_activation.auto_link_by_entity`. Counts are taken after
    this gene's own rows land, so they include the self-posting.

    Composition (off > cutoff > legacy): ``autolink_enabled=False`` skips
    linking entirely; otherwise ``hub_cutoff`` bounds the probe set.
    """
    if not entity_graph_enabled or not gene.promoter.entities:
        return

    from .co_activation import auto_link_by_entity

    if not bulk:
        cur.execute("DELETE FROM entity_graph WHERE gene_id = ?", (gene_id,))
    elif bulk_prior_entities:
        cur.executemany(
            "DELETE FROM entity_graph WHERE entity = ? AND gene_id = ?",
            [(e, gene_id) for e in bulk_prior_entities],
        )
    for ent in gene.promoter.entities[:15]:
        cur.execute(
            "INSERT OR IGNORE INTO entity_graph (entity, gene_id) VALUES (?, ?)",
            (ent.lower(), gene_id),
        )
    if autolink_enabled:
        auto_link_by_entity(gene_id, gene.promoter.entities, cur, hub_cutoff=hub_cutoff)


# ---------------------------------------------------------------------------
# path_key_index
# ---------------------------------------------------------------------------

# The Tier-0 path_key_index (PKI) read tier and its ingest-time writes
# were removed in #593 PR E (last tree with them: tag
# tombstone/encoders-v0.13.1). Old stores keep the table; nothing reads
# or writes it. compact_path_key_index below is the reclaim path for
# those historical rows.
#
# The noise cutoff the removed scorer used (pairs shared by more than
# this many documents scored nothing). Kept as the prune threshold and
# as the precedent value other hub cutoffs cite.
PKI_NOISE_CUTOFF = 200


def compact_path_key_index(
    conn: sqlite3.Connection,
    noise_cutoff: int = PKI_NOISE_CUTOFF,
    dry_run: bool = False,
    drop: bool = False,
) -> Dict:
    """Issue #165 Option-B compaction for ``path_key_index``.

    Three probe-backed, score-invariant moves (see
    ``165_path_key_index_consensus.md`` / issue #165 audit):

    1. **Drop ``idx_pki_lookup``** — EXPLAIN QUERY PLAN shows the live
       Tier-0 lookup runs as a COVERING scan of the (path_token, kv_key,
       gene_id) primary key; the (path_token, kv_key) index is a strict
       prefix of it and is never chosen (~7% of corpus dead weight on the
       v2 Onyx audit).
    2. **Prune dead pairs** — rows whose (path_token, kv_key) pair has
       cardinality > ``noise_cutoff`` are hard-skipped by the scorer
       (``PKI_NOISE_CUTOFF``), so they can never contribute score
       (38% of rows on the v2 Onyx audit). 40/40-query ablation showed
       byte-identical Tier-0 bonuses after pruning.
    3. **Rebuild WITHOUT ROWID** — the legacy rowid table + 3-column PK
       autoindex store every row twice; a WITHOUT ROWID table stores it
       once, in PK order (same covering-lookup plan).

    The rebuild runs in a single transaction (CREATE new / anti-join copy
    / DROP old / RENAME), so a crash rolls back to the untouched legacy
    table. Freed pages go to the SQLite freelist — run ``VACUUM``
    (``/admin/vacuum``) afterwards to shrink the file.

    Pruned rows regrow for newly-upserted genes (cardinality is only
    knowable globally), but stay inert at query time thanks to the same
    cutoff — re-run compaction periodically on bulk-ingest corpora.

    **Drop mode (issue #370).** With ``drop=True`` the table (and its
    indexes) is dropped entirely instead of compacted. Since #593 PR E
    nothing reads or writes the table, so this is the full reclaim for a
    pre-removal store (8.56 GB / 18.5% of the 829k blob bed).

    Caveats:

    - The drop only moves pages to the SQLite freelist; run ``VACUUM``
      (``/admin/vacuum``) afterwards or no bytes are reclaimed on disk.
    - The DDL bootstrap (``storage.ddl._create_path_key_index``) still
      creates an EMPTY table on the next store open, so the schema stays
      the one older builds expect. It stays empty.

    Returns a report dict; with ``dry_run=True`` nothing is modified.
    """
    cur = conn.cursor()

    def _exists(kind: str, name: str) -> bool:
        return cur.execute(
            "SELECT 1 FROM sqlite_master WHERE type=? AND name=?",
            (kind, name),
        ).fetchone() is not None

    if drop:
        report = {"dry_run": dry_run, "drop": True}
        if not _exists("table", "path_key_index"):
            report["skipped"] = "no path_key_index table"
            return report
        rows_before = cur.execute(
            "SELECT COUNT(*) FROM path_key_index").fetchone()[0]
        report["rows_before"] = rows_before
        if dry_run:
            report["would_drop"] = True
            return report
        try:
            cur.execute("BEGIN IMMEDIATE")
            # DROP TABLE takes idx_pki_gene / idx_pki_lookup /
            # the PK autoindex down with it.
            cur.execute("DROP TABLE path_key_index")
            conn.commit()
        except sqlite3.Error:
            conn.rollback()
            raise
        report["dropped"] = True
        report["hint"] = (
            "pages moved to the SQLite freelist — run VACUUM "
            "(/admin/vacuum) to reclaim them on disk"
        )
        log.info(
            "path_key_index dropped (#370 reclaim): "
            "%d rows released to the freelist — VACUUM to shrink the file",
            rows_before,
        )
        return report

    report: Dict = {
        "dry_run": dry_run,
        "noise_cutoff": noise_cutoff,
        "had_lookup_index": _exists("index", "idx_pki_lookup"),
        # A legacy rowid table materializes its 3-col PK as a
        # sqlite_autoindex; the WITHOUT ROWID rebuild has none.
        "was_rowid_table": _exists(
            "index", "sqlite_autoindex_path_key_index_1"
        ),
    }
    if not _exists("table", "path_key_index"):
        report["skipped"] = "no path_key_index table"
        return report

    rows_before = cur.execute(
        "SELECT COUNT(*) FROM path_key_index").fetchone()[0]
    dead = cur.execute(
        "SELECT COALESCE(SUM(c), 0), COUNT(*) FROM ("
        "  SELECT COUNT(*) c FROM path_key_index"
        "  GROUP BY path_token, kv_key HAVING COUNT(*) > ?)",
        (noise_cutoff,),
    ).fetchone()
    report["rows_before"] = rows_before
    report["dead_rows"] = dead[0]
    report["dead_pairs"] = dead[1]

    needs_rebuild = (
        report["was_rowid_table"] or report["dead_rows"] > 0
    )
    report["needs_rebuild"] = needs_rebuild
    if dry_run:
        return report

    try:
        cur.execute("BEGIN IMMEDIATE")
        if report["had_lookup_index"]:
            cur.execute("DROP INDEX idx_pki_lookup")
        if needs_rebuild:
            cur.execute("""
            CREATE TABLE path_key_index_compact (
                path_token TEXT NOT NULL,
                kv_key     TEXT NOT NULL,
                gene_id    TEXT NOT NULL,
                PRIMARY KEY (path_token, kv_key, gene_id)
            ) WITHOUT ROWID
            """)
            cur.execute(
                "CREATE TEMP TABLE _dead_pairs AS "
                "SELECT path_token, kv_key FROM path_key_index "
                "GROUP BY path_token, kv_key HAVING COUNT(*) > ?",
                (noise_cutoff,),
            )
            cur.execute(
                "CREATE INDEX temp._dead_pairs_idx "
                "ON _dead_pairs(path_token, kv_key)"
            )
            cur.execute(
                "INSERT INTO path_key_index_compact "
                "SELECT path_token, kv_key, gene_id FROM path_key_index o "
                "WHERE NOT EXISTS ("
                "  SELECT 1 FROM _dead_pairs d "
                "  WHERE d.path_token = o.path_token "
                "  AND d.kv_key = o.kv_key)"
            )
            cur.execute("DROP TABLE path_key_index")
            cur.execute(
                "ALTER TABLE path_key_index_compact "
                "RENAME TO path_key_index"
            )
            cur.execute(
                "CREATE INDEX IF NOT EXISTS idx_pki_gene "
                "ON path_key_index(gene_id)"
            )
            cur.execute("DROP TABLE _dead_pairs")
        conn.commit()
    except sqlite3.Error:
        conn.rollback()
        raise

    report["rows_after"] = cur.execute(
        "SELECT COUNT(*) FROM path_key_index").fetchone()[0]
    report["rows_pruned"] = rows_before - report["rows_after"]
    report["hint"] = "run VACUUM (/admin/vacuum) to reclaim freed pages"
    log.info(
        "path_key_index compaction: %d -> %d rows (-%d dead, cutoff=%d), "
        "lookup_index_dropped=%s, without_rowid=%s",
        rows_before, report["rows_after"], report["rows_pruned"],
        noise_cutoff, report["had_lookup_index"], needs_rebuild,
    )
    return report



# ---------------------------------------------------------------------------
# filename_index
# ---------------------------------------------------------------------------

def sync_filename_index(
    cur: sqlite3.Cursor,
    gene_id: str,
    source_id: Optional[str],
    bulk: bool = False,
    bulk_prior_source: Optional[str] = None,
    bulk_is_new: bool = False,
) -> None:
    """Populate the filename-anchor reverse index.

    ``bulk=True`` (storage.bulk: ``idx_filename_gene`` is dropped) skips the
    delete for a new gene and otherwise deletes by primary key: a gene holds at
    most one row, keyed by the stem of the source it was last indexed from.
    """
    from .. import filename_anchor as _fa
    if not bulk:
        cur.execute("DELETE FROM filename_index WHERE gene_id = ?", (gene_id,))
    elif not bulk_is_new:
        prior_stem = _fa.filename_stem(bulk_prior_source)
        if prior_stem is not None:
            cur.execute(
                "DELETE FROM filename_index WHERE filename_stem = ? AND gene_id = ?",
                (prior_stem, gene_id),
            )
    try:
        _fa.index_gene(cur.connection, gene_id, source_id)
    except Exception:
        log.debug("filename_index upsert skipped for gene=%s", gene_id, exc_info=True)
