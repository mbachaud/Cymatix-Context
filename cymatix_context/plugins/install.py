"""Install, update and uninstall signed directory plugins.

The rule: a bundle is verified before anything lands in the plugin
directory. The zip is unpacked into a staging directory next to the plugin
directory (same volume), checked with the same code the loader runs
(``signing.verify_manifest_bytes`` plus the loader's manifest checks), and
only then renamed into place. A refused bundle leaves the plugin directory
exactly as it was. A signature is always required: the
``CYMATIX_ALLOW_UNSIGNED_PLUGINS`` opt-in does not apply here.
"""
from __future__ import annotations

import io
import logging
import os
import shutil
import stat
import tempfile
import zipfile
from pathlib import Path
from typing import Dict, Optional, Sequence, Tuple
from urllib.parse import quote

import httpx

from . import signing
from .catalog import is_safe_plugin_name

log = logging.getLogger(__name__)

BUNDLE_TIMEOUT_S = 30.0
MAX_BUNDLE_BYTES = 64 * 1024 * 1024
MAX_UNPACKED_BYTES = 256 * 1024 * 1024
MAX_FILES = 5000
STAGING_DIRNAME = ".cymatix-plugin-staging"

_TOP_FILES = (signing.MANIFEST_NAME, signing.SIGNATURE_NAME)


class InstallError(Exception):
    """``code`` is machine-readable; ``str(exc)`` is safe to show the user."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# ── download ─────────────────────────────────────────────────────────


def download_bundle(
    base: str, name: str, token: Optional[str], *, client: httpx.Client
) -> Tuple[bytes, Optional[str]]:
    """GET the bundle zip. Returns (bytes, X-Plugin-Version or None)."""
    if not is_safe_plugin_name(name):
        raise InstallError("bad_name", f"invalid plugin name {name!r}")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    url = f"{base}/api/plugins/{quote(name, safe='')}/bundle"
    try:
        with client.stream("GET", url, headers=headers, timeout=BUNDLE_TIMEOUT_S) as resp:
            if resp.status_code == 401:
                raise InstallError("unauthorized", "Your Cymatix sign-in is no longer valid. Sign in again.")
            if resp.status_code == 403:
                resp.read()
                code = _error_code(resp)
                if code == "no_entitlement":
                    raise InstallError("no_entitlement", "Your account does not include this plugin.")
                raise InstallError("forbidden", "The account service refused the download.")
            if resp.status_code == 404:
                raise InstallError("not_found", f"{name} is not available for download.")
            if resp.status_code != 200:
                raise InstallError("http_error", f"The download failed (HTTP {resp.status_code}).")
            declared = resp.headers.get("content-length")
            if declared and declared.isdigit() and int(declared) > MAX_BUNDLE_BYTES:
                raise InstallError("too_large", "The plugin bundle is larger than allowed.")
            chunks = []
            total = 0
            for chunk in resp.iter_bytes():
                total += len(chunk)
                if total > MAX_BUNDLE_BYTES:
                    raise InstallError("too_large", "The plugin bundle is larger than allowed.")
                chunks.append(chunk)
            version = resp.headers.get("x-plugin-version")
    except httpx.HTTPError as exc:
        raise InstallError("network", f"Could not download the plugin ({type(exc).__name__}).") from None
    if version is not None and (not version or len(version) > 64):
        version = None
    return b"".join(chunks), version


def _error_code(resp: httpx.Response) -> str:
    try:
        body = resp.json()
    except ValueError:
        return ""
    return str(body.get("error", "")) if isinstance(body, dict) else ""


# ── unpack + verify ──────────────────────────────────────────────────


def _bad(msg: str) -> InstallError:
    return InstallError("bad_bundle", f"The plugin bundle was refused: {msg}.")


def _zip_members(data: bytes, name: str) -> Dict[str, bytes]:
    """Validated {relative posix path: bytes} of the bundle's files."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        infos = zf.infolist()
    except (zipfile.BadZipFile, OSError, ValueError):
        raise _bad("not a zip file") from None
    if len(infos) > MAX_FILES:
        raise _bad("too many files")
    if sum(i.file_size for i in infos) > MAX_UNPACKED_BYTES:
        raise _bad("too large when unpacked")

    raw_names = [i.filename for i in infos]
    prefix = f"{name}/"
    strip = bool(raw_names) and all(n == prefix or n.startswith(prefix) for n in raw_names)

    out: Dict[str, bytes] = {}
    seen_folded = set()
    with zf:
        for info in infos:
            mode = (info.external_attr >> 16) & 0o170000
            if mode == stat.S_IFLNK:
                raise _bad(f"symlink {info.filename!r}")
            if mode not in (0, stat.S_IFREG, stat.S_IFDIR):
                raise _bad(f"special file {info.filename!r}")
            rel = info.filename[len(prefix):] if strip else info.filename
            if rel == "":
                continue  # the top folder entry itself
            is_dir = rel.endswith("/") or info.is_dir()
            key = rel.rstrip("/")
            if not signing.is_safe_relative_key(key):
                raise _bad(f"unsafe path {info.filename!r}")
            top = key.split("/", 1)[0]
            if top in _TOP_FILES:
                if is_dir or "/" in key:
                    raise _bad(f"unexpected entry {info.filename!r}")
            elif top != signing.SRC_NAME:
                raise _bad(f"unexpected entry {info.filename!r}")
            folded = key.lower()
            if folded in seen_folded:
                raise _bad(f"duplicate entry {info.filename!r}")
            seen_folded.add(folded)
            if is_dir:
                continue
            try:
                out[key] = zf.read(info)
            except (zipfile.BadZipFile, OSError, ValueError, RuntimeError):
                raise _bad(f"cannot read {info.filename!r}") from None
    return out


