"""The "superseded" miss follows the caller's query scope.

A security plugin can limit which documents a request may use. The lookup that
names the newer document behind a "superseded" miss ignored that limit, so it
could name the source of a document outside it. ``test_superseded_party_filter``
covers the party rule for the same lookup.
"""

from __future__ import annotations

from contextlib import closing
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.plugins.api import QueryScope
from cymatix_context.retrieval.freshness import check_superseded
from cymatix_context.server import create_app

from tests.conftest import make_cymatix_config, make_gene

OLD = SimpleNamespace(gene_id="old")
QUERY = "zebra quota"
# Long enough that the answer's health does not end the verdict early.
OLD_TEXT = "\n".join(f"zebra quota rule {n}: the limit is ninety for group {n}." for n in range(80))

NO_SECRETS = QueryScope(denied_source_kinds=("secret",))
DENY_ALL = QueryScope(allow_unattributed=False, deny_all=True)


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


def _source(name):
    # A URL, so no file on disk decides the verdict.
    return f"https://example.com/{name}"


def _add(store, gene_id, content, *, kind="doc", owner=None, supersedes=None):
    gene = make_gene(content, domains=content.split()[:2], gene_id=gene_id)
    gene.source_id = _source(gene_id)
    gene.source_kind = kind
    gene.supersedes = supersedes
    store.upsert_doc(gene, apply_gate=False)
    if owner is not None:
        store.conn.execute(
            "INSERT OR IGNORE INTO parties(party_id, display_name, created_at) VALUES (?, ?, 1)", (owner, owner))
        store.conn.execute(
            "INSERT INTO gene_attribution(gene_id, party_id, authored_at) VALUES (?, ?, 1)", (gene_id, owner))
    store.conn.commit()


def _seed(store, *successors):
    """A plain document and, in this order, one replacement per (name, kind, owner)."""
    _add(store, "old", OLD_TEXT)
    for name, kind, owner in successors:
        _add(store, name, f"walrus ledger of {name}", kind=kind, owner=owner, supersedes="old")


SECRET = ("hidden", "secret", None)
PLAIN = ("plain", "doc", None)
BOBS = ("bobs", "doc", "bob")


# -- the lookup --------------------------------------------------------------


@pytest.mark.parametrize("successors, scope, party, want", [
    ([SECRET], NO_SECRETS, None, None),
    ([PLAIN], NO_SECRETS, None, "plain"),
    ([SECRET, PLAIN], NO_SECRETS, None, "plain"),
    ([SECRET, PLAIN], None, None, "hidden"),
    ([SECRET, PLAIN], QueryScope(), None, "hidden"),
    ([PLAIN], DENY_ALL, None, None),
    # Both rules at once: a successor must pass each of them.
    ([SECRET, BOBS], NO_SECRETS, "alice", None),
    ([SECRET, BOBS, PLAIN], NO_SECRETS, "alice", "plain"),
    ([SECRET, BOBS], NO_SECRETS, "bob", "bobs"),
    ([BOBS, SECRET], QueryScope(), "alice", "hidden"),
])
def test_lookup_names_the_first_successor_in_scope(successors, scope, party, want):
    with closing(KnowledgeStore(":memory:")) as store:
        _seed(store, *successors)
        got = check_superseded(store, OLD, party_id=party, query_scope=scope)
        assert got == (want and _source(want))


# -- the route ---------------------------------------------------------------


class _ScopePlugin:
    name = "scope"
    version = "1.0.0"
    requires_core = ">=0.12.0"

    def __init__(self, scope):
        self.scope = scope

    def retrieval_scope(self, principal, request_meta):
        return self.scope


def _ask(scope, *successors):
    app = create_app(make_cymatix_config(), plugins=[_ScopePlugin(scope)])
    with TestClient(app) as client:
        _seed(app.state.cymatix.genome, *successors)
        resp = client.post("/context", json={"query": QUERY})
    assert resp.status_code == 200, resp.text
    entry = resp.json()[0]
    block = entry.get("miss") or entry.get("know")
    assert block, entry
    return block.get("reason"), block.get("refresh_targets"), resp.text


def test_context_does_not_name_a_document_outside_the_scope():
    reason, _targets, text = _ask(NO_SECRETS, SECRET)
    assert "zebra quota rule" in text
    assert _source("hidden") not in text
    assert reason != "superseded"


def test_context_names_a_successor_in_scope_behind_a_hidden_one():
    reason, targets, text = _ask(NO_SECRETS, SECRET, PLAIN)
    assert (reason, targets) == ("superseded", [_source("plain")])
    assert _source("hidden") not in text


@pytest.mark.parametrize("scope", [None, QueryScope()])
def test_context_without_a_limit_names_the_first_successor(scope):
    reason, targets, _text = _ask(scope, SECRET, PLAIN)
    assert (reason, targets) == ("superseded", [_source("hidden")])


def test_context_with_everything_denied_names_nothing():
    _reason, _targets, text = _ask(DENY_ALL, PLAIN)
    assert "zebra quota rule" not in text
    assert "https://example.com/" not in text
