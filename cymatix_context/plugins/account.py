"""Optional Cymatix account sign-in for the launcher's Plugins page.

A device flow: the launcher asks the account service for a short user code
and a verify URL, the user approves in their browser, and the launcher polls
until it gets a token. The token is kept only in the OS keyring (service
``cymatix``, key ``account-token``), never in cymatix.toml or the logs. The
poll token stays inside the launcher and is never sent to the page.

Core works fully without signing in; this module only gates downloads of
add-ons that need an account.
"""
from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass
from typing import Optional, Protocol
from urllib.parse import urlparse

import httpx

log = logging.getLogger(__name__)

KEYRING_SERVICE = "cymatix"
TOKEN_KEY = "account-token"
EMAIL_KEY = "account-email"
CLIENT_NAME = "Cymatix desktop"

REQUEST_TIMEOUT_S = 15.0

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")
_KEYRING_HELP = (
    "No usable OS keyring was found, so you cannot sign in. Cymatix keeps the "
    "account token only in the OS keyring. On Linux install and unlock a Secret "
    "Service backend (for example gnome-keyring or KeePassXC)."
)


class AccountError(Exception):
    """A sign-in step failed; ``str(exc)`` is safe to show the user."""


class KeyringUnavailable(AccountError):
    pass


def validate_account_base(url: object) -> str:
    """Return ``url`` without a trailing slash, or raise ValueError.

    https only, except plain http to a loopback host for local development.
    No user info, query or fragment; a path is not allowed either.
    """
    if not isinstance(url, str) or not url:
        raise ValueError("account_base must be a non-empty URL")
    try:
        p = urlparse(url)
        host = p.hostname
        userinfo = p.username is not None or p.password is not None
    except ValueError as exc:
        raise ValueError(f"account_base is not a valid URL: {exc}") from None
    if not host or userinfo or "@" in p.netloc:
        raise ValueError("account_base must name a host and carry no user info")
    if p.query or p.fragment or p.params or p.path not in ("", "/"):
        raise ValueError("account_base must be a bare origin such as https://cymatix.tech")
    if p.scheme == "https" or (p.scheme == "http" and host in _LOCAL_HOSTS):
        return url.rstrip("/")
    raise ValueError("account_base must use https (plain http only to localhost)")


def _validate_verify_url(url: object, base: str) -> str:
    """The verify URL is opened in the user's browser: pin it to ``base``."""
    bad = AccountError("the account service returned an untrusted sign-in URL")
    if not isinstance(url, str) or not url or "\\" in url:
        raise bad
    if any(ord(c) < 0x20 or 0x7F <= ord(c) <= 0x9F or c.isspace() for c in url):
        raise bad
    try:
        p = urlparse(url)
        b = urlparse(base)
        userinfo = p.username is not None or p.password is not None
    except ValueError:
        raise bad from None
    if userinfo or "@" in p.netloc or not p.netloc:
        raise bad
    if p.netloc.lower() != b.netloc.lower() or p.scheme != b.scheme:
        raise bad
    return url


# ── token storage ────────────────────────────────────────────────────


class TokenStore(Protocol):
    def get(self, key: str) -> Optional[str]: ...
    def set(self, key: str, value: str) -> None: ...
    def delete(self, key: str) -> None: ...
    def check(self) -> None: ...


