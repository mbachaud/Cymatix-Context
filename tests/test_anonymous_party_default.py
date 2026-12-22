"""Anonymous /ingest and anonymous /context must resolve the same party.

Found 2026-12-20 on a live server: a document POSTed to /ingest with no
party_id was attributed to the host's device party (``_local_attribution_defaults``,
e.g. ``gandalf``), while /context with no party_id filtered on
``[session] default_party_id`` (``"default"``). The party filter in
``query_docs`` then dropped the caller's own document.

The isolation tests here pin that the fix does not open one party's
documents to another.
"""

from __future__ import annotations

import pytest

from cymatix_context.config import SessionConfig

from tests.conftest import make_client, make_cymatix_config

_DOC = "the zanzibar quokka migration ledger lists seventeen ferry crossings"
_QUERY = "zanzibar quokka migration ferry crossings"
_TAGS = {"domains": ["zanzibar", "quokka", "migration"]}


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    # Deterministic device party for both sides (the bug reproduces with the
    # real hostname too; pinning keeps the test independent of the host).
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


def _ingest(client, **extra):
    body = {"content": _DOC, "content_type": "text", "metadata": dict(_TAGS)}
    body.update(extra)
    resp = client.post("/ingest", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert data["count"] >= 1
    return set(data["gene_ids"])


def _context_gene_ids(client, **extra):
    body = {"query": _QUERY, "decoder_mode": "none", "ignore_delivered": True}
    body.update(extra)
    resp = client.post("/context", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    if isinstance(data, list):
        data = data[0]
    citations = (data.get("agent") or {}).get("citations") or []
    return {c["gene_id"] for c in citations}


def test_anonymous_ingest_is_visible_to_anonymous_context():
    with make_client() as client:
        gene_ids = _ingest(client)
        assert gene_ids & _context_gene_ids(client), (
            "a document ingested with no party_id must be returned to a /context "
            "call with no party_id"
        )


def test_anonymous_fingerprint_sees_anonymous_ingest():
    with make_client() as client:
        gene_ids = _ingest(client)
        resp = client.post("/fingerprint", json={"query": _QUERY})
        assert resp.status_code == 200, resp.text
        found = {row.get("gene_id") for row in resp.json().get("fingerprints", [])}
        assert gene_ids & found


def test_configured_default_party_is_used_by_both_sides():
    cfg = make_cymatix_config(session=SessionConfig(default_party_id="team-a"))
    with make_client(cfg) as client:
        gene_ids = _ingest(client)
        conn = client.app.state.cymatix.genome.conn
        parties = {
            r[0] for r in conn.execute(
                f"SELECT party_id FROM gene_attribution WHERE gene_id IN ({','.join('?' * len(gene_ids))})",
                tuple(gene_ids),
            ).fetchall()
        }
        assert parties == {"team-a"}
        assert gene_ids & _context_gene_ids(client)


def test_other_party_document_stays_hidden_from_anonymous_caller():
    with make_client() as client:
        alice_ids = _ingest(client, party_id="alice")
        assert not (alice_ids & _context_gene_ids(client)), (
            "an anonymous caller must not see a document attributed to another party"
        )
        assert not (alice_ids & _context_gene_ids(client, party_id="bob"))
        assert alice_ids & _context_gene_ids(client, party_id="alice")


def test_explicit_party_does_not_see_anonymous_documents():
    with make_client() as client:
        anon_ids = _ingest(client)
        assert not (anon_ids & _context_gene_ids(client, party_id="bob"))
