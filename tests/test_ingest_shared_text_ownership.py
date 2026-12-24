"""Two parties that ingest the same text can both find it afterwards.

Party rule: a caller gets the documents its own party owns or nobody owns.
Ingesting a text must not change what any other party can find.
"""

from __future__ import annotations

import pytest

from cymatix_context.config import IngestionConfig, SyncConfig
from cymatix_context.identity.ownership import Owner, copy_id, file_parents_with_their_chunks
from cymatix_context.identity.registry import Registry
from cymatix_context.knowledge_store import KnowledgeStore
from cymatix_context.sync.worker import SyncWorker
from tests.conftest import make_client, make_cymatix_config

_DOC = "the zanzibar quokka migration ledger lists seventeen ferry crossings"
_QUERY = "zanzibar quokka migration ferry crossings"
_PLAIN = KnowledgeStore.make_gene_id(_DOC)
_FILE = "\n\n".join(
    f"## Section {i}\n\n{_DOC} {i}. " + " ".join(
        f"Crossing {i}{n} left pier {n % 9} under captain Moreau{n} carrying {n * 7} crates of tea." for n in range(40))
    for i in range(4))


@pytest.fixture(autouse=True)
def _pin_device(monkeypatch):
    for key in ("CYMATIX_PARTY", "CYMATIX_PARTY_ID", "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")


@pytest.fixture
def client():
    with make_client(make_cymatix_config(ingestion=IngestionConfig(backend="ollama"))) as c:
        yield c


@pytest.fixture
def manager(client):
    return client.app.state.cymatix


def _post(client, content, source, **extra):
    resp = client.post("/ingest", json={
        "content": content, "content_type": "text",
        "metadata": {"path": source, "domains": ["zanzibar", "quokka", "migration"]}, **extra,
    })
    assert resp.status_code == 200, resp.text
    return resp.json()


def _ingest(client, source, **extra):
    data = _post(client, _DOC, source, **extra)
    assert data["count"] == 1
    return data["gene_ids"][0]


def _finds(client, party_id):
    """Whether /context gives ``party_id`` the document's text."""
    resp = client.post("/context", json={
        "query": _QUERY, "decoder_mode": "none", "ignore_delivered": True, "party_id": party_id,
    })
    assert resp.status_code == 200, resp.text
    data = resp.json()
    data = data[0] if isinstance(data, list) else data
    return "seventeen ferry crossings" in data["content"]


def _rows(manager):
    """gene_id -> (owner, source) of every stored document."""
    return {r[0]: (r[1], r[2]) for r in manager.genome.conn.execute(
        "SELECT g.gene_id, a.party_id, g.source_id FROM genes g "
        "LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id")}


def _parents(manager):
    """gene_id -> (owner, content) of every parent document."""
    return {r[0]: (r[1], r[2]) for r in manager.genome.conn.execute(
        "SELECT g.gene_id, a.party_id, g.content FROM genes g "
        "LEFT JOIN gene_attribution a ON a.gene_id = g.gene_id WHERE g.key_values LIKE '%is_parent=true%'")}


# ── two parties ─────────────────────────────────────────────────────

def test_second_party_does_not_take_the_first_partys_document(client, manager):
    first = _ingest(client, "/alice/ledger.md", party_id="alice")
    assert _finds(client, "alice")
    assert not _finds(client, "bob")

    second = _ingest(client, "/bob/ledger.md", party_id="bob")

    assert (first, second) == (copy_id(_DOC, "alice"), copy_id(_DOC, "bob"))
    assert _rows(manager) == {first: ("alice", "/alice/ledger.md"), second: ("bob", "/bob/ledger.md")}
    assert _finds(client, "bob")
    assert _finds(client, "alice")
    assert not _finds(client, "carol")


def test_reingesting_keeps_each_partys_one_copy(client, manager):
    ids = {p: _ingest(client, f"/{p}/ledger.md", party_id=p) for p in ("alice", "bob")}
    for p in ("bob", "alice", "bob"):
        assert _ingest(client, f"/{p}/ledger.md", party_id=p) == ids[p]
    assert len(_rows(manager)) == 2

    manager.genome.delete_gene(ids["alice"])
    assert _ingest(client, "/bob/ledger.md", party_id="bob") == ids["bob"]
    assert _rows(manager) == {ids["bob"]: ("bob", "/bob/ledger.md")}


