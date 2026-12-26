"""Metrics: both servers send what our Grafana dashboards show, under the same names and labels."""
from __future__ import annotations

import json
import re
import socket
import time
from concurrent import futures
from contextlib import contextmanager

import pytest

from scripts.parity import tape
from scripts.parity.build_fixture import REPO
from scripts.parity.write_check import StubUpstream
from tests.test_parity_security import BINARY, QUERY, both

needs_rust = pytest.mark.skipif(BINARY is None, reason="no cymatix program")

DASHBOARDS = sorted((REPO / "deploy/otel/grafana/dashboards").glob("*.json")) + [REPO / "docs/dashboards/cymatix-pipeline.json"]
LISTED = REPO / "tests/parity/metrics.json"

#: What the collector adds to a name for Prometheus.
SUFFIX = re.compile(r"(_bucket|_count|_sum)$")


def on_dashboards() -> set:
    found = set()
    for path in DASHBOARDS:
        for expr in re.findall(r'"(?:expr|query)":\s*"((?:[^"\\]|\\.)*)"', path.read_text(encoding="utf-8")):
            found |= {SUFFIX.sub("", name) for name in re.findall(r"\bcymatix_[a-z0-9_]+", expr)}
    return found


def test_every_metric_of_the_dashboards_is_listed():
    """Sent by the Rust server, or left out for a reason."""
    listed = json.loads(LISTED.read_text(encoding="utf-8"))
    assert not set(listed["sent"]) & set(listed["left_out"])
    # The collector gives every counter this ending.
    names = {name.removesuffix("_total") for name in {*listed["sent"], *listed["left_out"]}}
    assert names == {name.removesuffix("_total") for name in on_dashboards()}


class Received:
    """What came last of each series: {(name, labels): (kind, unit, value or count, sum, steps)}."""

    def __init__(self) -> None:
        self.series, self.resource, self.exports = {}, {}, 0

    def Export(self, request, context):
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceResponse

        def plain(value):
            return getattr(value, value.WhichOneof("value"))
        self.exports += 1
        for resource in request.resource_metrics:
            self.resource = {a.key: plain(a.value) for a in resource.resource.attributes}
            for metric in (m for scope in resource.scope_metrics for m in scope.metrics):
                kind = metric.WhichOneof("data")
                data = getattr(metric, kind)
                assert kind == "gauge" or data.aggregation_temporality == 2, "Prometheus needs running totals"
                for point in data.data_points:
                    labels = tuple(sorted((a.key, str(plain(a.value))) for a in point.attributes))
                    if kind == "histogram":
                        value = (point.count, round(point.sum, 3), tuple(point.explicit_bounds))
                    else:
                        value = (getattr(point, point.WhichOneof("value")),)
                    self.series[metric.name, labels] = (kind, metric.unit, *value)
        return ExportMetricsServiceResponse()


@contextmanager
def receiver():
    grpc = pytest.importorskip("grpc")
    services = pytest.importorskip("opentelemetry.proto.collector.metrics.v1.metrics_service_pb2_grpc")
    received = Received()
    server = grpc.server(futures.ThreadPoolExecutor(2))
    services.add_MetricsServiceServicer_to_server(received, server)
    port = server.add_insecure_port("127.0.0.1:0")
    server.start()
    try:
        yield f"127.0.0.1:{port}", received
    finally:
        server.stop(0).wait()


#: A tight, a focused, a refused and a replaced answer.
QUESTIONS = ["Which port does the server use?", "calculate the total invoice tax + refund", "tiegroup0", "lifecycle retention period"]


def exercise(ask) -> None:
    """Something for every metric."""
    for body in (QUERY, QUERY, {**QUERY, "session_id": "chat-2", "caller_model_class": "frontier", "agent": "codex"},
                 {"query": "zzyzx qwertz"}, {"query": "how do redis and sqlite compare", "agent": "somebody"},
                 *({"query": query} for query in QUESTIONS)):
        assert ask("POST", "/context", body)[0] == 200
    assert ask("POST", "/context/packet", {"query": "port of the server"})[0] == 200
    assert ask("POST", "/ingest", {"content": "The lighthouse keeper at Skagen repaired the brass foghorn."})[0] == 200
    assert ask("POST", "/hitl/emit", {"pause_type": "uncertainty_check", "party_id": "desk"})[0] == 200
    chat = {"model": "gemma4:e4b", "messages": [{"role": "user", "content": "how does the cache eviction policy work"}]}
    assert ask("POST", "/v1/chat/completions", chat)[0] == 200
    assert ask("POST", "/v1/chat/completions", {**chat, "stream": True})[0] == 200
    assert ask("GET", "/stats")[0] == 200
    assert ask("POST", "/admin/shutdown", {})[0] == 200
    if ask.server:
        ask.server.process.wait(timeout=30)


