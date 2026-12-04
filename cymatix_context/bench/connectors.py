"""SSRF-safe async connector client for benchmark Slot A (reducer) & Slot B (responder).

Supports:
- OpenAI-compatible chat completions (OpenAI, Paid Mobile Router, custom endpoints)
- Anthropic Messages API (API key or subscription OAuth bearer)
- Google Gemini generateContent API (using x-goog-api-key header, never query params)

Security invariants:
- ``follow_redirects=False`` on all outbound HTTP clients (prevents redirect SSRF
  and Authorization header leakage).
- ``https://`` required by default; ``http://`` permitted only for explicit loopback
  hosts (``127.0.0.1``, ``localhost``, ``::1``).
- DNS resolution blocks link-local (``169.254.0.0/16``, ``fe80::/10``), multicast,
  and unspecified addresses; non-loopback private/RFC1918 networks require explicit
  ``allow_private_network=True`` on the slot.
- Response bodies on ``verify_connector`` are capped at 64 KB and never echoed raw.
- Only an explicit allowlist of routing/rate-limit response headers is captured.
"""

from __future__ import annotations

import ipaddress
import json
import re
import socket
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import httpx

from .models import (
    AuthMode,
    ConnectorSlot,
    ConnectorVerifyResult,
    ProviderKind,
    redact_url,
)

_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_VERIFY_MAX_BYTES = 64 * 1024
_SAFE_HEADER_EXACT = frozenset({
    "x-request-id",
    "request-id",
    "retry-after",
    "cf-ray",
    "openai-processing-ms",
    "openai-version",
    "x-ratelimit-limit-requests",
    "x-ratelimit-remaining-requests",
    "x-ratelimit-reset-requests",
    "x-ratelimit-limit-tokens",
    "x-ratelimit-remaining-tokens",
    "x-ratelimit-reset-tokens",
})
_SAFE_HEADER_PREFIXES = (
    "x-router-",
    "x-cymatix-",
    "x-ratelimit-",
    "anthropic-ratelimit-",
)


class ConnectorError(RuntimeError):
    """Structured upstream connector failure (never contains raw credentials)."""

    def __init__(
        self,
        message: str,
        *,
        status_code: Optional[int] = None,
        routing_headers: Optional[Dict[str, str]] = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.routing_headers = routing_headers or {}


def extract_safe_headers(headers: Any) -> Dict[str, str]:
    """Capture only allowlisted routing / rate-limit response headers."""
    out: Dict[str, str] = {}
    if not headers:
        return out
    items = headers.items() if hasattr(headers, "items") else []
    for k, v in items:
        lk = str(k).lower().strip()
        if lk in _SAFE_HEADER_EXACT or any(lk.startswith(p) for p in _SAFE_HEADER_PREFIXES):
            out[lk] = str(v)[:256]
    return out


def _check_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address, *, allow_private: bool) -> None:
    if addr.is_link_local or addr.is_multicast or addr.is_unspecified or addr.is_reserved:
        raise ConnectorError(f"Blocked destination IP range: {addr}")
    if addr.is_private and not addr.is_loopback and not allow_private:
        raise ConnectorError(
            f"Private network destination blocked ({addr}); enable allow_private_network to permit"
        )


