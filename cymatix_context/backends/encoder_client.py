"""Remote cross-encoder rerank transport — stdlib-only HTTP client.

The cross-encoder rerank seam (#341, ``rerank_backend._remote_scores``) can
score pairs on a separate server, such as ``native/rerank-daemon`` (#602),
that speaks ``GET /ready`` and ``POST /encode/rerank``. This client is all
that is left of the Fork 1 encoder-daemon transport: the Python daemon and
its dense, SPLADE and SEMA routes were removed in #593 (last tree with them:
tag ``tombstone/encoders-v0.13.1``).

This module owns three concerns:

1. URL resolution — ``active_url()`` resolves env ``CYMATIX_ENCODER_URL``
   (truthy, stripped; empty counts as unset) over the module-level
   ``configure()`` slot (set by the manager from
   ``cfg.encoder_daemon.url``) over ``""`` (off).
2. Transport — ``EncoderClient`` is a stdlib-``urllib`` HTTP client for
   ``/encode/rerank`` (one query + N document texts in, N scores out) and
   ``/ready``. Every request carries an explicit ``timeout=``; JSON decode
   errors and transport failures raise ``EncoderClientError``.
3. Circuit breaker and readiness gate — a process-lifetime breaker
   (``record_failure`` / ``record_success`` / ``should_attempt``) and a
   one-shot ``/ready`` probe, so an outage produces one warning per process
   and rerank falls back to in-process scoring instead of failing queries.
   ``reset_for_test()`` clears the URL slot, gate and breaker.

Stdlib-only at import, so the rerank seam can run remotely on a host with
no torch or transformers installed.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional

log = logging.getLogger("cymatix.encoder_client")


class EncoderClientError(Exception):
    """Raised on transport failure or an unparsable/malformed daemon response."""


# ── Env-tunable knob constants — read at call time, never at import ──
#
# All four knobs are read fresh on every call (never cached at import) so a
# test's monkeypatch.setenv takes effect immediately and a long-lived daemon
# process can have its cooldown/timeout tuned without a restart.

_TIMEOUT_ENV = "CYMATIX_ENCODER_TIMEOUT_S"
_TIMEOUT_DEFAULT = 10.0

_READY_TIMEOUT_ENV = "CYMATIX_ENCODER_READY_TIMEOUT_S"
_READY_TIMEOUT_DEFAULT = 15.0

_RETRY_COOLDOWN_ENV = "CYMATIX_ENCODER_RETRY_COOLDOWN_S"
_RETRY_COOLDOWN_DEFAULT = 30.0

_PER_ITEM_TIMEOUT_ENV = "CYMATIX_ENCODER_PER_ITEM_TIMEOUT_S"
_PER_ITEM_TIMEOUT_DEFAULT = 0.25


def _env_float(name: str, default: float) -> float:
    """Read an env-tunable float knob; malformed/unset values fall back to default."""
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        log.warning("%s=%r is not a float; using default %s", name, raw, default)
        return default


def default_timeout_s() -> float:
    """CYMATIX_ENCODER_TIMEOUT_S — per-request transport timeout (default 10.0)."""
    return _env_float(_TIMEOUT_ENV, _TIMEOUT_DEFAULT)


def ready_timeout_s() -> float:
    """CYMATIX_ENCODER_READY_TIMEOUT_S — wait_ready budget (default 15.0)."""
    return _env_float(_READY_TIMEOUT_ENV, _READY_TIMEOUT_DEFAULT)


def retry_cooldown_s() -> float:
    """CYMATIX_ENCODER_RETRY_COOLDOWN_S — circuit-breaker reopen delay (default 30.0)."""
    return _env_float(_RETRY_COOLDOWN_ENV, _RETRY_COOLDOWN_DEFAULT)


def per_item_timeout_s() -> float:
    """CYMATIX_ENCODER_PER_ITEM_TIMEOUT_S — added per batch item (default 0.25)."""
    return _env_float(_PER_ITEM_TIMEOUT_ENV, _PER_ITEM_TIMEOUT_DEFAULT)


def batch_timeout_s(n: int) -> float:
    """Per-request timeout for a whole-batch POST of *n* texts (Finding 1).

    ``default_timeout_s() + n * per_item_timeout_s()``. A large batch sent
    under the flat 10s default times out client-side, which sends the whole
    batch back in-process and opens the circuit. ``rerank_backend.score_pairs``
    uses this for its POST, which carries all N pairs.
    """
    return default_timeout_s() + n * per_item_timeout_s()


# ── URL resolution slot ────────────────────────────────────────────

_configured_url: str = ""


def configure(url: str) -> None:
    """Set the manager-provided URL slot (from cfg.encoder_daemon.url).

    Task 3 wires the caller: CymatixContextManager.__init__ calls this once
    at construction with ``config.encoder_daemon.url``. Stripped so a
    whitespace-only value (e.g. from a misconfigured env/toml round-trip)
    is normalized to "" here too — active_url()'s truthiness check on the
    configured slot must see "" for the "off" case, not a truthy
    whitespace string that would flip the daemon on unintentionally.
    """
    global _configured_url
    _configured_url = (url or "").strip()


def configured_url() -> str:
    """The URL last passed to configure(), or "" if never configured."""
    return _configured_url


def active_url() -> str:
    """Resolve the effective daemon URL: env > configured slot > "" (off).

    Truthiness check mirrors the config-layer CYMATIX_SERVER_UPSTREAM
    convention: an empty or whitespace-only CYMATIX_ENCODER_URL counts as
    unset, not an override to "". The env value is stripped here; the
    configured slot is already stripped by configure().
    """
    env_url = os.environ.get("CYMATIX_ENCODER_URL", "").strip()
    if env_url:
        return env_url
    return _configured_url


# ── Circuit breaker (process-lifetime, one warning on first open) ────


class _Circuit:
    """Process-lifetime circuit breaker with a warn-once-per-open policy."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open_until: float = 0.0
        self._warned: bool = False

    def should_attempt(self) -> bool:
        with self._lock:
            return time.monotonic() >= self._open_until

    def record_failure(self) -> None:
        cooldown = retry_cooldown_s()
        with self._lock:
            self._open_until = time.monotonic() + cooldown
            warn = not self._warned
            self._warned = True
        if warn:
            log.warning(
                "encoder daemon unreachable — falling back to in-process "
                "encoding (retrying every %.0fs)",
                cooldown,
            )

    def record_success(self) -> None:
        with self._lock:
            self._open_until = 0.0

    def reset(self) -> None:
        with self._lock:
            self._open_until = 0.0
            self._warned = False


