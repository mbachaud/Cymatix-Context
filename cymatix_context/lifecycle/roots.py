"""Every machine location uninstall looks at, in one object.

Tests pass their own ``Roots`` instead of patching paths one by one, so they
never reach the real home folder. Folder names stay with the modules that
write them; this module only asks for them.
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional, Tuple

_CSIDL_PROGRAMS = 0x02
_CSIDL_DESKTOPDIRECTORY = 0x10


@dataclass(frozen=True)
class Roots:
    home: Path                          # ~
    state: Path                         # ~/.cymatix
    launcher_state: Path                # state/launcher
    selection_dir: Path                 # $CYMATIX_LAUNCHER_STATE_DIR or state/launcher
    plugin_dir: Path                    # default plugin folder
    observability: Path                 # telemetry data and logs
    native_otel: Path                   # tools/native-otel
    shortcut_dirs: Tuple[Path, ...]     # Desktop, Start Menu; () off Windows
    desktop_app_dirs: Tuple[Path, ...]  # default desktop-app install folders
    prefix: Path                        # sys.prefix
    package_root: Path                  # parent of the cymatix_context package
    cwd: Path
    platform: str                       # as installer.current_platform()
    appdata: Optional[str]


def user_data_dir_fallback(app: str, *, doubled: bool) -> Path:
    """What ``platformdirs.user_data_dir`` returns, without platformdirs.

    ``doubled`` is the Windows-only repeated folder name platformdirs uses
    when no app author is given.
    """
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
        return base / app / app if doubled else base / app
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / app
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg) if xdg else Path.home() / ".local" / "share") / app


def _windows_folder(csidl: int) -> Optional[Path]:
    """A shell folder where the user actually put it (Desktop is often
    redirected to OneDrive)."""
    if sys.platform != "win32":
        return None
    import ctypes
    buf = ctypes.create_unicode_buffer(260)
    if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) != 0:
        return None
    return Path(buf.value) if buf.value else None


def _desktop_app_dirs(platform: str, home: Path) -> Tuple[Path, ...]:
    if platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
        out = [local / "Programs" / name for name in ("Cymatix", "cymatix-desktop")]
        for var in ("ProgramFiles", "ProgramW6432"):
            if os.environ.get(var):
                out.append(Path(os.environ[var]) / "Cymatix")
        return tuple(dict.fromkeys(out))
    if platform == "darwin":
        return (Path("/Applications/Cymatix.app"), home / "Applications" / "Cymatix.app")
    return ()  # an AppImage runs from wherever the user put it


def real_roots() -> Roots:
    """The locations on this machine. Read-only."""
    import cymatix_context

    from ..launcher import observability_paths
    from ..launcher.installer import current_platform
    from ..plugins.loader import _default_plugin_dir

    home = Path.home()
    platform = current_platform()
    state = home / ".cymatix"
    override = os.environ.get("CYMATIX_LAUNCHER_STATE_DIR")
    try:
        observability = observability_paths.state_dir()
    except RuntimeError:  # no platformdirs
        observability = user_data_dir_fallback(
            observability_paths._APP_NAME, doubled=False) / "observability"
    shortcuts = tuple(p for p in (
        _windows_folder(_CSIDL_DESKTOPDIRECTORY), _windows_folder(_CSIDL_PROGRAMS)) if p)
    return Roots(
        home=home,
        state=state,
        launcher_state=state / "launcher",
        # Only the saved store selection follows this variable. The launcher's
        # state file and logs always go to ~/.cymatix/launcher.
        selection_dir=Path(override) if override else state / "launcher",
        plugin_dir=_default_plugin_dir()
        or user_data_dir_fallback("cymatix", doubled=True) / "plugins",
        observability=observability,
        native_otel=observability_paths._repo_root() / "tools" / "native-otel",
        shortcut_dirs=shortcuts,
        desktop_app_dirs=_desktop_app_dirs(platform, home),
        # A frozen engine's sys.prefix is a folder below its program.
        prefix=Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(sys.prefix),
        package_root=Path(cymatix_context.__file__).resolve().parent.parent,
        cwd=Path.cwd(),
        platform=platform,
        appdata=os.environ.get("APPDATA"),
    )