def test_the_owner_keeps_who_and_when(client, manager):
    gene_id = _ingest(client, "/alice/ledger.md", party_id="alice", participant_handle="al")
    _ingest(client, "/bob/ledger.md", party_id="bob", participant_handle="bo")
    found = Registry(manager.genome).get_attributions_for_genes([gene_id])[gene_id]
    assert (found["party_id"], found["handle"]) == ("alice", "al")


# ── ids say nothing about other parties ─────────────────────────────

def _own_plain_rows(manager, party_id):
    """Put ``party_id``'s documents under plain ids, as earlier versions stored them."""
    manager.ingest(_FILE, "text", {"path": "README.md"})
    manager.ingest(_DOC, "text", {"path": "/alice/ledger.md"})
    registry = Registry(manager.genome)
    registry.ensure_party(party_id)
    for gene_id in _rows(manager):
        registry.attribute_gene(gene_id, party_id=party_id)
    return _rows(manager)


@pytest.mark.parametrize("text", [_DOC, _FILE], ids=["one-chunk", "chunked"])
def test_the_returned_ids_do_not_depend_on_what_another_party_stored(text):
    def bobs_ids(alice_first):
        with make_client(make_cymatix_config(ingestion=IngestionConfig(backend="ollama"))) as c:
            if alice_first:
                _post(c, text, "README.md", party_id="alice")
            ids = _post(c, text, "README.md", party_id="bob")["gene_ids"]
            return ids, {g for g, (owner, _) in _rows(c.app.state.cymatix).items() if owner == "bob"}

    assert bobs_ids(True) == bobs_ids(False)


def test_an_unowned_ingest_gets_the_same_id_whatever_a_party_stored(client):
    _ingest(client, "/alice/ledger.md", party_id="alice")
    assert _ingest(client, "/repo/ledger.md", local_federation=False) == _PLAIN


def test_a_party_keeps_the_plain_ids_it_already_owns(client, manager):
    before = _own_plain_rows(manager, "alice")
    assert _PLAIN in before
    assert _ingest(client, "/alice/ledger.md", party_id="alice") == _PLAIN
    _post(client, _FILE, "README.md", party_id="alice")
    assert _rows(manager) == before

    assert _ingest(client, "/bob/ledger.md", party_id="bob") == copy_id(_DOC, "bob")
    assert _rows(manager)[_PLAIN] == ("alice", "/alice/ledger.md")


def test_a_saved_exchange_and_the_same_text_ingested_are_one_document(client, manager):
    from tests.conftest import make_gene
    exchange = make_gene(_DOC)
    manager._record_owner(exchange, "alice")
    manager.genome.upsert_doc(exchange)
    assert _ingest(client, "/alice/ledger.md", party_id="alice") == exchange.gene_id
    assert len(_rows(manager)) == 1


# ── callers whose identity cannot be resolved ───────────────────────

@pytest.mark.parametrize("identity", [
    {"participant_id": "no-such-participant"},
    {"participant_id": ["no-such-participant"]},
    {"participant_id": "no-such-participant", "local_federation": False},
    {"participant_handle": "al", "local_federation": False},
    {"agent_handle": "claude", "local_federation": False},
    {"agent_id": "no-such-agent", "local_federation": False},
    {"party_id": "  ", "local_federation": False},
], ids=str)
def test_a_named_identity_without_a_party_is_refused(client, manager, identity):
    resp = client.post("/ingest", json={"content": _DOC, **identity})
    assert resp.status_code == 400
    assert "party_id" in resp.json()["error"]
    assert _rows(manager) == {}


def test_an_unknown_participant_of_a_named_org_files_under_the_org(client, manager):
    gene_id = _ingest(client, "/a.md", participant_id="no-such-participant", org_id="acme")
    assert _rows(manager) == {gene_id: ("org:acme", "/a.md")}


def test_a_known_participant_files_under_its_party_not_the_org(client, manager):
    pid = client.post("/sessions/register", json={"party_id": "alice", "handle": "alice"}).json()["participant_id"]
    gene_id = _ingest(client, "/a.md", participant_id=pid, org_id="acme")
    assert _rows(manager) == {gene_id: ("alice", "/a.md")}


