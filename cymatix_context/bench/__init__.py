"""EnterpriseRAG-Bench local harness backend.

Provides:
- Deterministic 1st-pass retrieval baseline execution with full receipt
  provenance (commit SHA, store path/bytes, config digest, needle set).
- Baseline-gated two-slot connector configuration (Slot A: packet filter /
  final ranker reducer; Slot B: answering / responding agent) supporting
  provider subscriptions, API keys, and paid mobile router endpoints.
- Live connector verification and full connected benchmark execution with
  SSE progress streaming and side-by-side baseline comparison.
"""

from .catalog import BENCHMARK_SUITES, BenchmarkSuite, list_benchmark_suites, resolve_suite
from .models import (
    AuthMode,
    BaselineReceipt,
    BenchConfig,
    BenchStateStore,
    ConnectedReceipt,
    ConnectorSlot,
    ConnectorVerifyResult,
    ProviderKind,
    redact_url,
)
from .connectors import (
    ConnectorClient,
    ConnectorError,
    extract_safe_headers,
    validate_connector_url,
)
from .runner import BenchRunner

__all__ = [
    "AuthMode",
    "BENCHMARK_SUITES",
    "BaselineReceipt",
    "BenchConfig",
    "BenchRunner",
    "BenchStateStore",
    "BenchmarkSuite",
    "ConnectedReceipt",
    "ConnectorClient",
    "ConnectorError",
    "ConnectorSlot",
    "ConnectorVerifyResult",
    "ProviderKind",
    "extract_safe_headers",
    "list_benchmark_suites",
    "redact_url",
    "resolve_suite",
    "validate_connector_url",
]
