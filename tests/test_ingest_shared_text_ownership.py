"""Two parties that ingest the same text can both find it afterwards.

Party rule: a caller gets the documents its own party owns or nobody owns.
Ingesting a text must not change what any other party can find.
"""

from __future__ import annotations

import pytest

from tests.conftest import make_client

_DOC = "the zanzibar quokka migration ledger lists seventeen ferry crossings"
_QUERY = "zanzibar quokka migration ferry crossings"


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


@pytest.fixture
def client():
    with make_client() as c:
        yield c


def _ingest(client, source, **extra):
    resp = client.post("/ingest", json={
        "content": _DOC, "content_type": "text",
        "metadata": {"path": source, "domains": ["zanzibar", "quokka", "migration"]},
        **extra,
    })
    assert resp.status_code == 200, resp.text
    assert resp.json()["count"] == 1


def _finds(client, party_id):
    """Whether /context gives ``party_id`` the document's text."""
    resp = client.post("/context", json={
        "query": _QUERY, "decoder_mode": "none", "ignore_delivered": True, "party_id": party_id,
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    data = data[0] if isinstance(data, list) else data
    return "seventeen ferry crossings" in data["content"]


def test_second_party_does_not_take_the_first_partys_document(client):
    _ingest(client, "/alice/ledger.md", party_id="alice")
    assert _finds(client, "alice")
    assert not _finds(client, "bob")

    _ingest(client, "/bob/ledger.md", party_id="bob")

    assert _finds(client, "bob")
    assert _finds(client, "alice")
    assert not _finds(client, "carol")


def test_a_party_does_not_take_a_document_nobody_owns(client):
    _ingest(client, "/shared/ledger.md", local_federation=False)
    assert _finds(client, "alice")
    assert _finds(client, "bob")

    _ingest(client, "/bob/ledger.md", party_id="bob")

    assert _finds(client, "bob")
    assert _finds(client, "alice")


def test_every_document_of_a_chunked_file_has_the_ingesting_partys_owner(client):
    text = "\n\n".join(f"## Section {i}\n\n{_DOC} {i}. " + "filler words here. " * 150 for i in range(4))
    resp = client.post("/ingest", json={
        "content": text, "content_type": "text", "metadata": {"path": "README.md"}, "party_id": "alice",
    })
    assert resp.json()["count"] >= 2, "the file must chunk, so that it gets a parent document"

    owners = {r[0] for r in client.app.state.cymatix.genome.conn.execute(
        "SELECT a.party_id FROM genes g LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id")}

    assert owners == {"alice"}
    assert not _finds(client, "bob")


def test_reingesting_unchanged_text_keeps_one_document(client):
    for _ in range(2):
        _ingest(client, "/alice/ledger.md", party_id="alice")
    assert client.app.state.cymatix.genome.conn.execute(
        "SELECT COUNT(*) FROM genes").fetchone()[0] == 1
    assert _finds(client, "alice")
    assert not _finds(client, "bob")
