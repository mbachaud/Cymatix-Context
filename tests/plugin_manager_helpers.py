"""Shared fakes for the plugin manager tests: a fake cymatix.tech, a fake
keyring store, and signed directory-plugin bundles built in memory."""
from __future__ import annotations

import hashlib
import io
import json
import zipfile
from typing import Callable, Dict, List, Optional

import httpx

BASE = "https://account.test"

PLUGIN_SRC = """
class _P:
    name = {name!r}
    version = {version!r}
    requires_core = ">=0"

def make():
    return _P()
"""


class FakeStore:
    """In-memory stand-in for the OS keyring (service ``cymatix``)."""

    def __init__(self, available: bool = True):
        self.data: Dict[tuple, str] = {}
        self.available = available

    def _check(self):
        if not self.available:
            from cymatix_context.plugins.account import KeyringUnavailable

            raise KeyringUnavailable("no keyring")

    def get(self, key: str) -> Optional[str]:
        self._check()
        return self.data.get(("cymatix", key))

    def set(self, key: str, value: str) -> None:
        self._check()
        self.data[("cymatix", key)] = value

    def delete(self, key: str) -> None:
        self._check()
        self.data.pop(("cymatix", key), None)

    def check(self) -> None:
        self._check()


class FakeAccountServer:
    """Routes for the cymatix.tech app API; record every request."""

    def __init__(self):
        self.requests: List[httpx.Request] = []
        self.poll_replies: List[dict] = [{"status": "pending"}]
        self.verify_url = f"{BASE}/app/verify?code=ABCD-EFGH"
        self.catalog: dict = {"plugins": []}
        self.catalog_status = 200
        self.bundles: Dict[str, bytes] = {}
        self.bundle_versions: Dict[str, str] = {}
        self.entitled_tokens = {"tok-pro"}
        self.valid_tokens = {"tok-pro", "tok-free"}
        self.signout_status = 204
        self.fail_network = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_network:
            raise httpx.ConnectError("down", request=request)
        path = request.url.path
        if path == "/api/app/signin/start" and request.method == "POST":
            return httpx.Response(200, json={
                "userCode": "ABCD-EFGH", "verifyUrl": self.verify_url,
                "pollToken": "poll-secret-123", "expiresIn": 600, "interval": 0,
            })
        if path == "/api/app/signin/poll" and request.method == "POST":
            reply = self.poll_replies.pop(0) if len(self.poll_replies) > 1 else self.poll_replies[0]
            return httpx.Response(200, json=reply)
        if path == "/api/app/signout" and request.method == "POST":
            return httpx.Response(self.signout_status)
        if path == "/api/plugins/catalog" and request.method == "GET":
            return httpx.Response(self.catalog_status, json=self.catalog)
        if path.startswith("/api/plugins/") and path.endswith("/bundle"):
            name = path[len("/api/plugins/"):-len("/bundle")]
            auth = request.headers.get("authorization", "")
            token = auth[len("Bearer "):] if auth.startswith("Bearer ") else None
            if token not in self.valid_tokens:
                return httpx.Response(401, json={"error": "unauthorized"})
            if token not in self.entitled_tokens:
                return httpx.Response(403, json={"error": "no_entitlement"})
            if name not in self.bundles:
                return httpx.Response(404, json={"error": "not_found"})
            headers = {"Content-Type": "application/zip"}
            if name in self.bundle_versions:
                headers["X-Plugin-Version"] = self.bundle_versions[name]
            return httpx.Response(200, content=self.bundles[name], headers=headers)
        return httpx.Response(404, json={"error": "no route"})

    def client(self) -> httpx.Client:
        return httpx.Client(transport=httpx.MockTransport(self.handler))


def keypair():
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    pub = key.public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw
    )
    return key, pub


def plugin_files(
    key,
    *,
    name: str = "demo-plugin",
    version: str = "1.0.0",
    module: str = "demo_plugin_mod",
    tamper: Optional[Callable[[dict], None]] = None,
    manifest_extra: Optional[dict] = None,
    sign: bool = True,
) -> Dict[str, bytes]:
    """{relative path: bytes} of a signed directory plugin."""
    body = PLUGIN_SRC.format(name=name, version=version).encode()
    files = {f"src/{module}.py": body}
    manifest = {
        "name": name,
        "version": version,
        "requires_core": ">=0",
        "entry": f"{module}:make",
        "capabilities": ["status"],
        "publisher": "tests",
        "requires": [],
        "files": {f"{module}.py": hashlib.sha256(body).hexdigest()},
    }
    manifest.update(manifest_extra or {})
    mbytes = json.dumps(manifest, sort_keys=True).encode()
    out = {"plugin.json": mbytes}
    if sign:
        out["plugin.sig"] = key.sign(mbytes)
    out.update(files)
    if tamper:
        tamper(out)
    return out


def zip_bytes(files: Dict[str, bytes], prefix: str = "", symlinks: Optional[Dict[str, str]] = None) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for rel, data in files.items():
            zf.writestr(prefix + rel, data)
        for rel, target in (symlinks or {}).items():
            info = zipfile.ZipInfo(prefix + rel)
            info.external_attr = (0o120777 << 16)
            zf.writestr(info, target)
    return buf.getvalue()
