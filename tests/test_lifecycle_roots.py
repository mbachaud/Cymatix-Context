"""Machine locations and install kind."""
from __future__ import annotations

from functools import partial
from pathlib import Path

import pytest

from cymatix_context.lifecycle import roots as roots_mod
from cymatix_context.lifecycle.install_kind import InstallKind, detect, removal_command
from cymatix_context.lifecycle.roots import user_data_dir_fallback
from tests.lifecycle_helpers import no_real_machine  # noqa: F401

real_roots = roots_mod.real_roots  # read-only; taken before the guard replaces it


def test_detect(tmp_path):
    d = partial(detect, frozen=False, direct_url=None)
    assert d(prefix=tmp_path) is InstallKind.PIP
    assert detect(prefix=tmp_path, frozen=True, direct_url=None) is InstallKind.DESKTOP
    assert detect(prefix=tmp_path, frozen=False,
                  direct_url='{"dir_info": {"editable": true}}') is InstallKind.EDITABLE
    (tmp_path / "pipx_metadata.json").touch()
    assert d(prefix=tmp_path) is InstallKind.PIPX


def test_detect_uv_tool(tmp_path):
    (tmp_path / "uv-receipt.toml").touch()
    assert detect(prefix=tmp_path, frozen=False, direct_url=None) is InstallKind.UV_TOOL


@pytest.mark.parametrize("direct_url", ["{nope", "[]", '{"dir_info": 3}', '{"url": "https://x"}'])
def test_malformed_or_plain_direct_url_is_pip(tmp_path, direct_url):
    assert detect(prefix=tmp_path, frozen=False, direct_url=direct_url) is InstallKind.PIP


def test_removal_commands():
    # PowerShell reads a leading quoted path as text, so quote only when needed.
    assert removal_command(InstallKind.PIP, "/v/python") == "/v/python -m pip uninstall cymatix-context"
    assert removal_command(InstallKind.EDITABLE, "/v/python") == "/v/python -m pip uninstall cymatix-context"
    assert removal_command(InstallKind.PIP, "/a b/python") == '"/a b/python" -m pip uninstall cymatix-context'
    assert removal_command(InstallKind.PIPX, "x") == "pipx uninstall cymatix-context"
    assert removal_command(InstallKind.UV_TOOL, "x") == "uv tool uninstall cymatix-context"
    assert "app settings" in removal_command(InstallKind.DESKTOP, "x")


def test_user_dirs_match_platformdirs():
    platformdirs = pytest.importorskip("platformdirs")
    assert user_data_dir_fallback("cymatix-context", doubled=False) == Path(
        platformdirs.user_data_dir("cymatix-context", appauthor=False))
    assert user_data_dir_fallback("cymatix", doubled=True) == Path(platformdirs.user_data_dir("cymatix"))


def test_real_roots_without_platformdirs_finds_the_same_folders(monkeypatch):
    pytest.importorskip("platformdirs")
    import sys
    with_it = real_roots()
    monkeypatch.setitem(sys.modules, "platformdirs", None)
    without = real_roots()
    assert (without.plugin_dir, without.observability) == (with_it.plugin_dir, with_it.observability)


def test_real_roots_honours_the_launcher_state_override(monkeypatch, tmp_path):
    monkeypatch.setenv("CYMATIX_LAUNCHER_STATE_DIR", str(tmp_path))
    r = real_roots()
    # Only the store selection follows the variable; state and logs do not.
    assert r.selection_dir == tmp_path
    assert r.launcher_state == Path.home() / ".cymatix" / "launcher"
    assert r.state == Path.home() / ".cymatix"
    assert (r.package_root / "cymatix_context" / "lifecycle").is_dir()
