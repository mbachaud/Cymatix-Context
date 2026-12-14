"""The public plugin catalog served at ``{account_base}/api/plugins/catalog``.

The catalog is untrusted input: every entry is validated, and an entry that
fails is dropped rather than shown. What the Plugins page may do with an
entry (install, update, sign in, get Pro) is decided here.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Set

import httpx

CATALOG_TIMEOUT_S = 15.0

# Directory-safe plugin names: the loader requires the directory name to equal
# the manifest name, so a catalog name becomes a path component.
PLUGIN_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
_WINDOWS_RESERVED = frozenset(
    ["con", "prn", "aux", "nul"]
    + [f"com{i}" for i in range(1, 10)]
    + [f"lpt{i}" for i in range(1, 10)]
)


def is_safe_plugin_name(name: object) -> bool:
    if not isinstance(name, str) or not PLUGIN_NAME_RE.match(name):
        return False
    if name.endswith(".") or ".." in name:
        return False
    return name.split(".", 1)[0].lower() not in _WINDOWS_RESERVED


@dataclass(frozen=True)
class CatalogEntry:
    name: str
    title: str
    summary: str
    requires: Optional[str]  # None = free; "pro" = needs a Pro entitlement
    version: str
    min_core: str


def _short_str(v: Any, limit: int) -> Optional[str]:
    return v[:limit] if isinstance(v, str) else None


def parse_catalog(data: Any) -> List[CatalogEntry]:
    if not isinstance(data, dict) or not isinstance(data.get("plugins"), list):
        raise ValueError("catalog is not an object with a 'plugins' list")
    out: List[CatalogEntry] = []
    seen: Set[str] = set()
    for item in data["plugins"]:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        latest = item.get("latest")
        if not is_safe_plugin_name(name) or name in seen or not isinstance(latest, dict):
            continue
        version = _short_str(latest.get("version"), 64)
        min_core = _short_str(latest.get("minCore"), 64) or "0"
        requires = item.get("requires")
        if not version or (requires is not None and not isinstance(requires, str)):
            continue
        seen.add(name)
        out.append(CatalogEntry(
            name=name,
            title=_short_str(item.get("title"), 120) or name,
            summary=_short_str(item.get("summary"), 500) or "",
            requires=requires or None,
            version=version,
            min_core=min_core,
        ))
    return out


def fetch_catalog(base: str, client: httpx.Client) -> List[CatalogEntry]:
    """GET the catalog (no auth). Raises ValueError with a user-safe message."""
    try:
        resp = client.get(f"{base}/api/plugins/catalog", timeout=CATALOG_TIMEOUT_S)
    except httpx.HTTPError as exc:
        raise ValueError(f"could not reach the plugin catalog ({type(exc).__name__})") from None
    if resp.status_code != 200:
        raise ValueError(f"the plugin catalog answered HTTP {resp.status_code}")
    try:
        return parse_catalog(resp.json())
    except ValueError as exc:
        raise ValueError(f"the plugin catalog is malformed: {exc}") from None


def _version_key(v: str):
    from packaging.version import InvalidVersion, Version

    try:
        return Version(v)
    except InvalidVersion:
        return None


def is_newer(candidate: str, installed: str) -> bool:
    a, b = _version_key(candidate), _version_key(installed)
    if a is None or b is None:
        return False
    return a > b


def entry_view(
    entry: CatalogEntry,
    installed: Mapping[str, Mapping[str, Any]],
    *,
    signed_in: bool,
    no_entitlement: Set[str],
    core_version: str,
) -> Dict[str, Any]:
    """The catalog entry plus the one action the page offers for it.

    ``action`` is one of: install, update, installed, installed_pip, sign_in,
    get_pro, needs_core.
    """
    row = installed.get(entry.name)
    view: Dict[str, Any] = {
        "name": entry.name, "title": entry.title, "summary": entry.summary,
        "requires": entry.requires, "version": entry.version, "min_core": entry.min_core,
        "installed_version": row.get("version") if row else None,
    }
    if row is not None and row.get("source") == "entry_point":
        view["action"] = "installed_pip"
        return view
    if row is not None and not is_newer(entry.version, str(row.get("version", ""))):
        view["action"] = "installed"
        return view
    core, needed = _version_key(core_version), _version_key(entry.min_core)
    if core is not None and needed is not None and core < needed:
        view["action"] = "needs_core"
        return view
    if entry.requires is not None:
        if not signed_in:
            view["action"] = "sign_in"
            return view
        if entry.name in no_entitlement:
            view["action"] = "get_pro"
            return view
    view["action"] = "update" if row is not None else "install"
    return view