@pytest.mark.parametrize("extra", [{}, {"participant_handle": "al"}], ids=["anonymous", "handle"])
def test_a_failed_registration_still_files_under_the_callers_party(client, manager, monkeypatch, extra):
    def _fail(*_a, **_k):
        raise RuntimeError("registry down")

    monkeypatch.setattr(client.app.state.registry, "local_participant", _fail)
    gene_id = _ingest(client, "/a.md", **extra)
    assert _rows(manager) == {gene_id: ("testhost", "/a.md")}


# ── text nobody owns ────────────────────────────────────────────────

def test_a_party_does_not_take_a_document_nobody_owns(client, manager):
    _ingest(client, "/shared/ledger.md", local_federation=False)
    assert _finds(client, "alice")
    assert _finds(client, "bob")

    data = _post(client, _DOC, "/bob/ledger.md", party_id="bob")

    assert data["gene_ids"] == [_PLAIN] and data["attributed"] == 0
    assert _rows(manager) == {_PLAIN: (None, "/shared/ledger.md")}
    assert _finds(client, "bob")
    assert _finds(client, "alice")


def test_ingesting_an_unowned_file_again_refreshes_it(client, manager):
    _ingest(client, "/shared/ledger.md", local_federation=False)
    manager.genome.conn.execute("UPDATE genes SET last_verified_at = 1")
    manager.genome.conn.commit()

    _ingest(client, "/shared/ledger.md", party_id="bob")

    assert manager.genome.conn.execute("SELECT last_verified_at FROM genes").fetchone()[0] > 1
    assert _rows(manager) == {_PLAIN: (None, "/shared/ledger.md")}


def test_a_party_cannot_change_the_tags_of_an_unowned_document(client, manager):
    _ingest(client, "/shared/ledger.md", local_federation=False)
    read = "SELECT promoter, key_values, chromatin, source_kind, mtime FROM genes"
    before = tuple(manager.genome.conn.execute(read).fetchone())

    resp = client.post("/ingest", json={
        "content": _DOC, "content_type": "text", "party_id": "bob",
        "metadata": {"path": "/shared/ledger.md", "domains": ["planted"], "source_kind": "log", "mtime": 9e9}})

    assert resp.json()["gene_ids"] == [_PLAIN]
    assert tuple(manager.genome.conn.execute(read).fetchone()) == before


def test_a_deleted_unowned_document_can_be_ingested_privately(client, manager):
    _ingest(client, "/shared/ledger.md", local_federation=False)
    manager.genome.tombstone_genes([_PLAIN])
    _ingest(client, "/bob/ledger.md", party_id="bob")
    assert _finds(client, "bob")
    assert not _finds(client, "alice")


def test_a_caller_that_cannot_read_unowned_documents_gets_a_copy(manager):
    manager.ingest(_DOC, "text", {"path": "/shared/ledger.md"})
    (gene_id,) = manager.ingest(
        _DOC, "text", {"path": "/bob/ledger.md"}, owner=Owner("bob", reads_unowned=False))
    assert _rows(manager) == {_PLAIN: (None, "/shared/ledger.md"), gene_id: ("bob", "/bob/ledger.md")}


# ── ingest that names no party ──────────────────────────────────────

def test_ingest_without_a_party_leaves_an_owned_document_alone(client, manager):
    alice = _ingest(client, "/alice/ledger.md", party_id="alice")
    for _ in range(2):
        (gene_id,) = manager.ingest(_DOC, "text", {"path": "/repo/ledger.md"})
    assert gene_id == _PLAIN
    assert _rows(manager) == {alice: ("alice", "/alice/ledger.md"), _PLAIN: (None, "/repo/ledger.md")}
    assert _finds(client, "alice")
    assert _finds(client, "bob")


def test_without_any_owner_every_id_is_the_plain_one(manager):
    ids = manager.ingest(_FILE, "text", {"path": "README.md"})
    stored = manager.genome.conn.execute("SELECT gene_id, content FROM genes").fetchall()
    chunks = {r[0]: r[1] for r in stored if r[0] in ids}
    assert all(gid == KnowledgeStore.make_gene_id(text) for gid, text in chunks.items())
    assert set(_parents(manager)) == {manager._make_parent_doc_id("README.md")}
    assert {owner for owner, _ in _rows(manager).values()} == {None}


# ── chunked files ───────────────────────────────────────────────────

