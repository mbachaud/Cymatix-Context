"""Which kind of install is running, and how the user removes it."""
from __future__ import annotations

import json
import sys
from enum import Enum
from pathlib import Path
from typing import Optional

_DIST = "cymatix-context"


class InstallKind(str, Enum):
    PIP = "pip"
    PIPX = "pipx"
    UV_TOOL = "uv-tool"
    EDITABLE = "editable"
    DESKTOP = "desktop"


def _is_editable(direct_url: Optional[str]) -> bool:
    try:
        return json.loads(direct_url or "{}")["dir_info"]["editable"] is True
    except (ValueError, KeyError, TypeError):
        return False


def detect(*, prefix: Path, frozen: bool, direct_url: Optional[str]) -> InstallKind:
    if frozen:
        return InstallKind.DESKTOP
    if (prefix / "pipx_metadata.json").is_file():
        return InstallKind.PIPX
    if (prefix / "uv-receipt.toml").is_file():
        return InstallKind.UV_TOOL
    return InstallKind.EDITABLE if _is_editable(direct_url) else InstallKind.PIP


def detect_current() -> InstallKind:
    from importlib import metadata
    try:
        direct_url = metadata.distribution(_DIST).read_text("direct_url.json")
    except metadata.PackageNotFoundError:
        direct_url = None
    return detect(prefix=Path(sys.prefix), frozen=bool(getattr(sys, "frozen", False)),
                  direct_url=direct_url)


def removal_command(kind: InstallKind, python: str) -> str:
    if kind is InstallKind.DESKTOP:
        return "Uninstall Cymatix from your system's app settings"
    if kind is InstallKind.PIPX:
        return f"pipx uninstall {_DIST}"
    if kind is InstallKind.UV_TOOL:
        return f"uv tool uninstall {_DIST}"
    # PowerShell reads a leading quoted path as text, so quote only when needed.
    program = f'"{python}"' if " " in python else python
    return f"{program} -m pip uninstall {_DIST}"
