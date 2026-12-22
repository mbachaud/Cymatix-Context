"""Where the party name comes from, and how a given party_id is normalised.

Three defects found 2026-12-21 while fixing anonymous party visibility (#646):

1. ``CYMATIX_PARTY_ID`` was documented as setting ``[session]
   default_party_id`` but ``config.py`` never read it.
2. ``CYMATIX_DEVICE`` was read both as the hardware pin (``cpu``/``cuda``/...)
   and as the party name, so the MCP install snippet's
   ``CYMATIX_DEVICE=<party-id>`` logged "Invalid CYMATIX_DEVICE" at every
   start, and a hardware pin ``CYMATIX_DEVICE=cpu`` filed documents under a
   party called ``cpu``.
3. ``/context`` and ``/fingerprint`` used a body ``party_id`` as given, while
   ``/ingest`` lowercases and trims it, so ``party_id="Alice"`` could not find
   what ``party_id="Alice"`` ingested.
"""

from __future__ import annotations

import json
import logging
import socket
from pathlib import Path
from unittest import mock

import pytest

from cymatix_context import hardware
from cymatix_context.config import load_config
from cymatix_context.server.helpers import _local_attribution_defaults

from tests.conftest import make_client

_ENV_KEYS = (
    "CYMATIX_PARTY_ID", "CYMATIX_DEVICE", "CYMATIX_PARTY", "CYMATIX_HARDWARE_DEVICE",
    "CYMATIX_ORG", "CYMATIX_USER", "CYMATIX_AGENT", "CYMATIX_CONFIG",
)
_DOC = "the zanzibar quokka migration ledger lists seventeen ferry crossings"
_QUERY = "zanzibar quokka migration ferry crossings"
_TAGS = {"domains": ["zanzibar", "quokka", "migration"]}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def _host() -> str:
    return socket.gethostname().strip().lower()[:64]


# ── 1. CYMATIX_PARTY_ID sets [session] default_party_id ────────────────

def test_party_id_env_sets_default_party_id(monkeypatch, tmp_path):
    monkeypatch.setenv("CYMATIX_PARTY_ID", "env-party")
    cfg = load_config(str(tmp_path / "missing.toml"))
    assert cfg.session.default_party_id == "env-party"


def test_party_id_env_wins_over_toml(monkeypatch, tmp_path):
    toml = tmp_path / "cymatix.toml"
    toml.write_text('[session]\ndefault_party_id = "toml-party"\n', encoding="utf-8")
    assert load_config(str(toml)).session.default_party_id == "toml-party"
    monkeypatch.setenv("CYMATIX_PARTY_ID", "env-party")
    assert load_config(str(toml)).session.default_party_id == "env-party"


def test_blank_party_id_env_leaves_toml(monkeypatch, tmp_path):
    toml = tmp_path / "cymatix.toml"
    toml.write_text('[session]\ndefault_party_id = "toml-party"\n', encoding="utf-8")
    monkeypatch.setenv("CYMATIX_PARTY_ID", "   ")
    assert load_config(str(toml)).session.default_party_id == "toml-party"


# ── 2. CYMATIX_DEVICE: hardware pin vs party name ──────────────────────

def test_party_name_in_device_is_not_a_hardware_warning(monkeypatch, caplog):
    monkeypatch.setenv("CYMATIX_DEVICE", "gandalf")
    with caplog.at_level(logging.WARNING, logger="cymatix.hardware"):
        assert hardware._resolve_requested_device("cpu") == "cpu"
    assert not [r for r in caplog.records if "CYMATIX_DEVICE" in r.getMessage()]


def test_hardware_device_env_is_the_hardware_pin(monkeypatch):
    monkeypatch.setenv("CYMATIX_HARDWARE_DEVICE", "cpu")
    monkeypatch.setenv("CYMATIX_DEVICE", "gandalf")
    assert hardware._resolve_requested_device("cuda") == "cpu"


def test_hardware_device_env_wins_over_legacy_device_pin(monkeypatch):
    monkeypatch.setenv("CYMATIX_HARDWARE_DEVICE", "cuda")
    monkeypatch.setenv("CYMATIX_DEVICE", "cpu")
    assert hardware._resolve_requested_device("auto") == "cuda"


def test_legacy_device_hardware_pin_still_works(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "CPU")
    assert hardware._resolve_requested_device("cuda") == "cpu"


def test_hardware_pin_in_device_is_not_a_party(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "cpu")
    assert _local_attribution_defaults()[1] == _host()


def test_hardware_pin_in_device_falls_back_to_legacy_party(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "cuda")
    monkeypatch.setenv("CYMATIX_PARTY", "Legacy-Box")
    assert _local_attribution_defaults()[1] == "legacy-box"


def test_party_name_in_device_is_still_the_party(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "Gandalf")
    assert _local_attribution_defaults()[1] == "gandalf"