class KeyringTokenStore:
    """The OS keyring, imported lazily (``keyring`` is an optional dependency).

    Insecure backends (fail, null, keyrings.alt plaintext) are refused.
    """

    def _keyring(self):
        try:
            import keyring
            import keyring.errors  # noqa: F401
        except ImportError as exc:
            raise KeyringUnavailable(_KEYRING_HELP + " (the keyring package is not installed)") from exc
        if keyring is None:
            raise KeyringUnavailable(_KEYRING_HELP + " (the keyring package is not installed)")
        return keyring

    def _errors(self, kr):
        errs = getattr(kr, "errors", None)
        names = ("KeyringError", "NoKeyringError")
        return tuple(getattr(errs, n) for n in names if errs is not None and hasattr(errs, n)) or (Exception,)

    def check(self) -> None:
        kr = self._keyring()
        try:
            backend = kr.get_keyring()
            chained = getattr(backend, "backends", None)
            first = list(chained)[0] if chained else backend
            mod = type(first).__module__
            if mod.startswith("keyrings.alt") or mod.endswith((".fail", ".null")):
                raise KeyringUnavailable(_KEYRING_HELP)
            if getattr(first, "priority", 1) <= 0:
                raise KeyringUnavailable(_KEYRING_HELP)
        except KeyringUnavailable:
            raise
        except Exception as exc:  # noqa: BLE001 - backend probing raises anything
            raise KeyringUnavailable(f"{_KEYRING_HELP} ({type(exc).__name__})") from exc

    def get(self, key: str) -> Optional[str]:
        kr = self._keyring()
        try:
            return kr.get_password(KEYRING_SERVICE, key)
        except self._errors(kr) as exc:
            raise KeyringUnavailable(f"{_KEYRING_HELP} ({type(exc).__name__})") from exc

    def set(self, key: str, value: str) -> None:
        kr = self._keyring()
        self.check()
        try:
            kr.set_password(KEYRING_SERVICE, key, value)
        except self._errors(kr) as exc:
            raise KeyringUnavailable(f"{_KEYRING_HELP} ({type(exc).__name__})") from exc

    def delete(self, key: str) -> None:
        kr = self._keyring()
        missing = getattr(getattr(kr, "errors", None), "PasswordDeleteError", None)
        try:
            kr.delete_password(KEYRING_SERVICE, key)
        except Exception as exc:  # noqa: BLE001 - classified below
            if missing is not None and isinstance(exc, missing):
                return  # nothing stored: already signed out
            if isinstance(exc, self._errors(kr)):
                raise KeyringUnavailable(f"{_KEYRING_HELP} ({type(exc).__name__})") from exc
            raise


# ── the account service ──────────────────────────────────────────────


@dataclass
class _Pending:
    user_code: str
    verify_url: str
    poll_token: str
    deadline: float
    interval: float
    last_poll: float = 0.0


