"""Per-store settings: a small sidecar file beside each knowledge store.

``<store>.db`` gets ``<store>.db.cymatix.json`` holding that store's auto-sync
folders and its Freeze flag. The settings follow the file when it is moved or
copied, and reading them never opens the store, so a frozen store can be
described without touching it.

Freeze means the knowledge content is read-only: the server opens the store
with ``read_only`` set (documents, tiers, graph links and health records are
not written, including by queries, compaction and tombstoning), turns sync
off, and ``/ingest`` and ``/consolidate`` refuse with a 409. Operational
tables (session registry and presence, delivery log, CWoLa query log) still
write, because the server cannot run without them; a frozen store's file is
therefore not byte-identical after use.

The sidecar is optional. With none, nothing changes: the global ``[sync]``
section applies and the store is writable. A ``sync`` block in the sidecar
overrides the global ``enabled``, ``roots`` and ``interval_s`` for this store
only; every other ``[sync]`` knob stays global.

Written by the launcher, read by the server at boot. A change takes effect on
the next server start.
"""

from __future__ import annotations

import dataclasses
import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Union

from .config import SyncConfig

log = logging.getLogger("cymatix.store_settings")

SIDECAR_SUFFIX = ".cymatix.json"
SCHEMA_VERSION = 1
MIN_INTERVAL_S = 5.0
MIN_MAX_FILE_BYTES = 1024
MAX_MAX_FILE_BYTES = 500 * 1024 * 1024  # 500 MiB safety ceiling