def _write_tree(dest: Path, members: Dict[str, bytes]) -> None:
    dest.mkdir(parents=True)
    (dest / signing.SRC_NAME).mkdir()
    for rel, body in members.items():
        p = dest.joinpath(*rel.split("/"))
        p.parent.mkdir(parents=True, exist_ok=True)
        with open(p, "xb") as fh:  # never follows or overwrites anything
            fh.write(body)


def _verify_staged(
    staged: Path, name: str, keys: Sequence[bytes], expected_version: Optional[str]
) -> dict:
    from .loader import _manifest_problem, _requires_core_problem

    def refuse(msg: str) -> InstallError:
        return InstallError("verify_failed", f"The plugin failed verification: {msg}.")

    try:
        manifest = (staged / signing.MANIFEST_NAME).read_bytes()
    except OSError:
        raise refuse("no plugin.json") from None
    try:
        sig = (staged / signing.SIGNATURE_NAME).read_bytes()
    except OSError:
        raise refuse("unsigned") from None
    ok, reason, data = signing.verify_manifest_bytes(staged, manifest, sig, keys)
    if not ok or data is None:
        raise refuse(reason or "signature check failed")
    problem = _manifest_problem(data)
    if problem:
        raise refuse(problem)
    if data["name"] != name:
        raise refuse(f"manifest name {data['name']!r} is not {name!r}")
    if expected_version is not None and data["version"] != expected_version:
        raise refuse(f"manifest version {data['version']!r} is not the served {expected_version!r}")
    problem = _requires_core_problem(data["requires_core"])
    if problem:
        raise refuse(problem)
    return data


def _staging_base(plugin_root: Path) -> Path:
    return plugin_root.parent / STAGING_DIRNAME


def _is_link(p: Path) -> bool:
    try:
        return signing._is_link(os.lstat(p))
    except FileNotFoundError:
        return False


def install_bundle(
    data: bytes,
    *,
    name: str,
    plugin_root: Path,
    keys: Sequence[bytes],
    expected_version: Optional[str] = None,
) -> dict:
    """Verify ``data`` and move it to ``plugin_root/name``. Returns
    ``{"name", "version", "replaced"}``; raises InstallError on any refusal."""
    if not is_safe_plugin_name(name):
        raise InstallError("bad_name", f"Invalid plugin name {name!r}.")
    plugin_root = Path(plugin_root)
    members = _zip_members(data, name)
    if signing.MANIFEST_NAME not in members:
        raise _bad("no plugin.json")

    base = _staging_base(plugin_root)
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="install-", dir=base))
    try:
        staged = work / name
        _write_tree(staged, members)
        manifest = _verify_staged(staged, name, keys, expected_version)

        plugin_root.mkdir(parents=True, exist_ok=True)
        dest = plugin_root / name
        if _is_link(plugin_root) or _is_link(dest):
            raise InstallError("unsafe_target", "The plugin directory is a link; refusing to write there.")
        replaced = dest.exists()
        old = work / "previous"
        if replaced:
            try:
                os.replace(dest, old)
            except OSError as exc:
                raise InstallError(
                    "in_use", f"Could not replace the installed copy ({exc.strerror or exc}). "
                    "Restart Cymatix and try again.") from None
        try:
            os.replace(staged, dest)
        except OSError as exc:
            if replaced:
                os.replace(old, dest)  # put the previous version back
            raise InstallError("io_error", f"Could not move the plugin into place ({exc.strerror or exc}).") from None
        log.info("installed plugin %s %s", name, manifest["version"])
        return {"name": name, "version": manifest["version"], "replaced": replaced}
    finally:
        shutil.rmtree(work, ignore_errors=True)


def uninstall_plugin(name: str, plugin_root: Path) -> None:
    """Remove ``plugin_root/name`` (directory plugins only)."""
    if not is_safe_plugin_name(name):
        raise InstallError("bad_name", f"Invalid plugin name {name!r}.")
    plugin_root = Path(plugin_root)
    target = plugin_root / name
    if _is_link(target):
        raise InstallError("unsafe_target", "The plugin directory is a link; remove it by hand.")
    if not target.is_dir():
        raise InstallError("not_installed", f"{name} is not installed in the plugin directory.")
    base = _staging_base(plugin_root)
    base.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix="remove-", dir=base))
    try:
        try:
            os.replace(target, work / name)
        except OSError as exc:
            raise InstallError(
                "in_use", f"Could not remove {name} while it is in use ({exc.strerror or exc}). "
                "Disable it, restart Cymatix, then uninstall.") from None
        log.info("uninstalled plugin %s", name)
    finally:
        shutil.rmtree(work, ignore_errors=True)