class AccountService:
    """Sign-in state for one launcher process."""

    def __init__(
        self,
        base: str,
        store: TokenStore,
        *,
        client: Optional[httpx.Client] = None,
        client_name: str = CLIENT_NAME,
        clock=time.monotonic,
    ):
        self.base = base
        self.store = store
        self._client = client
        self.client_name = client_name
        self._clock = clock
        self._lock = threading.Lock()
        self._pending: Optional[_Pending] = None

    def _http(self) -> httpx.Client:
        if self._client is None:
            self._client = httpx.Client(timeout=REQUEST_TIMEOUT_S)
        return self._client

    def _post(self, path: str, body: Optional[dict] = None, token: Optional[str] = None) -> httpx.Response:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            return self._http().post(f"{self.base}{path}", json=body or {}, headers=headers,
                                     timeout=REQUEST_TIMEOUT_S)
        except httpx.HTTPError as exc:
            raise AccountError(
                f"could not reach the Cymatix account service ({type(exc).__name__})"
            ) from None

    # -- reads ------------------------------------------------------------

    def token(self) -> Optional[str]:
        """The stored token, or None when signed out or the keyring is unusable."""
        try:
            return self.store.get(TOKEN_KEY) or None
        except AccountError:
            return None

    def status(self) -> dict:
        keyring_ok, keyring_error = True, None
        email = None
        signed_in = False
        try:
            signed_in = bool(self.store.get(TOKEN_KEY))
            email = self.store.get(EMAIL_KEY) if signed_in else None
        except AccountError as exc:
            keyring_ok, keyring_error = False, str(exc)
        with self._lock:
            self._expire_locked()
            pending = None
            if self._pending is not None:
                pending = {
                    "userCode": self._pending.user_code,
                    "verifyUrl": self._pending.verify_url,
                    "expiresIn": max(0, int(self._pending.deadline - self._clock())),
                }
        return {
            "signed_in": signed_in,
            "email": email,
            "keyring": keyring_ok,
            "keyring_error": keyring_error,
            "pending": pending,
        }

    def _expire_locked(self) -> None:
        if self._pending is not None and self._clock() >= self._pending.deadline:
            self._pending = None

    # -- device flow ------------------------------------------------------

    def start_signin(self) -> dict:
        self.store.check()  # no keyring, no sign-in: fail before calling out
        resp = self._post("/api/app/signin/start", {"clientName": self.client_name})
        if resp.status_code not in (200, 201):
            raise AccountError(f"sign-in could not start (HTTP {resp.status_code})")
        try:
            d = resp.json()
            user_code = str(d["userCode"])
            verify_url = d["verifyUrl"]
            poll_token = str(d["pollToken"])
            expires_in = max(1, int(d.get("expiresIn", 600)))
            interval = max(0.0, float(d.get("interval", 5)))
        except (ValueError, KeyError, TypeError, AttributeError):
            raise AccountError("the account service returned an unexpected response") from None
        verify_url = _validate_verify_url(verify_url, self.base)
        with self._lock:
            self._pending = _Pending(user_code, verify_url, poll_token,
                                     self._clock() + expires_in, interval)
        return {"userCode": user_code, "verifyUrl": verify_url,
                "expiresIn": expires_in, "interval": interval}

    def poll_signin(self) -> dict:
        """One poll. Returns {"status": pending|approved|expired|denied|error|none}."""
        with self._lock:
            self._expire_locked()
            pend = self._pending
            if pend is None:
                return {"status": "none"}
            now = self._clock()
            if pend.last_poll and now - pend.last_poll < pend.interval:
                return {"status": "pending"}  # the page polls faster than the service allows
            pend.last_poll = now
        try:
            resp = self._post("/api/app/signin/poll", {"pollToken": pend.poll_token})
        except AccountError:
            return {"status": "pending"}  # transient: keep waiting until the deadline
        if resp.status_code in (404, 410):
            self._clear_pending(pend)
            return {"status": "expired"}
        if resp.status_code != 200:
            return {"status": "pending"} if resp.status_code >= 500 else self._fail(pend)
        try:
            d = resp.json()
            status = d.get("status")
        except (ValueError, AttributeError):
            return self._fail(pend)
        if status == "pending":
            return {"status": "pending"}
        if status in ("expired", "denied"):
            self._clear_pending(pend)
            return {"status": status}
        if status != "approved":
            return self._fail(pend)
        token = d.get("token")
        account = d.get("account") if isinstance(d.get("account"), dict) else {}
        email = account.get("email") if isinstance(account.get("email"), str) else ""
        if not isinstance(token, str) or not token:
            return self._fail(pend)
        try:
            self.store.set(TOKEN_KEY, token)
            if email:
                self.store.set(EMAIL_KEY, email)
            else:
                self.store.delete(EMAIL_KEY)
        except AccountError as exc:
            self._clear_pending(pend)
            return {"status": "error", "message": str(exc)}
        self._clear_pending(pend)
        log.info("signed in to the Cymatix account service")
        return {"status": "approved", "email": email or None}

    def _fail(self, pend: _Pending) -> dict:
        self._clear_pending(pend)
        return {"status": "error", "message": "the account service returned an unexpected response"}

    def _clear_pending(self, pend: _Pending) -> None:
        with self._lock:
            if self._pending is pend:
                self._pending = None

    def cancel_signin(self) -> None:
        with self._lock:
            self._pending = None

    def forget_token(self) -> None:
        """Drop a token the service rejected (401)."""
        for key in (TOKEN_KEY, EMAIL_KEY):
            try:
                self.store.delete(key)
            except AccountError:
                log.warning("could not remove the rejected account token from the keyring")

    def sign_out(self) -> dict:
        token = self.token()
        remote = "skipped"
        if token:
            try:
                resp = self._post("/api/app/signout", token=token)
                remote = "ok" if resp.status_code in (200, 204, 401) else "failed"
            except AccountError:
                remote = "failed"
        self.cancel_signin()
        for key in (TOKEN_KEY, EMAIL_KEY):
            self.store.delete(key)
        return {"ok": True, "remote": remote}