def test_every_document_of_a_chunked_file_has_the_ingesting_partys_owner(client, manager):
    assert _post(client, _FILE, "README.md", party_id="alice")["count"] >= 2
    assert {owner for owner, _ in _rows(manager).values()} == {"alice"}
    assert not _finds(client, "bob")


def test_two_parties_files_at_one_path_have_their_own_parents(client, manager):
    for p in ("alice", "bob", "alice"):
        _post(client, f"{p} wrote this.\n\n{_FILE}", "README.md", party_id=p)
    parents = _parents(manager)
    assert sorted((owner, text.split()[0]) for owner, text in parents.values()) == [
        ("alice", "alice"), ("bob", "bob")]


def test_a_file_nobody_owns_keeps_its_parent(client, manager):
    manager.ingest(_FILE, "text", {"path": "README.md"})
    before = _rows(manager)
    # The mock tagger gives no tags, so the density gate archives the chunks.
    manager.genome.conn.execute("UPDATE genes SET chromatin = 0")
    manager.genome.conn.commit()
    _post(client, _FILE, "README.md", party_id="bob")
    assert _rows(manager) == before


def test_a_changed_copy_of_an_unowned_file_does_not_reach_its_parent(client, manager):
    manager.ingest(_FILE, "text", {"path": "README.md"})
    _post(client, "bob wrote this.\n\n" + _FILE, "README.md", party_id="bob")
    assert {(owner, text.startswith("bob")) for owner, text in _parents(manager).values()} == {
        (None, False), ("bob", True)}


def test_stored_parents_get_the_owner_of_their_chunks(client, manager):
    conn = manager.genome.conn
    _post(client, _FILE, "/alice/a.md", party_id="alice")
    manager.ingest("unrelated " + _FILE.replace(_DOC, "another text"), "text", {"path": "/repo/b.md"})
    conn.execute("DELETE FROM gene_attribution WHERE gene_id IN "
                 "(SELECT gene_id FROM genes WHERE key_values LIKE '%is_parent=true%')")
    conn.commit()
    assert {owner for owner, _ in _parents(manager).values()} == {None}

    assert file_parents_with_their_chunks(conn.cursor()) == 1
    assert sorted((owner or "", text.startswith("unrelated")) for owner, text in _parents(manager).values()) == [
        ("", True), ("alice", False)]
    assert file_parents_with_their_chunks(conn.cursor()) == 0


# ── folder sync ─────────────────────────────────────────────────────

@pytest.fixture
def synced(manager, tmp_path):
    path = tmp_path / "ledger.md"
    path.write_text(_DOC, encoding="utf-8")
    worker = SyncWorker(manager, SyncConfig(enabled=True, roots=[str(tmp_path)]), holder="test-worker")
    return worker, path


def _live(manager):
    return {(owner, content) for owner, content in map(tuple, manager.genome.conn.execute(
        "SELECT a.party_id, g.content FROM genes g LEFT JOIN gene_attribution a USING (gene_id) "
        "WHERE g.chromatin < 2"))}


def test_sync_and_a_partys_copy_of_the_same_file(client, manager, synced):
    worker, path = synced
    _ingest(client, str(path.resolve()), party_id="alice")

    report = worker.run_pass()
    assert (report.ingested, report.tombstoned) == (1, 0)
    assert _live(manager) == {("alice", _DOC), (None, _DOC)}
    assert worker.run_pass().unchanged == 1

    # The file no longer says this: both copies of it are out of date.
    path.write_text("an entirely different sentence about harbour pilots", encoding="utf-8")
    worker.run_pass()
    assert _live(manager) == {(None, "an entirely different sentence about harbour pilots")}


def test_deleting_a_synced_file_leaves_a_partys_copy_from_elsewhere(client, manager, synced):
    worker, path = synced
    _ingest(client, "/alice/ledger.md", party_id="alice")
    worker.run_pass()
    path.unlink()
    worker.run_pass()
    assert _live(manager) == {("alice", _DOC)}


# ── failure ─────────────────────────────────────────────────────────

def test_a_document_whose_owner_cannot_be_recorded_is_not_stored(client, manager, monkeypatch):
    from cymatix_context.identity import ownership

    def _fail(*_a, **_k):
        raise RuntimeError("no owner row")

    monkeypatch.setattr(ownership, "_set_owner", _fail)
    resp = client.post("/ingest", json={"content": _DOC, "party_id": "alice"})
    assert resp.status_code == 422
    assert _rows(manager) == {}