def validate_connector_url(url: str, *, allow_private: bool = False) -> str:
    """Validate scheme, host, and resolved IP ranges against SSRF."""
    raw = (url or "").strip()
    if not raw:
        raise ConnectorError("Endpoint URL is required for this provider")
    parts = urlsplit(raw)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ConnectorError("Endpoint URL must include a hostname")

    is_loopback_name = host in _LOOPBACK_HOSTS
    if scheme == "https":
        pass
    elif scheme == "http":
        if not is_loopback_name:
            raise ConnectorError("Only https:// endpoints are allowed (http:// is loopback-only)")
    else:
        raise ConnectorError(f"Unsupported URL scheme: {scheme!r}")

    # Direct IP literal check first.
    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        ip_obj = None

    if ip_obj is not None:
        _check_ip(ip_obj, allow_private=allow_private)
        return raw

    if is_loopback_name:
        return raw

    # Resolve hostname and verify every returned address.
    try:
        infos = socket.getaddrinfo(host, parts.port or (443 if scheme == "https" else 80), type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ConnectorError(f"DNS resolution failed for {host}: {exc}") from exc

    if not infos:
        raise ConnectorError(f"DNS returned no addresses for {host}")

    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        try:
            resolved = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        _check_ip(resolved, allow_private=allow_private)

    return raw


@dataclass
class CompletionResult:
    """Normalized response from a connector chat/completion call."""

    text: str
    status_code: int
    latency_ms: float
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model_echo: Optional[str] = None
    routing_headers: Dict[str, str] = field(default_factory=dict)


@dataclass
class ReduceResult:
    """Outcome of Slot A packet filtering / final ranking."""

    items: List[Dict[str, Any]]
    latency_ms: float
    status_code: int
    prompt_tokens: int = 0
    completion_tokens: int = 0
    routing_headers: Dict[str, str] = field(default_factory=dict)
    reducer_fallback: bool = False
    fallback_reason: Optional[str] = None


def _build_request(
    slot: ConnectorSlot,
    *,
    system_prompt: str,
    user_prompt: str,
    max_tokens: Optional[int] = None,
) -> Tuple[str, Dict[str, str], Dict[str, Any]]:
    """Build (url, headers, json_body) for the slot's provider protocol."""
    url = validate_connector_url(
        slot.effective_endpoint_url(),
        allow_private=slot.allow_private_network,
    )
    cred = slot.resolve_credential()
    tok_cap = min(max_tokens or slot.max_tokens, slot.max_tokens)

    # Start from slot extra headers (caller-supplied routing headers), then apply
    # canonical protocol headers so auth/content-type cannot be accidentally clobbered.
    headers: Dict[str, str] = {
        str(k).strip(): str(v).strip()
        for k, v in (slot.extra_headers or {}).items()
        if str(k).strip()
    }
    headers["Content-Type"] = "application/json"

    if slot.provider == ProviderKind.ANTHROPIC:
        if cred:
            if slot.auth_mode == AuthMode.SUBSCRIPTION_OAUTH:
                headers["Authorization"] = f"Bearer {cred}"
            else:
                headers["x-api-key"] = cred
        headers.setdefault("anthropic-version", "2023-06-01")
        body: Dict[str, Any] = {
            "model": slot.model,
            "max_tokens": tok_cap,
            "system": system_prompt,
            "messages": [{"role": "user", "content": user_prompt}],
        }
        return (url, headers, body)

    if slot.provider == ProviderKind.GOOGLE:
        # Build generateContent URL if caller passed base URL, and pass key via header.
        if ":generateContent" not in url:
            base = url.rstrip("/")
            url = f"{base}/models/{slot.model}:generateContent"
        if cred:
            if slot.auth_mode == AuthMode.SUBSCRIPTION_OAUTH:
                headers["Authorization"] = f"Bearer {cred}"
            else:
                headers["x-goog-api-key"] = cred
        body = {
            "systemInstruction": {"parts": [{"text": system_prompt}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"maxOutputTokens": tok_cap, "temperature": 0.0},
        }
        return (url, headers, body)

    # Default: OpenAI-compatible (/v1/chat/completions) — covers OPENAI, CYMATIX_ROUTER, CUSTOM, MOBILE_ROUTER.
    if cred:
        headers["Authorization"] = f"Bearer {cred}"
    body = {
        "model": slot.model,
        "max_tokens": tok_cap,
        "temperature": 0.0,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    }
    return (url, headers, body)


def _parse_response(provider: ProviderKind, payload: Dict[str, Any]) -> Tuple[str, int, int, Optional[str]]:
    """Extract (text, prompt_tokens, completion_tokens, model_echo) from provider JSON."""
    if provider == ProviderKind.ANTHROPIC:
        blocks = payload.get("content") or []
        parts = [
            str(b.get("text", ""))
            for b in blocks
            if isinstance(b, dict) and b.get("type") == "text"
        ]
        usage = payload.get("usage") or {}
        return (
            "".join(parts).strip(),
            int(usage.get("input_tokens") or 0),
            int(usage.get("output_tokens") or 0),
            payload.get("model"),
        )

    if provider == ProviderKind.GOOGLE:
        cands = payload.get("candidates") or []
        text = ""
        if cands and isinstance(cands[0], dict):
            content = cands[0].get("content") or {}
            parts = content.get("parts") or []
            text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
        usage = payload.get("usageMetadata") or {}
        return (
            text,
            int(usage.get("promptTokenCount") or 0),
            int(usage.get("candidatesTokenCount") or 0),
            payload.get("modelVersion"),
        )

    # OpenAI-compatible
    choices = payload.get("choices") or []
    text = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message") or {}
        text = str(msg.get("content") or "").strip()
    usage = payload.get("usage") or {}
    return (
        text,
        int(usage.get("prompt_tokens") or 0),
        int(usage.get("completion_tokens") or 0),
        payload.get("model"),
    )


class ConnectorClient:
    """Pooled async HTTP client for verifying and invoking Slot A / Slot B."""

    def __init__(self, *, client: Optional[httpx.AsyncClient] = None) -> None:
        self._external_client = client
        self._owned_client: Optional[httpx.AsyncClient] = None

    def _client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(connect=5.0, read=45.0, write=15.0, pool=5.0),
            )
        return self._owned_client

    async def aclose(self) -> None:
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None

    async def complete(
        self,
        slot: ConnectorSlot,
        *,
        system_prompt: str,
        user_prompt: str,
        max_tokens: Optional[int] = None,
        timeout_s: Optional[float] = None,
        max_response_bytes: Optional[int] = None,
    ) -> CompletionResult:
        url, headers, body = _build_request(
            slot,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            max_tokens=max_tokens,
        )
        req_timeout = httpx.Timeout(
            connect=5.0,
            read=timeout_s if timeout_s is not None else slot.timeout_s,
            write=15.0,
            pool=5.0,
        )
        t0 = time.perf_counter()
        try:
            resp = await self._client().post(url, headers=headers, json=body, timeout=req_timeout)
        except httpx.HTTPError as exc:
            raise ConnectorError(f"Request failed: {exc.__class__.__name__}: {exc}") from exc
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        safe_headers = extract_safe_headers(resp.headers)

        if 300 <= resp.status_code < 400:
            raise ConnectorError(
                f"Upstream redirect blocked (HTTP {resp.status_code})",
                status_code=resp.status_code,
                routing_headers=safe_headers,
            )

        raw_bytes = resp.content
        if max_response_bytes is not None and len(raw_bytes) > max_response_bytes:
            raw_bytes = raw_bytes[:max_response_bytes]

        if resp.status_code >= 400:
            err_msg = f"Upstream HTTP {resp.status_code}"
            try:
                err_json = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                if isinstance(err_json, dict):
                    err_obj = err_json.get("error")
                    if isinstance(err_obj, dict) and err_obj.get("message"):
                        err_msg = f"HTTP {resp.status_code}: {str(err_obj['message'])[:200]}"
                    elif isinstance(err_obj, str):
                        err_msg = f"HTTP {resp.status_code}: {err_obj[:200]}"
                    elif err_json.get("detail"):
                        err_msg = f"HTTP {resp.status_code}: {str(err_json['detail'])[:200]}"
            except Exception:
                pass
            raise ConnectorError(
                err_msg,
                status_code=resp.status_code,
                routing_headers=safe_headers,
            )

        try:
            payload = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            raise ConnectorError(
                f"Upstream returned non-JSON body (HTTP {resp.status_code})",
                status_code=resp.status_code,
                routing_headers=safe_headers,
            ) from exc

        text, p_tok, c_tok, model_echo = _parse_response(slot.provider, payload)
        return CompletionResult(
            text=text,
            status_code=resp.status_code,
            latency_ms=latency_ms,
            prompt_tokens=p_tok,
            completion_tokens=c_tok,
            model_echo=model_echo,
            routing_headers=safe_headers,
        )

    async def verify_connector(self, slot: ConnectorSlot) -> ConnectorVerifyResult:
        """Run a minimal live health check against *slot*."""
        redacted_ep = redact_url(slot.effective_endpoint_url())
        t0 = time.perf_counter()
        try:
            res = await self.complete(
                slot,
                system_prompt="Reply with OK.",
                user_prompt="ping",
                max_tokens=8,
                timeout_s=min(slot.timeout_s, 15.0),
                max_response_bytes=_VERIFY_MAX_BYTES,
            )
            return ConnectorVerifyResult(
                ok=True,
                provider=slot.provider.value,
                auth_mode=slot.auth_mode.value,
                endpoint_url=redacted_ep,
                model=slot.model,
                status_code=res.status_code,
                latency_ms=res.latency_ms,
                routing_headers=res.routing_headers,
                model_echo=res.model_echo,
            )
        except ConnectorError as exc:
            return ConnectorVerifyResult(
                ok=False,
                provider=slot.provider.value,
                auth_mode=slot.auth_mode.value,
                endpoint_url=redacted_ep,
                model=slot.model,
                status_code=exc.status_code,
                latency_ms=round((time.perf_counter() - t0) * 1000.0, 2),
                routing_headers=exc.routing_headers,
                error=str(exc),
            )

    async def reduce_packet(
        self,
        slot: ConnectorSlot,
        query: str,
        items: List[Dict[str, Any]],
        *,
        top_k: int = 8,
    ) -> ReduceResult:
        """Slot A: filter and rerank retrieved packet items, with strict ID validation."""
        if not items:
            return ReduceResult(items=[], latency_ms=0.0, status_code=200)

        candidate_map = {str(it["document_id"]): it for it in items if it.get("document_id")}
        compact_items = [
            {
                "document_id": str(it["document_id"]),
                "source": str(it.get("source") or ""),
                "snippet": str(it.get("content") or "")[:600],
            }
            for it in items
            if it.get("document_id")
        ]
        system_prompt = (
            "You are a packet filter and final ranker reducer. "
            "Given a user query and candidate retrieved chunks, return ONLY a JSON object "
            'of the form {"selected_ids": ["doc_id_1", ...]} ordered from most relevant '
            f"to least relevant (at most {top_k} IDs). Only use document_id values from the candidates."
        )
        user_prompt = json.dumps({"query": query, "candidates": compact_items}, ensure_ascii=False)
        res = await self.complete(slot, system_prompt=system_prompt, user_prompt=user_prompt)

        selected_ids = _parse_selected_ids(res.text)
        if selected_ids is None:
            return ReduceResult(
                items=items[:top_k],
                latency_ms=res.latency_ms,
                status_code=res.status_code,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                routing_headers=res.routing_headers,
                reducer_fallback=True,
                fallback_reason="invalid_json_output",
            )

        valid_items: List[Dict[str, Any]] = []
        seen: set[str] = set()
        for did in selected_ids:
            if did in candidate_map and did not in seen:
                seen.add(did)
                valid_items.append(candidate_map[did])
            if len(valid_items) >= top_k:
                break

        if not valid_items and selected_ids:
            return ReduceResult(
                items=items[:top_k],
                latency_ms=res.latency_ms,
                status_code=res.status_code,
                prompt_tokens=res.prompt_tokens,
                completion_tokens=res.completion_tokens,
                routing_headers=res.routing_headers,
                reducer_fallback=True,
                fallback_reason="hallucinated_document_ids",
            )

        return ReduceResult(
            items=valid_items,
            latency_ms=res.latency_ms,
            status_code=res.status_code,
            prompt_tokens=res.prompt_tokens,
            completion_tokens=res.completion_tokens,
            routing_headers=res.routing_headers,
            reducer_fallback=False,
        )

    async def answer_question(
        self,
        slot: ConnectorSlot,
        query: str,
        items: List[Dict[str, Any]],
    ) -> CompletionResult:
        """Slot B: answer the benchmark question grounded in the reduced packet."""
        context_blocks = []
        for idx, it in enumerate(items, 1):
            src = it.get("source") or it.get("document_id") or f"doc-{idx}"
            text = str(it.get("content") or "")[:2000]
            context_blocks.append(f"[{idx}] ({src})\n{text}")
        context_str = "\n\n".join(context_blocks) if context_blocks else "(no retrieved context)"
        system_prompt = (
            "You are an enterprise RAG answering agent. Answer the user's question concisely "
            "and accurately using ONLY the provided evidence chunks. If the evidence does not "
            "contain the answer, state that clearly."
        )
        user_prompt = f"Evidence:\n{context_str}\n\nQuestion: {query}"
        return await self.complete(slot, system_prompt=system_prompt, user_prompt=user_prompt)


def _parse_selected_ids(text: str) -> Optional[List[str]]:
    """Parse {"selected_ids": [...]} or bare JSON array from model text."""
    raw = (text or "").strip()
    if not raw:
        return None
    # Strip optional markdown code fences.
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", raw)
    if fence:
        raw = fence.group(1).strip()
    try:
        parsed = json.loads(raw)
    except Exception:
        return None
    if isinstance(parsed, dict) and isinstance(parsed.get("selected_ids"), list):
        return [str(x) for x in parsed["selected_ids"]]
    if isinstance(parsed, list):
        return [str(x) for x in parsed]
    return None