_circuit = _Circuit()


def should_attempt() -> bool:
    """True iff the circuit is closed (or the cooldown has elapsed)."""
    return _circuit.should_attempt()


def record_failure() -> None:
    """Open the circuit for retry_cooldown_s(); warn once per process."""
    _circuit.record_failure()


def record_success() -> None:
    """Close the circuit immediately."""
    _circuit.record_success()


# ── one-shot readiness gate ─────────────────────────────────────────
#
# Process-wide: the first rerank call polls ``/ready`` once, so a server that
# is still loading its model opens the circuit once instead of every query
# hammering it.

_ready_probed: bool = False
_ready_result: Optional[bool] = None
_ready_gate_lock = threading.Lock()


def ready_gate(client: "EncoderClient") -> bool:
    """Poll ``GET /ready`` once per process; every seam calls this first.

    The first caller pays the ``CYMATIX_ENCODER_READY_TIMEOUT_S`` budget and
    records a failure if the daemon is not ready, which opens the circuit for
    the cooldown. Threads that lose the lock race read that same outcome —
    never a hardcoded True, or a loser would fire a live RPC at a daemon the
    winner just confirmed cold, which is precisely what this gate exists to
    prevent.

    A not-ready outcome is "spent", not a permanent verdict: retry timing
    belongs to the circuit breaker, so the final answer for a failed probe is
    ``should_attempt()`` — False for the race losers (the winner just opened
    the circuit) and True once the cooldown has elapsed, which lets the retry
    go straight to the RPC with no second readiness poll. That is what keeps
    a slow-starting daemon from disabling remote encoding for the process
    lifetime.
    """
    global _ready_probed, _ready_result
    if _ready_probed and _ready_result:
        return True
    probed_now = False
    with _ready_gate_lock:
        if not _ready_probed:
            _ready_result = client.wait_ready(budget_s=ready_timeout_s())
            _ready_probed = True
            probed_now = True
        ok = bool(_ready_result)
    if probed_now and not ok:
        # Exactly one failure recorded per process for a cold daemon: later
        # callers must not keep pushing the cooldown window forward.
        record_failure()
    if ok:
        return True
    return should_attempt()


