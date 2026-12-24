"""The query path reads one clock, which a comparison run can freeze."""
from __future__ import annotations

import re
import time
from pathlib import Path

import pytest

from cymatix_context import clock

PKG = Path(clock.__file__).parent

QUERY_PATH = (
    "context_manager.py",
    "context_packet.py",
    "knowledge_store.py",
    "identity/cwola.py",
    "identity/registry.py",
    "identity/session_delivery.py",
    "schemas.py",
    "scoring/know_calibration.py",
    "server/helpers.py",
    "server/routes_context.py",
    "storage/co_activation.py",
)

# Real elapsed time or telemetry: must keep running when the clock is frozen.
ALLOWED = {
    ("context_manager.py", '"ts": _time.time(),'),  # pipeline ring entries
    ("context_manager.py", "self._last_activity_ts: float = _time.time()"),  # idle detection
    ("knowledge_store.py", "t0 = _time.time()"),  # rebuild_fts duration
    ("knowledge_store.py", "elapsed = _time.time() - t0"),
    ("server/helpers.py", "expires_unix = int(_time.time() + retention_hours * 3600)"),  # vault pins
}

_READ = re.compile(r"\b_?time\.time\(\)")


def unexpected_clock_reads() -> list[str]:
    found = []
    for name in QUERY_PATH:
        for n, line in enumerate((PKG / name).read_text(encoding="utf-8").splitlines(), 1):
            text = line.strip()
            if not _READ.search(text) or text.startswith("#") or "``" in text:
                continue
            if "_wall" in text or (name, text) in ALLOWED:
                continue
            found.append(f"{name}:{n}: {text}")
    return found


def test_now_uses_real_time_by_default(monkeypatch):
    monkeypatch.delenv("CYMATIX_TEST_NOW", raising=False)
    assert abs(clock.now() - time.time()) < 5


def test_now_is_frozen_by_env(monkeypatch):
    monkeypatch.setenv("CYMATIX_TEST_NOW", "1798000000")
    assert clock.now() == 1798000000.0


@pytest.mark.parametrize("value", ["tomorrow", "", "nan", "inf", "-5"])
def test_bad_value_falls_back_to_real_time(monkeypatch, value):
    monkeypatch.setenv("CYMATIX_TEST_NOW", value)
    assert abs(clock.now() - time.time()) < 5


def test_missing_created_at_defaults_to_the_frozen_clock(monkeypatch):
    # Such a row must not look recent (or old) depending on when the test runs.
    from cymatix_context.accel import clear_parse_caches, parse_epigenetics

    monkeypatch.setenv("CYMATIX_TEST_NOW", "1500000000")
    clear_parse_caches()
    assert parse_epigenetics("{}", use_cache=False).created_at == 1500000000.0


def test_query_path_has_no_direct_clock_reads():
    assert unexpected_clock_reads() == []


def test_latency_and_idle_time_stay_real_when_frozen(monkeypatch):
    from tests.conftest import make_client

    monkeypatch.setenv("CYMATIX_TEST_NOW", "1500000000")
    with make_client() as client:
        body = client.post("/context", json={"query": "cache eviction", "clean": True}).json()[0]
        idle_since = client.app.state.cymatix._last_activity_ts
    assert 0 <= body["agent"]["latency_ms"] < 60_000
    assert abs(idle_since - time.time()) < 120
