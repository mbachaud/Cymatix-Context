"""A saved chat exchange belongs to the party that had it.

The chat proxy stores each question and answer as a document. It was stored
with no owner, so an answer written from one party's documents could be found
by every other party.
"""

from __future__ import annotations

import json

import httpx
import pytest

from cymatix_context.identity.registry import Registry

from tests.conftest import make_client, make_gene

QUESTION = "when does the zanzibar ferry leave"
ANSWER = "The zanzibar ferry leaves at noon."


@pytest.fixture
def client(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_DISABLE_LEARN"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")
    with make_client() as c:
        yield c


@pytest.fixture
def manager(client):
    return client.app.state.cymatix


def _owner(manager, gene_id):
    row = Registry(manager.genome).get_attribution(gene_id)
    return row and row.party_id


def _found(manager, party_id):
    return {g.gene_id for g in manager._retrieve(["zanzibar", "ferry"], [], 12, party_id=party_id)}


# ── the exchange ──────────────────────────────────────────────────────


def test_only_its_party_finds_an_exchange(manager):
    gene_id = manager.learn(QUESTION, ANSWER, party_id="alice")
    assert _owner(manager, gene_id) == "alice"
    assert gene_id in _found(manager, "alice")
    assert gene_id not in _found(manager, "bob")


def test_an_exchange_without_a_party_stays_unowned(manager):
    """In-process callers (the library, the CLI) name no party."""
    gene_id = manager.learn(QUESTION, ANSWER)
    assert _owner(manager, gene_id) is None
    assert gene_id in _found(manager, "bob")


def test_the_same_exchange_in_two_parties_is_two_documents(manager):
    """Ids come from the text, so the second would take over the first."""
    unowned = manager.learn(QUESTION, ANSWER)
    alices = manager.learn(QUESTION, ANSWER, party_id="alice")
    bobs = manager.learn(QUESTION, ANSWER, party_id="bob")
    assert len({unowned, alices, bobs}) == 3
    assert manager.learn(QUESTION, ANSWER, party_id="alice") == alices
    assert _found(manager, "alice") == {unowned, alices}
    assert _found(manager, "bob") == {unowned, bobs}


def test_the_owner_is_recorded_before_the_document(manager, monkeypatch):
    """Otherwise a search between the two writes sees it as unowned."""
    owners = []
    upsert = manager.genome.upsert_doc

    def _spy(gene, *args, **kwargs):
        owners.append(_owner(manager, gene.gene_id))
        return upsert(gene, *args, **kwargs)

    monkeypatch.setattr(manager.genome, "upsert_doc", _spy)
    manager.learn(QUESTION, ANSWER, party_id="alice")
    assert owners == ["alice"]


def test_an_exchange_whose_owner_cannot_be_recorded_is_not_stored(manager, monkeypatch):
    def _fail(*_args, **_kwargs):
        raise RuntimeError("disk full")

    monkeypatch.setattr(Registry, "attribute_gene", _fail)
    assert manager.learn(QUESTION, ANSWER, party_id="alice") is None
    assert _found(manager, "bob") == set()


def test_an_exchange_not_yet_written_follows_the_party_rule(manager, monkeypatch):
    """Searches also read a buffer of exchanges that are still being stored."""
    seen = {}

    def _search_during_the_write(gene, *_args, **_kwargs):
        # As the tagger would, so the buffer lookup can match it.
        gene.promoter.domains = ["zanzibar"]
        seen.update({party: gene.gene_id in _found(manager, party) for party in ("alice", "bob", None)})
        return gene.gene_id

    monkeypatch.setattr(manager.genome, "upsert_doc", _search_during_the_write)
    manager.learn(QUESTION, ANSWER, party_id="alice")
    assert seen == {"alice": True, "bob": False, None: True}


def test_a_frozen_store_gets_no_owner_row(manager, monkeypatch):
    monkeypatch.setattr(manager.genome, "read_only", True)
    gene_id = manager.learn(QUESTION, ANSWER, party_id="alice")
    assert _owner(manager, gene_id) is None


def test_a_store_that_takes_no_writes_is_left_alone(manager, monkeypatch):
    """A sharded store ignores upserts and has no attribution table to write."""
    class _Sharded:
        def upsert_doc(self, gene):
            return gene.gene_id

    with monkeypatch.context() as mp:
        mp.setattr(manager, "genome", _Sharded())
        assert manager.learn(QUESTION, ANSWER, party_id="alice")


# ── facts distilled from several exchanges ────────────────────────────


def test_consolidation_keeps_parties_apart(manager, monkeypatch):
    prompts = []

    class _Backend:
        def complete(self, prompt, **_kwargs):
            prompts.append(prompt)
            who = [name for name in ("alice", "bob", "nobody") if f"{name} asks" in prompt]
            return json.dumps([f"zanzibar fact of {' and '.join(who)}"])

    monkeypatch.setattr(manager.ribosome, "backend", _Backend())
    monkeypatch.setattr(manager.ribosome, "encode", lambda text, content_type: make_gene(text))
    manager._session_buffer = [
        ("alice asks one", "yes", "alice"),
        ("bob asks", "no", "bob"),
        ("alice asks two", "yes", "alice"),
        ("nobody asks", "maybe", None),
    ]

    gene_ids = manager.consolidate_session()

    assert len(prompts) == 3
    assert "alice asks one" in prompts[0] and "alice asks two" in prompts[0]
    facts = {manager.genome.get_gene(g).content: _owner(manager, g) for g in gene_ids}
    assert facts == {
        "zanzibar fact of alice": "alice",
        "zanzibar fact of bob": "bob",
        "zanzibar fact of nobody": None,
    }
    assert manager._session_buffer == []


# ── the chat route ────────────────────────────────────────────────────


@pytest.fixture
def upstream(monkeypatch):
    """A model server that answers plain and streaming chats with ANSWER."""
    def _answer(request):
        if json.loads(request.content).get("stream"):
            chunk = json.dumps({"choices": [{"delta": {"content": ANSWER}}]})
            return httpx.Response(200, text=f"data: {chunk}\n\ndata: [DONE]\n\n")
        return httpx.Response(200, json={"choices": [{"message": {"content": ANSWER}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(_answer), **kw))


@pytest.mark.parametrize("stream", [False, True], ids=["plain", "stream"])
@pytest.mark.parametrize("body, owner", [({"party_id": " Alice "}, "alice"), ({}, "testhost")])
def test_chat_files_the_exchange_under_the_callers_party(client, manager, upstream, stream, body, owner):
    resp = client.post("/v1/chat/completions", json={
        "model": "m", "stream": stream, "messages": [{"role": "user", "content": QUESTION}], **body,
    })
    assert resp.status_code == 200 and "noon" in resp.text
    rows = manager.genome.conn.execute(
        "SELECT g.content, a.party_id FROM genes g LEFT JOIN gene_attribution a USING (gene_id)").fetchall()
    assert [(ANSWER in content, party) for content, party in map(tuple, rows)] == [(True, owner)]
