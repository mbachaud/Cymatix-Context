"""Shared helpers for the lifecycle tests. Nothing here may reach the real machine."""
from __future__ import annotations

import importlib
from pathlib import Path

import pytest

from cymatix_context.lifecycle import roots as roots_mod
from cymatix_context.lifecycle.roots import Roots


def make_roots(tmp_path: Path, **overrides) -> Roots:
    """A Roots whose every location sits under *tmp_path*."""
    home = tmp_path / "home"
    fields = dict(
        home=home,
        state=home / ".cymatix",
        launcher_state=home / ".cymatix" / "launcher",
        selection_dir=home / ".cymatix" / "launcher",
        plugin_dir=tmp_path / "data" / "cymatix" / "plugins",
        observability=tmp_path / "data" / "cymatix-context" / "observability",
        native_otel=tmp_path / "pkg" / "tools" / "native-otel",
        shortcut_dirs=(tmp_path / "desktop", tmp_path / "startmenu"),
        desktop_app_dirs=(tmp_path / "apps" / "Cymatix",),
        prefix=tmp_path / "venv",
        package_root=tmp_path / "pkg",
        cwd=tmp_path / "work",
        platform="linux",
        appdata=str(home / "AppData" / "Roaming"),
    )
    fields.update(overrides)
    for key in ("home", "cwd", "prefix", "package_root"):
        Path(fields[key]).mkdir(parents=True, exist_ok=True)
    return Roots(**fields)


@pytest.fixture(autouse=True)
def no_real_machine(monkeypatch):
    """Import this into every lifecycle test module."""
    def refuse(*_args, **_kwargs):
        raise AssertionError("test reached the real machine")

    monkeypatch.setattr(roots_mod, "real_roots", refuse)
    try:
        processes = importlib.import_module("cymatix_context.lifecycle.processes")
    except ImportError:
        return
    monkeypatch.setattr(processes, "iter_processes", refuse)
    monkeypatch.setattr(processes, "kill", refuse)
    from cymatix_context.plugins import account
    monkeypatch.setattr(account, "KeyringTokenStore", refuse)
