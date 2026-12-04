"""Schemas, secret redaction, and atomic receipt/config state for the bench harness."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
from dataclasses import asdict, is_dataclass
from enum import Enum
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, Field


class AuthMode(str, Enum):
    """How a benchmark connector slot authenticates with its upstream."""

    SUBSCRIPTION_OAUTH = "subscription_oauth"
    API_KEY = "api_key"
    MOBILE_ROUTER = "mobile_router"


class ProviderKind(str, Enum):
    """Supported upstream wire protocols / provider presets."""

    ANTHROPIC = "anthropic"
    OPENAI = "openai"
    GOOGLE = "google"
    CYMATIX_ROUTER = "cymatix_router"
    CUSTOM = "custom"


DEFAULT_PROVIDER_ENDPOINTS: Dict[ProviderKind, str] = {
    ProviderKind.OPENAI: "https://api.openai.com/v1/chat/completions",
    ProviderKind.ANTHROPIC: "https://api.anthropic.com/v1/messages",
    ProviderKind.GOOGLE: "https://generativelanguage.googleapis.com/v1beta",
    ProviderKind.CYMATIX_ROUTER: "",
    ProviderKind.CUSTOM: "",
}


def redact_url(url: str) -> str:
    """Return *url* with credentials and query parameters stripped."""
    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
    except ValueError:
        return "<invalid-url>"
    host = parts.hostname or ""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    netloc = f"{host}:{parts.port}" if parts.port else host
    return urlunsplit((parts.scheme, netloc, parts.path, "", ""))


def _credential_hint(secret: str) -> str:
    """Return a non-reversible hint like '...abcd' without leaking short keys."""
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return "****"
    return f"...{s[-4:]}"


class ConnectorSlot(BaseModel):
    """Configuration for a single benchmark pipeline slot (reducer or responder)."""

    auth_mode: AuthMode = AuthMode.API_KEY
    provider: ProviderKind = ProviderKind.OPENAI
    endpoint_url: str = ""
    model: str = Field(..., min_length=1)
    credential: str = ""
    credential_env: str = ""
    extra_headers: Dict[str, str] = Field(default_factory=dict)
    max_tokens: int = Field(default=512, ge=1, le=16384)
    timeout_s: float = Field(default=45.0, ge=1.0, le=300.0)
    allow_private_network: bool = False

    def effective_endpoint_url(self) -> str:
        explicit = (self.endpoint_url or "").strip()
        if explicit:
            return explicit
        return DEFAULT_PROVIDER_ENDPOINTS.get(self.provider, "")

    def resolve_credential(self) -> str:
        """Resolve the secret from explicit value or environment variable."""
        if self.credential and self.credential.strip():
            return self.credential.strip()
        if self.credential_env and self.credential_env.strip():
            return os.environ.get(self.credential_env.strip(), "").strip()
        return ""

    def redacted_summary(self) -> Dict[str, Any]:
        """Safe, secret-free view for UI status responses, logs, and receipts."""
        resolved = self.resolve_credential()
        return {
            "auth_mode": self.auth_mode.value,
            "provider": self.provider.value,
            "endpoint_url": redact_url(self.effective_endpoint_url()),
            "model": self.model,
            "credential_configured": bool(resolved),
            "credential_hint": _credential_hint(resolved),
            "credential_env": self.credential_env or "",
            "extra_header_keys": sorted(self.extra_headers.keys()),
            "max_tokens": self.max_tokens,
            "timeout_s": self.timeout_s,
            "allow_private_network": self.allow_private_network,
        }


class BenchConfig(BaseModel):
    """Two-slot connector configuration gated behind a valid baseline receipt."""

    reducer_slot: ConnectorSlot
    responder_slot: ConnectorSlot
    verify_before_save: bool = True
    persist_secrets: bool = False

    def redacted_summary(self) -> Dict[str, Any]:
        return {
            "reducer_slot": self.reducer_slot.redacted_summary(),
            "responder_slot": self.responder_slot.redacted_summary(),
            "persist_secrets": self.persist_secrets,
        }


class ConnectorVerifyResult(BaseModel):
    """Structured outcome of a live connector health check."""

    ok: bool
    provider: str
    auth_mode: str
    endpoint_url: str
    model: str
    status_code: Optional[int] = None
    latency_ms: float = 0.0
    routing_headers: Dict[str, str] = Field(default_factory=dict)
    model_echo: Optional[str] = None
    error: Optional[str] = None


class BaselineQueryRecord(BaseModel):
    """Per-query baseline retrieval result (canonical vocabulary)."""

    query_index: int
    query: str
    latency_ms: float
    document_ids: List[str] = Field(default_factory=list)
    estimated_tokens: int = 0
    hit: Optional[bool] = None
    recall_at_k: Optional[float] = None


class BaselineReceipt(BaseModel):
    """Deterministic 1st-pass retrieval receipt with full provenance."""

    run_id: str
    timestamp: int
    engine_sha: Optional[str] = None
    store_path: str
    store_bytes: int
    config_sha256: str
    needle_set_id: str
    queries_total: int
    queries_completed: int
    total_s: float
    p50_ms: float
    p95_ms: float
    recall: Optional[float] = None
    resolved_config: Dict[str, Any] = Field(default_factory=dict)
    per_query: List[BaselineQueryRecord] = Field(default_factory=list)

    def summary(self) -> Dict[str, Any]:
        """Compact view for UI status payloads (omits full per-query list)."""
        return {
            "run_id": self.run_id,
            "timestamp": self.timestamp,
            "engine_sha": self.engine_sha,
            "store_path": self.store_path,
            "store_bytes": self.store_bytes,
            "config_sha256": self.config_sha256,
            "needle_set_id": self.needle_set_id,
            "queries_total": self.queries_total,
            "queries_completed": self.queries_completed,
            "total_s": self.total_s,
            "p50_ms": self.p50_ms,
            "p95_ms": self.p95_ms,
            "recall": self.recall,
        }


class ConnectedReceipt(BaseModel):
    """Full connected benchmark receipt comparing retrieval + reducer + responder."""

    run_id: str
    timestamp: int
    baseline_run_id: str
    engine_sha: Optional[str] = None
    store_path: str
    store_bytes: int
    config_sha256: str
    needle_set_id: str
    queries_total: int
    queries_completed: int
    errors: int = 0
    reducer_fallbacks: int = 0
    circuit_breaker_tripped: bool = False
    total_s: float
    retrieval_p50_ms: float
    reducer_p50_ms: float
    responder_p50_ms: float
    recall_baseline: Optional[float] = None
    recall_reduced: Optional[float] = None
    recall_delta: Optional[float] = None
    total_prompt_tokens: int = 0
    total_completion_tokens: int = 0
    predictions_path: str = ""
    reducer_summary: Dict[str, Any] = Field(default_factory=dict)
    responder_summary: Dict[str, Any] = Field(default_factory=dict)


def _atomic_write_text(path: Path, text: str, *, mode: Optional[int] = None) -> None:
    """Write *text* atomically via a same-directory temp file + os.replace()."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        if mode is not None and os.name != "nt":
            try:
                os.chmod(tmp_path, mode)
            except OSError:
                pass
        os.replace(tmp_path, path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def config_digest(config: Any) -> tuple[Dict[str, Any], str]:
    """Return a JSON-safe config snapshot (minus secrets) and its SHA-256."""
    if is_dataclass(config):
        raw = asdict(config)
    elif hasattr(config, "model_dump"):
        raw = config.model_dump()
    elif isinstance(config, dict):
        raw = dict(config)
    else:
        raw = {}

    # Strip sensitive fields before hashing or persisting in receipts.
    server = raw.get("server")
    if isinstance(server, dict) and "admin_token" in server:
        server = dict(server)
        server["admin_token"] = "<redacted>" if server.get("admin_token") else ""
        raw["server"] = server

    canonical = json.dumps(raw, sort_keys=True, default=str, separators=(",", ":"))
    return raw, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def store_identity(config: Any) -> tuple[str, int]:
    """Return (resolved_store_path, store_bytes) for the configured store."""
    raw_path = ""
    if hasattr(config, "genome") and hasattr(config.genome, "path"):
        raw_path = str(config.genome.path)
    elif isinstance(config, dict):
        raw_path = str(config.get("genome", {}).get("path", ""))
    if not raw_path:
        return ("", 0)
    p = Path(raw_path).resolve()
    try:
        size = p.stat().st_size if p.exists() else 0
    except OSError:
        size = 0
    return (str(p), size)


class BenchStateStore:
    """File-backed receipt store + in-memory (or opt-in 0600) connector config."""

    def __init__(self, state_dir: Optional[Path] = None) -> None:
        self.state_dir = (
            Path(state_dir)
            if state_dir is not None
            else Path.home() / ".cymatix" / "bench"
        )
        self._connectors_mem: Optional[BenchConfig] = None

    @property
    def baseline_path(self) -> Path:
        return self.state_dir / "baseline_receipt.json"

    @property
    def connected_path(self) -> Path:
        return self.state_dir / "connected_receipt.json"

    @property
    def connectors_path(self) -> Path:
        return self.state_dir / "connectors.json"

    @property
    def predictions_path(self) -> Path:
        return self.state_dir / "predictions.jsonl"

    def load_baseline(self) -> Optional[BaselineReceipt]:
        if not self.baseline_path.exists():
            return None
        try:
            data = json.loads(self.baseline_path.read_text(encoding="utf-8"))
            return BaselineReceipt.model_validate(data)
        except Exception:
            return None

    def save_baseline(self, receipt: BaselineReceipt) -> None:
        _atomic_write_text(self.baseline_path, receipt.model_dump_json(indent=2))

    def validate_baseline(self, config: Any) -> tuple[Optional[BaselineReceipt], Optional[str]]:
        """Return (receipt, stale_reason). *stale_reason* is None iff valid & fresh."""
        if not self.baseline_path.exists():
            return (None, "Need baseline to configure")
        receipt = self.load_baseline()
        if receipt is None:
            return (None, "Baseline receipt is corrupt; re-run baseline")
        cur_path, _ = store_identity(config)
        _, cur_cfg_sha = config_digest(config)
        if cur_path and receipt.store_path and receipt.store_path != cur_path:
            return (receipt, "Baseline store differs from active store; re-run baseline")
        if cur_cfg_sha and receipt.config_sha256 and receipt.config_sha256 != cur_cfg_sha:
            return (receipt, "Baseline config differs from active config; re-run baseline")
        return (receipt, None)

    def load_connected(self) -> Optional[ConnectedReceipt]:
        if not self.connected_path.exists():
            return None
        try:
            data = json.loads(self.connected_path.read_text(encoding="utf-8"))
            return ConnectedReceipt.model_validate(data)
        except Exception:
            return None

    def save_connected(self, receipt: ConnectedReceipt) -> None:
        _atomic_write_text(self.connected_path, receipt.model_dump_json(indent=2))

    def load_connectors(self) -> Optional[BenchConfig]:
        if self._connectors_mem is not None:
            return self._connectors_mem.model_copy(deep=True)
        if not self.connectors_path.exists():
            return None
        try:
            data = json.loads(self.connectors_path.read_text(encoding="utf-8"))
            cfg = BenchConfig.model_validate(data)
            self._connectors_mem = cfg
            return cfg.model_copy(deep=True)
        except Exception:
            return None

    def save_connectors(self, cfg: BenchConfig) -> None:
        """Store connectors in memory; optionally persist to 0600 file if opted in."""
        self._connectors_mem = cfg.model_copy(deep=True)
        if cfg.persist_secrets:
            _atomic_write_text(
                self.connectors_path,
                cfg.model_dump_json(indent=2),
                mode=stat.S_IRUSR | stat.S_IWUSR,
            )
        else:
            # Persist non-secret metadata only so secrets remain ephemeral in memory.
            sanitized = cfg.model_copy(deep=True)
            sanitized.reducer_slot.credential = ""
            sanitized.reducer_slot.extra_headers = {}
            sanitized.responder_slot.credential = ""
            sanitized.responder_slot.extra_headers = {}
            _atomic_write_text(
                self.connectors_path,
                sanitized.model_dump_json(indent=2),
                mode=stat.S_IRUSR | stat.S_IWUSR,
            )
