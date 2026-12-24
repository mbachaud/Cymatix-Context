"""``POST /admin/compact`` runs the density gate over the open documents."""
from __future__ import annotations

import pytest

from tests.conftest import make_client, make_gene


@pytest.fixture
def client():
    client = make_client()
    genome = client.app.state.cymatix.genome
    for gene_id, source in (("keep", "notes/plan.md"), ("noise", "app/node_modules/left-pad/index.js")):
        gene = make_gene(gene_id=gene_id, domains=["cache"], content=f"text of {gene_id}")
        gene.source_id = source
        genome.upsert_doc(gene, apply_gate=False)
    return client


def open_documents(client):
    rows = client.app.state.cymatix.genome.conn.execute("SELECT gene_id FROM genes WHERE chromatin = 0 ORDER BY gene_id")
    return [r[0] for r in rows]


def test_compact_answers_with_its_counts(client):
    reply = client.post("/admin/compact")
    assert reply.status_code == 200, reply.text
    assert (reply.json()["scanned"], reply.json()["to_heterochromatin"]) == (2, 1)
    assert reply.json()["by_reason"]["deny_list"] == 1
    assert open_documents(client) == ["keep"]


def test_compact_dry_run_changes_nothing(client):
    reply = client.post("/admin/compact", params={"dry_run": "true"})
    assert reply.status_code == 200, reply.text
    assert reply.json()["to_heterochromatin"] == 1
    assert open_documents(client) == ["keep", "noise"]