#: As ``tests/parity/config-tight.toml``: some answers are sure, and some questions refused.
SETTINGS = {
    "[abstain]\n": "[abstain]\nratio_threshold_rrf_norm = 1.95\n",
    "[context]\n": '[context]\nfreshness_basis = "source"\n',
    "emit_floor      = 0.45": "emit_floor = 0.01",
}


def sent_by(tmp_path, only=None):
    out = []
    with StubUpstream() as upstream:
        with receiver() as (first, a), receiver() as (second, b):
            env = dict(CYMATIX_OTEL_ENABLED="1", CYMATIX_OTEL_LOGS_ENABLED="0", CYMATIX_SERVER_UPSTREAM=upstream.url)
            engines = {"CYMATIX_OTEL_ENDPOINT": first}, {"CYMATIX_OTEL_ENDPOINT": second}
            with both(tmp_path, "", engines, SETTINGS, store="store.db", **env) as servers:
                for ask in servers:
                    exercise(ask)
            out += [a, b]
    return out


#: Parts of Python's search and answer that the Rust server does not do, or not as a part of their own.
ONLY_PYTHON = {("signal", name) for name in
               ("fusion_prep", "lex_anchor", "publish_scores", "rrf_telemetry", "tag_prefix", "tier_telemetry")} | {
    ("stage", name) for name in ("cwola", "delivery_log", "delivery_lookup")}
#: Sent every half minute, and only when something goes wrong.
RESOURCE = ("service.name", "service.instance.id", "cymatix.lane", "deployment.host")
NOT_SEEN = {"cymatix_genome_wal_size_bytes", "cymatix_genome_checkpoint_blocked_total"}


@needs_rust
def test_both_servers_send_the_same_numbers(tmp_path):
    received, rust = sent_by(tmp_path)
    names = set(json.loads(LISTED.read_text(encoding="utf-8"))["sent"].values())

    def comparable(received):
        out = {}
        for (name, labels), (kind, unit, *value) in received.series.items():
            if name in names - NOT_SEEN and not ONLY_PYTHON & set(labels):
                if unit == "s":
                    del value[1]  # how long it took
                out[name, labels] = (kind, unit, *value)
        return out
    def listed(series):
        return sorted([name, [list(label) for label in labels], *(list(v) if isinstance(v, tuple) else v for v in value)]
                      for (name, labels), value in series.items())
    assert listed(comparable(rust)) == tape.answer("metrics", lambda: listed(comparable(received)))
    assert {name for name, _ in comparable(rust)} == names - NOT_SEEN
    assert {name for name, _ in rust.series} <= names
    python = tape.answer("resource", lambda: {name: received.resource[name].replace(socket.gethostname(), "HOST") for name in RESOURCE})
    assert {name: rust.resource[name].replace(socket.gethostname(), "HOST") for name in RESOURCE} == python


@needs_rust
@pytest.mark.parametrize("listens", [False, True])
def test_a_dead_collector_holds_nothing_up(tmp_path, listens):
    """Nobody at its address, or somebody who never answers."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        if listens:
            sock.listen()
        address = "127.0.0.1:%d" % sock.getsockname()[1]
        rust = {"CYMATIX_OTEL_ENABLED": "1", "CYMATIX_OTEL_ENDPOINT": address}
        with both(tmp_path, "", engines=({}, rust)) as (_, ask):
            started = time.monotonic()
            for _ in range(5):
                assert ask("POST", "/context", QUERY)[0] == 200
            assert time.monotonic() - started < 5
            assert ask("POST", "/admin/shutdown", {})[0] == 200
            assert ask.server.process.wait(timeout=10) == 0
        assert f"metrics are sent to http://{address}" in (tmp_path / "rust.log").read_text(encoding="utf-8")


def test_both_know_the_same_prices():
    def prices():
        from cymatix_context.telemetry.genai_telemetry import PRICE_TABLE
        return {model: [row["input"], row["output"], row["cached"]] for model, row in PRICE_TABLE.items()}
    text = (REPO / "rust/cymatix-server/src/model_calls.rs").read_text(encoding="utf-8")
    rows = re.findall(r'price\("([^"]+)", ([\d.]+), ([\d.]+), ([\d.]+)\)', text)
    assert {model: list(map(float, all_three)) for model, *all_three in rows} == tape.answer("prices", prices)