def normalize_extensions(raw: List[str]) -> List[str]:
    """Normalize file extensions to lowercase with a leading dot, deduplicated."""
    out: List[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        ext = item.strip().lower()
        if not ext:
            continue
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext == "." or ext in seen:
            continue
        seen.add(ext)
        out.append(ext)
    return out


def normalize_excludes(raw: List[str]) -> List[str]:
    """Normalize excluded directory/pattern names, deduplicated."""
    out: List[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        name = item.strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append(name)
    return out


@dataclass
class StoreSettings:
    frozen: bool = False
    # None = defer to the global [sync] section.
    sync_enabled: Optional[bool] = None
    sync_roots: List[str] = field(default_factory=list)
    sync_interval_s: Optional[float] = None
    sync_include: Optional[List[str]] = None
    sync_exclude: Optional[List[str]] = None
    sync_max_file_bytes: Optional[int] = None


def sidecar_path(db_path: Union[str, Path]) -> Optional[Path]:
    """``<store>.db.cymatix.json``, or None for an in-memory store."""
    if str(db_path) == ":memory:":
        return None
    p = Path(db_path)
    return p.with_name(p.name + SIDECAR_SUFFIX)


# Files and folders Cymatix writes for one store: SQLite's own, the settings
# sidecar, and the native search indexes (older names included).
_COMPANION_SUFFIXES = ("-wal", "-shm", "-journal", SIDECAR_SUFFIX,
                       ".tagidx", ".tantivy", ".tag_index", ".tag_index.bin")
# An index being swapped in or out when its process died leaves one of these.
_COMPANION_LEFTOVER = re.compile(r"\.(tagidx|tantivy)\.(tmp|old)-[0-9-]+")


def store_companions(db_path: Path) -> List[Path]:
    """The existing files and folders that belong to the store at *db_path*."""
    db_path = Path(db_path)
    exact = {db_path.name + suffix for suffix in _COMPANION_SUFFIXES}
    exact |= {f"{db_path.stem}.tantivy", f"{db_path.stem}_tantivy"}
    try:
        names = sorted(os.listdir(db_path.parent))
    except OSError:
        return []
    return [db_path.parent / name for name in names
            if name in exact or (name.startswith(db_path.name)
                                 and _COMPANION_LEFTOVER.fullmatch(name[len(db_path.name):]))]


def load_settings(db_path: Union[str, Path]) -> StoreSettings:
    """Read a store's settings; a missing or unreadable file means defaults.

    Fields of the wrong type are dropped rather than trusted, so a hand-edited
    file can never switch a store into a state the user did not ask for.
    """
    path = sidecar_path(db_path)
    if path is None or not path.exists():
        return StoreSettings()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("top level is not an object")
    except (OSError, ValueError) as exc:
        log.warning("Ignoring unreadable store settings %s: %s", path, exc)
        return StoreSettings()

    settings = StoreSettings()
    if raw.get("frozen") is True:
        settings.frozen = True
    sync = raw.get("sync")
    if isinstance(sync, dict):
        if isinstance(sync.get("enabled"), bool):
            settings.sync_enabled = sync["enabled"]
        roots = sync.get("roots")
        if isinstance(roots, list):
            settings.sync_roots = [r for r in roots if isinstance(r, str) and r.strip()]
        interval = sync.get("interval_s")
        if isinstance(interval, (int, float)) and not isinstance(interval, bool):
            settings.sync_interval_s = max(MIN_INTERVAL_S, float(interval))
        include = sync.get("include")
        if isinstance(include, list):
            settings.sync_include = normalize_extensions(include)
        exclude = sync.get("exclude")
        if isinstance(exclude, list):
            settings.sync_exclude = normalize_excludes(exclude)
        max_bytes = sync.get("max_file_bytes")
        if isinstance(max_bytes, int) and not isinstance(max_bytes, bool):
            settings.sync_max_file_bytes = max(MIN_MAX_FILE_BYTES, min(MAX_MAX_FILE_BYTES, max_bytes))
    return settings


def save_settings(db_path: Union[str, Path], settings: StoreSettings) -> Path:
    """Write the sidecar atomically (temp file, then replace)."""
    path = sidecar_path(db_path)
    if path is None:
        raise ValueError("an in-memory store has no settings file")
    interval = settings.sync_interval_s
    sync_block: dict = {
        "enabled": settings.sync_enabled,
        "roots": list(settings.sync_roots),
        "interval_s": None if interval is None else max(MIN_INTERVAL_S, float(interval)),
    }
    if settings.sync_include is not None:
        sync_block["include"] = normalize_extensions(settings.sync_include)
    if settings.sync_exclude is not None:
        sync_block["exclude"] = normalize_excludes(settings.sync_exclude)
    if settings.sync_max_file_bytes is not None:
        sync_block["max_file_bytes"] = max(
            MIN_MAX_FILE_BYTES, min(MAX_MAX_FILE_BYTES, int(settings.sync_max_file_bytes))
        )
    payload = {
        "v": SCHEMA_VERSION,
        "frozen": bool(settings.frozen),
        "sync": sync_block,
    }
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    # On Windows the replace can fail briefly while a dashboard poll has the
    # sidecar open for reading, so retry before giving up.
    for attempt in range(8):
        try:
            os.replace(tmp, path)
            return path
        except PermissionError:
            if attempt == 7:
                break
            time.sleep(0.05)
    try:
        tmp.unlink()
    except OSError:
        pass
    raise PermissionError(f"could not write {path} (in use); try again")


def apply_to_sync_config(base: SyncConfig, settings: StoreSettings) -> SyncConfig:
    """The ``[sync]`` config this store actually runs with."""
    if settings.frozen:
        return dataclasses.replace(base, enabled=False)
    changes = {}
    if settings.sync_enabled is not None:
        changes["enabled"] = settings.sync_enabled
        # An explicit per-store switch brings its own folders, even none.
        changes["roots"] = list(settings.sync_roots)
    if settings.sync_interval_s is not None:
        changes["interval_s"] = settings.sync_interval_s
    if settings.sync_include is not None:
        changes["include"] = normalize_extensions(settings.sync_include)
    if settings.sync_exclude is not None:
        changes["exclude"] = normalize_excludes(settings.sync_exclude)
    if settings.sync_max_file_bytes is not None:
        changes["max_file_bytes"] = max(
            MIN_MAX_FILE_BYTES, min(MAX_MAX_FILE_BYTES, int(settings.sync_max_file_bytes))
        )
    return dataclasses.replace(base, **changes) if changes else base
