"""Which row an ingested document goes to, and who owns it.

A row has at most one owner, and ingesting must not change what another party
can find, so each party has its own row for a text, under an id made from the
party and the text. A text nobody owns has the hash of the text as its id.
Earlier versions gave that plain id to the first party too; it keeps those rows.

The id goes back to the caller, so it must not depend on what other parties
stored.

The functions here run inside the caller's write transaction and never commit.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass
from typing import Any, Optional

from .. import clock
from ..schemas import ChromatinState, Gene, StructuralRelation

#: What ``place`` decided.
OWNED = "owned"    # write it; it belongs to the caller
SHARED = "shared"  # write it; it belongs to nobody
KEEP = "keep"      # nobody owns the stored one and the caller can read it: leave it

#: How much of a file its parent document holds.
PARENT_CONTENT_CHARS = 1024


@dataclass(frozen=True)
class Owner:
    """The party an ingest acts for.

    ``reads_unowned`` is False when the caller's searches skip documents nobody
    owns (a scope plugin may do that); it then gets its own copy of such a text.
    """

    party_id: str
    org_id: Optional[str] = None
    reads_unowned: bool = True


def copy_id(text: str, party_id: Optional[str]) -> str:
    """The id of ``party_id``'s own copy of ``text``; ``None`` is nobody's."""
    from ..knowledge_store import KnowledgeStore
    return KnowledgeStore.make_gene_id(f"{party_id or ''}\0{text}")


def applies(store: Any, owner: Optional[Owner]) -> bool:
    """Whether an ingest has to look at owners at all.

    Not for a frozen or sharded store (its writes are no-ops), nor when the
    caller names no party and no document has an owner.
    """
    if getattr(store, "read_only", True):
        return False
    return owner is not None or store.conn.execute(
        "SELECT 1 FROM gene_attribution LIMIT 1").fetchone() is not None


def _stored(conn: Any, gene_id: str) -> Optional[tuple]:
    """``(owner, tier, source, codons)`` of a stored document."""
    row = conn.execute(
        "SELECT a.party_id, g.chromatin, g.source_id, g.codons FROM genes g "
        "LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id WHERE g.gene_id = ?",
        (gene_id,),
    ).fetchone()
    return None if row is None else tuple(row)


def place(
    conn: Any, gene: Gene, text: str, owner: Optional[Owner],
    *, parent: bool = False, shared_chunks: bool = False,
) -> str:
    """Choose ``gene.gene_id``, record its owner, and say whether to write it.

    ``gene`` arrives with its plain id. ``text`` is what that id was made from:
    the content, or for a ``parent`` its path; an unowned parent is reused only
    if nobody owns the caller's chunks either (``shared_chunks``). The owner row is written first,
    so that a failed write can leave an owner without a document but never a
    document without its owner.
    """
    party = owner.party_id if owner else None
    mine = copy_id(text, party)
    held = _stored(conn, mine)
    if held is not None and held[0] == party:
        gene.gene_id = mine
    else:
        held = _stored(conn, gene.gene_id)
        if held is None:
            if party is not None:
                gene.gene_id = mine
        elif held[0] != party:
            _, tier, source, codons = held
            # An archived document is one no search returns.
            readable = held[0] is None and tier < int(ChromatinState.HETEROCHROMATIN) and owner.reads_unowned
            if readable and (
                not parent or (shared_chunks and json.loads(codons or "[]") == list(gene.codons))
            ):
                # Its path, tags and tier are what every party searches, so
                # the caller only confirms that the text is current.
                if source == gene.source_id:
                    conn.execute(
                        "UPDATE genes SET last_verified_at = ? WHERE gene_id = ?", (clock.now(), gene.gene_id))
                return KEEP
            gene.gene_id = mine

    if owner is None:
        # A deleted document leaves its owner row behind.
        conn.execute("DELETE FROM gene_attribution WHERE gene_id = ?", (gene.gene_id,))
        return SHARED
    _set_owner(conn, gene.gene_id, owner)
    return OWNED


def _set_owner(conn: Any, gene_id: str, owner: Owner) -> None:
    conn.execute(
        "INSERT INTO gene_attribution (gene_id, party_id, authored_at, org_id) "
        "VALUES (?, ?, ?, COALESCE(?, (SELECT org_id FROM parties WHERE party_id = ?), 'local')) "
        "ON CONFLICT(gene_id) DO UPDATE SET party_id = excluded.party_id, org_id = excluded.org_id, "
        "authored_at = excluded.authored_at, participant_id = NULL, agent_id = NULL, authored_tz = NULL "
        "WHERE party_id != excluded.party_id",
        (gene_id, owner.party_id, time.time(), owner.org_id, owner.party_id),
    )


def parent_text(source_path: str) -> str:
    """What a parent document's id is made from."""
    return source_path + "::parent"


def unowned_parent_id(conn: Any, source_path: str, plain_id: str) -> str:
    """The id of the parent that an ingest naming no party wrote for a file."""
    copy = copy_id(parent_text(source_path), None)
    return plain_id if _stored(conn, copy) is None else copy


def file_parents_with_their_chunks(cur: Any) -> int:
    """Give parent documents stored without an owner the owner of their text.

    A parent holds the start of its file, so it belongs to whoever owns one of
    the chunks that start comes from. A parent whose start nobody owns stays
    unowned. Idempotent; the cost follows the number of owned documents.
    """
    # CROSS JOIN fixes the order: a store without owners must not read its links.
    parents = [r[0] for r in cur.execute(
        "SELECT DISTINCT r.gene_id_b FROM gene_attribution a "
        "CROSS JOIN gene_relations r ON r.relation = ? AND r.gene_id_a = a.gene_id "
        "LEFT JOIN gene_attribution p ON p.gene_id = r.gene_id_b WHERE p.gene_id IS NULL",
        (int(StructuralRelation.CHUNK_OF),),
    ).fetchall()]
    filed = 0
    for parent_id in parents:
        row = cur.execute("SELECT codons FROM genes WHERE gene_id = ?", (parent_id,)).fetchone()
        chars = 0
        for chunk_id in json.loads(row[0] or "[]") if row else ():
            chunk = cur.execute(
                "SELECT length(g.content), a.party_id, a.org_id FROM genes g "
                "LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id WHERE g.gene_id = ?",
                (chunk_id,),
            ).fetchone()
            if chunk is None:
                continue
            if chunk[1] is not None:
                _set_owner(cur, parent_id, Owner(chunk[1], chunk[2]))
                filed += 1
                break
            chars += chunk[0] or 0
            if chars >= PARENT_CONTENT_CHARS:
                break
    return filed