def test_party_id_env_is_the_party_source(monkeypatch):
    monkeypatch.setenv("CYMATIX_PARTY_ID", "Team-Z")
    monkeypatch.setenv("CYMATIX_DEVICE", "gandalf")
    assert _local_attribution_defaults()[1] == "team-z"


def test_mcp_ingest_and_presence_party_agree(monkeypatch):
    from cymatix_context.mcp import mcp_server

    monkeypatch.setenv("CYMATIX_PARTY_ID", "team-z")
    monkeypatch.setenv("CYMATIX_DEVICE", "gandalf")
    assert mcp_server._default_ingest_identity()["party_id"] == "team-z"
    assert mcp_server._default_party_id() == "team-z"


def test_mcp_party_skips_hardware_pin(monkeypatch):
    from cymatix_context.mcp import mcp_server

    monkeypatch.setenv("CYMATIX_DEVICE", "cpu")
    assert mcp_server._default_ingest_identity().get("party_id") in (None, _host())
    assert mcp_server._default_party_id().strip().lower() == _host()


def test_mcp_context_party_is_normalised(monkeypatch):
    from cymatix_context.mcp import mcp_server

    monkeypatch.setenv("CYMATIX_PARTY_ID", "  Team-Z ")
    assert mcp_server._default_party_id() == "team-z"


def test_mem_sync_forwards_party_id_not_hardware_pin(monkeypatch, tmp_path):
    from cymatix_context import mem_sync

    monkeypatch.setenv("CYMATIX_PARTY_ID", "team-z")
    monkeypatch.setenv("CYMATIX_DEVICE", "cpu")
    sent = {}

    class _Resp:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def read(self):
            return b'{"gene_ids": []}'

    def _fake_urlopen(req, timeout=None):
        sent.update(json.loads(req.data.decode("utf-8")))
        return _Resp()

    with mock.patch.object(mem_sync.urllib.request, "urlopen", _fake_urlopen):
        mem_sync._ingest_file("http://127.0.0.1:1", Path(tmp_path / "m.md"), "body", {})
    assert sent["party_id"] == "team-z"


def test_hardware_names_match_hardware_module():
    from cymatix_context.identity.party import HARDWARE_DEVICE_NAMES

    assert HARDWARE_DEVICE_NAMES == frozenset(hardware._VALID_DEVICES)


# ── 3. /context and /fingerprint normalise a given party_id ────────────

def _ingest(client, **extra):
    body = {"content": _DOC, "content_type": "text", "metadata": dict(_TAGS)}
    body.update(extra)
    resp = client.post("/ingest", json=body)
    assert resp.status_code == 200, resp.text
    return set(resp.json()["gene_ids"])


def _context_ids(client, **extra):
    body = {"query": _QUERY, "decoder_mode": "none", "ignore_delivered": True}
    body.update(extra)
    resp = client.post("/context", json=body)
    assert resp.status_code == 200, resp.text
    data = resp.json()
    if isinstance(data, list):
        data = data[0]
    return {c["gene_id"] for c in (data.get("agent") or {}).get("citations") or []}


def _fingerprint_ids(client, **extra):
    resp = client.post("/fingerprint", json={"query": _QUERY, **extra})
    assert resp.status_code == 200, resp.text
    return {row.get("gene_id") for row in resp.json().get("fingerprints", [])}


def test_context_party_id_is_case_and_space_insensitive(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")
    with make_client() as client:
        ids = _ingest(client, party_id="Alice")
        assert ids & _context_ids(client, party_id="Alice"), (
            "/context with the party_id the document was ingested under must find it"
        )
        assert ids & _context_ids(client, party_id=" ALICE ")
        assert not (ids & _context_ids(client, party_id="bob"))


def test_fingerprint_party_id_is_case_insensitive(monkeypatch):
    monkeypatch.setenv("CYMATIX_DEVICE", "testhost")
    with make_client() as client:
        ids = _ingest(client, party_id="Alice")
        assert ids & _fingerprint_ids(client, party_id="ALICE")
        assert not (ids & _fingerprint_ids(client, party_id="bob"))


def test_anonymous_party_from_party_id_env_over_http(monkeypatch):
    monkeypatch.setenv("CYMATIX_PARTY_ID", "Team-Z")
    monkeypatch.setenv("CYMATIX_DEVICE", "gandalf")
    with make_client() as client:
        ids = _ingest(client)
        conn = client.app.state.cymatix.genome.conn
        parties = {
            r[0] for r in conn.execute(
                f"SELECT party_id FROM gene_attribution WHERE gene_id IN ({','.join('?' * len(ids))})",
                tuple(ids),
            ).fetchall()
        }
        assert parties == {"team-z"}
        assert ids & _context_ids(client)
        assert ids & _context_ids(client, party_id="TEAM-Z")
