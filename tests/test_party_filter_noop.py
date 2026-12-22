"""A party filter that cannot exclude anything must not cost the fast paths.

``query_docs(party_id=P)`` keeps documents attributed to P or not attributed
at all, and drops documents attributed to another party. When no document is
attributed to any party but P, that filter excludes nothing, yet it used to
switch off the tag clean fast path, the ``.tagidx`` sidecar and compact
tiers. Every anonymous HTTP ``/context`` call passes a party, so the server
never got the paths the in-process benches measure.

Pinned here: identical output with and without the shortcut, the fast path
taken when the filter is a no-op, and the filter still applied (fast path
off) as soon as another party owns a document.
"""

from __future__ import annotations

import time

import pytest

from cymatix_context.knowledge_store import KnowledgeStore

from tests.test_tag_clean_fastpath import _clean

_Q = ["alpha", "zeta", "theta"]


def _attribute(store: KnowledgeStore, gene_id: str, party: str) -> None:
    store.conn.execute(
        "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, ?)",
        (party, party, time.time()),
    )
    store.conn.execute(
        "INSERT OR REPLACE INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, ?)",
        (gene_id, party, time.time()),
    )
    store.conn.commit()


def _run(store, party):
    docs = store.query_docs(domains=list(_Q), entities=[], max_genes=8, party_id=party)
    contrib = sorted(
        (gid, sorted((k, repr(v)) for k, v in c.items()))
        for gid, c in store.last_tier_contributions.items()
    )
    return [d.gene_id for d in docs], contrib


def _reference(store, party, monkeypatch):
    """Output with the no-op shortcut disabled: the filter SQL always applied."""
    with monkeypatch.context() as m:
        m.setattr(KnowledgeStore, "_party_filter_scope", lambda self, cur, p: (p, True))
        return _run(store, party)


@pytest.fixture(autouse=True)
def _fastpath_on(monkeypatch):
    monkeypatch.setenv("CYMATIX_TAG_CLEAN_FASTPATH", "1")


def test_no_attribution_rows_party_query_takes_fastpath(tmp_path, monkeypatch):
    store = _clean(tmp_path)
    try:
        assert store._tag_clean_snapshot(block=True)
        ref = _reference(store, "me", monkeypatch)
        unfiltered = _run(store, None)
        used = store._tag_fastpath_used
        got = _run(store, "me")
        assert store._tag_fastpath_used == used + 1
        assert got == ref == unfiltered
    finally:
        store.close()


def test_only_own_party_attributed_keeps_bonus_and_takes_fastpath(tmp_path, monkeypatch):
    store = _clean(tmp_path)
    try:
        _attribute(store, "v00", "me")
        assert store._tag_clean_snapshot(block=True)
        ref = _reference(store, "me", monkeypatch)
        used = store._tag_fastpath_used
        got = _run(store, "me")
        assert store._tag_fastpath_used == used + 1
        assert got == ref
        # The own-party bonus still applies: it is not a filter.
        assert any(k == "party_attr" for gid, c in got[1] if gid == "v00" for k, _ in c)
    finally:
        store.close()


def test_other_party_attributed_still_filters(tmp_path, monkeypatch):
    store = _clean(tmp_path)
    try:
        _attribute(store, "v01", "alice")
        _attribute(store, "v00", "me")
        assert store._tag_clean_snapshot(block=True)
        used = store._tag_fastpath_used
        ids, contrib = _run(store, "me")
        assert "v01" not in ids
        assert "v01" not in {gid for gid, _ in contrib}
        assert store._tag_fastpath_used == used  # real filter -> validated path
        alice_ids, _ = _run(store, "alice")
        assert "v01" in alice_ids
        assert "v00" not in alice_ids
    finally:
        store.close()


@pytest.mark.parametrize("party", ["me", "alice", "zzz", "a"])
def test_scope_detects_other_party_on_either_side(tmp_path, party):
    """``!=`` is checked as ``<`` and ``>``: a party sorting before or after
    the caller's must both count as another party."""
    store = _clean(tmp_path)
    try:
        _attribute(store, "v01", "m")
        cur = store.conn.cursor()
        eff, filtered = store._party_filter_scope(cur, party)
        assert eff == party
        assert filtered is True
        eff, filtered = store._party_filter_scope(cur, "m")
        assert (eff, filtered) == ("m", False)
    finally:
        store.close()


def test_scope_without_any_attribution_drops_party(tmp_path):
    store = _clean(tmp_path)
    try:
        assert store._party_filter_scope(store.conn.cursor(), "me") == (None, False)
        assert store._party_filter_scope(store.conn.cursor(), None) == (None, False)
    finally:
        store.close()