def ready_probed() -> bool:
    """Whether the one-shot readiness gate has already run in this process."""
    return _ready_probed


def reset_for_test() -> None:
    """Clear the URL slot, readiness gate, and circuit state."""
    global _configured_url, _ready_probed, _ready_result
    _configured_url = ""
    _ready_probed = False
    _ready_result = None
    _circuit.reset()


# ── Transport ──────────────────────────────────────────────────────


class EncoderClient:
    """stdlib-urllib client for one rerank server base URL.

    Never imports torch/transformers; every request carries an explicit
    timeout. Transport failures and malformed/missing-key responses both
    raise ``EncoderClientError``; ``rerank_backend._remote_scores`` catches it
    and scores in process.
    """

    def __init__(self, url: str, timeout_s: float = 10.0) -> None:
        self.url = url.rstrip("/")
        self.timeout_s = timeout_s

    # -- POST endpoints -------------------------------------------------

    def encode_rerank(
        self, query: str, texts: List[str], timeout_s: Optional[float] = None,
    ) -> List[float]:
        """POST /encode/rerank {query, texts} -> scores.

        ``timeout_s`` overrides this client's constructor-time timeout for
        this one request — the caller passes ``batch_timeout_s(len(texts))``
        (Finding 1); omitted, it falls back to ``self.timeout_s``.
        """
        resp = self._post_json(
            "/encode/rerank", {"query": query, "texts": texts}, timeout_s=timeout_s,
        )
        return self._require(resp, "scores", "/encode/rerank")

    # -- readiness --------------------------------------------------------

    def is_ready(self, timeout_s: Optional[float] = None) -> bool:
        """GET /ready — 200 -> True; 503 or connection failure -> False.

        Never raises: readiness is a routine poll, not an error condition,
        so failures degrade to False rather than EncoderClientError.
        """
        t = self.timeout_s if timeout_s is None else timeout_s
        req = urllib.request.Request(f"{self.url}/ready", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=t) as resp:
                return resp.status == 200
        except urllib.error.HTTPError as exc:
            log.debug("encoder daemon /ready returned HTTP %s", exc.code)
            return False
        except Exception as exc:
            log.debug("encoder daemon /ready unreachable: %s", exc)
            return False

    def wait_ready(self, budget_s: float, poll_s: float = 0.5) -> bool:
        """Poll GET /ready until ready or *budget_s* elapses (no over-run)."""
        deadline = time.monotonic() + budget_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if self.is_ready(timeout_s=min(self.timeout_s, remaining)):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            time.sleep(min(poll_s, remaining))

    # -- internals --------------------------------------------------------

    def _post_json(
        self, path: str, payload: Dict[str, Any], timeout_s: Optional[float] = None,
    ) -> Dict[str, Any]:
        url = f"{self.url}{path}"
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        t = self.timeout_s if timeout_s is None else timeout_s
        try:
            with urllib.request.urlopen(req, timeout=t) as resp:
                raw = resp.read()
        except Exception as exc:
            raise EncoderClientError(f"POST {path} failed: {exc}") from exc
        try:
            parsed = json.loads(raw)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise EncoderClientError(f"POST {path}: invalid JSON response: {exc}") from exc
        if not isinstance(parsed, dict):
            raise EncoderClientError(
                f"POST {path}: expected a JSON object, got {type(parsed).__name__}"
            )
        return parsed

    @staticmethod
    def _require(resp: Dict[str, Any], key: str, path: str) -> Any:
        try:
            return resp[key]
        except KeyError as exc:
            raise EncoderClientError(f"{path} response missing {key!r}: {resp!r}") from exc
