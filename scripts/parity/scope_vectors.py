"""What Python's ``QueryScope`` lets a caller see, for the Rust engine.

    python scripts/parity/scope_vectors.py   # writes rust/cymatix-core/tests/data/scope_vectors.json

``tests/test_rust_scopes.py`` fails when the file is out of date.
"""
from __future__ import annotations

import dataclasses
import itertools
import json
import sqlite3
import sys
from pathlib import Path

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from cymatix_context.knowledge_store import filter_gene_ids_by_scope
from cymatix_context.plugins.api import QueryScope
from cymatix_context.server.security import classify_route

REPO = Path(__file__).resolve().parents[2]
OUT = REPO / "rust" / "cymatix-core" / "tests" / "data" / "scope_vectors.json"

SCOPES = [
    QueryScope(),
    QueryScope(org_id="acme"),
    QueryScope(org_id="other"),
    QueryScope(org_id=""),
    QueryScope(party_id="ann"),
    QueryScope(party_id="bob"),
    QueryScope(participant_id="p1"),
    QueryScope(org_id="acme", party_id="ann", participant_id="p1", allow_unattributed=False),
    QueryScope(allow_unattributed=False),
    QueryScope(party_id="ann", allow_unattributed=False),
    QueryScope(allowed_acl_tags=()),
    QueryScope(allowed_acl_tags=("red",)),
    QueryScope(allowed_acl_tags=("blue", "red", "7")),
    QueryScope(denied_source_kinds=("code",)),
    QueryScope(denied_source_kinds=("", "text")),
    QueryScope(allowed_acl_tags=("green",), denied_source_kinds=("text",), org_id="acme"),
    QueryScope(deny_all=True),
]

#: ``source_kind``, the promoter as it is stored, and ``(org, party, participant)`` or None.
DOCUMENTS = [
    ("code", "{}", None),
    ("text", None, None),
    (None, "", ("acme", "ann", "p1")),
    ("text", '{"metadata": {"acl_tags": ["red", "green"]}}', ("acme", "ann", None)),
    ("code", '{"metadata": {"acl_tags": ["blue"]}}', ("acme", "bob", "p2")),
    ("text", '{"acl_tags": ["red"]}', ("other", "bob", None)),
    ("text", '{"acl_tags": ["red"], "metadata": {"acl_tags": null}}', (None, "ann", None)),
    ("text", '{"acl_tags": ["red"], "metadata": {"acl_tags": []}}', ("", "ann", "")),
    ("text", '{"acl_tags": ["red"], "metadata": {"acl_tags": "red"}}', None),
    ("text", '{"metadata": {"acl_tags": [7, null, ["red"]]}}', None),
    ("text", '{"metadata": ["acl_tags"], "acl_tags": ["green"]}', ("acme", "carl", None)),
    ("", '["red"]', None),
    ("text", "no json", None),
    ("text", '{"metadata": {"acl_tags": [true, 1.5]}}', None),
]

ROUTES = [
    (method, path)
    for method, paths in {
        "GET": "/ /health /health/ //health /health/history /healthy /stats /metrics /metrics/tokens /context/expand "
        "/genes/a /genes /documents/a /debug/preview /debug /sessions /sessions/a/recent /sessionsx "
        "/session/a/manifest /session/a /hitl/recent /replicas /bridge/status /vault/status /sync/status /sync/rescan "
        "/trace/recent /trace/a /admin/config-dump /admin/swap-db /admin /plugins/a/b /plugins/a /plugins /new",
        "POST": "/context /context/ /context/packet /context/refresh-plan /fingerprint /v1/chat/completions /ingest "
        "/ingest/ /consolidate /sessions/register /sessions/a/heartbeat /sessions /hitl/emit /replicas/a /bridge/a "
        "/vault/a /export/obsidian /sync/rescan /trace/action /admin/swap-db /admin/shutdown /admin/announce_restart "
        "/admin/genes/tombstone /admin/refresh /admin//refresh /plugins/a/b/c /new",
        "HEAD": "/admin/a /new",
        "DELETE": "/genes/a /plugins/a/b /trace/a",
    }.items()
    for path in paths.split()
]


def shown(scope: QueryScope) -> dict:
    default = QueryScope()
    fields = dataclasses.asdict(scope)
    return {k: list(v) if isinstance(v, tuple) else v for k, v in fields.items() if v != getattr(default, k)}


def store() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE genes (gene_id TEXT PRIMARY KEY, source_kind TEXT, promoter TEXT)")
    conn.execute("CREATE TABLE gene_attribution (gene_id TEXT, org_id TEXT, party_id TEXT, participant_id TEXT)")
    for at, (kind, promoter, owner) in enumerate(DOCUMENTS):
        conn.execute("INSERT INTO genes VALUES (?, ?, ?)", (f"d{at:02}", kind, promoter))
        if owner is not None:
            conn.execute("INSERT INTO gene_attribution VALUES (?, ?, ?, ?)", (f"d{at:02}", *owner))
    return conn


def vectors() -> dict:
    conn = store()
    ids = [f"d{at:02}" for at in range(len(DOCUMENTS))] + ["not-there"]

    def seen(scope: QueryScope) -> list:
        return sorted(filter_gene_ids_by_scope(conn.cursor(), ids, scope))

    return {
        "documents": [
            {"source_kind": kind, "promoter": promoter, "owner": owner} for kind, promoter, owner in DOCUMENTS
        ],
        "scopes": [
            {"scope": shown(scope), "is_unrestricted": scope.is_unrestricted, "sees": seen(scope)} for scope in SCOPES
        ],
        "both": [
            {"scopes": [shown(a), shown(b)], "is": shown(a.intersect(b)), "sees": seen(a.intersect(b))}
            for a, b in itertools.product(SCOPES, repeat=2)
        ],
        "actions": [[method, path, classify_route(method, path)] for method, path in ROUTES],
    }


def text() -> str:
    return json.dumps(vectors(), indent=1, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    OUT.write_text(text(), encoding="utf-8", newline="\n")
    print(f"wrote {OUT}")
