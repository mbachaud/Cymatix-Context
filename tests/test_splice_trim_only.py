"""The splice stage is model-free: Kompress and the Headroom compressors are gone.

Before this change, ``compress_text`` handed any over-budget document to
Headroom's Kompress (or its log/diff compressors) whenever ``headroom-ai``
was importable, and only fell back to ``_query_aware_trim`` when it was
missing or ``CYMATIX_DISABLE_HEADROOM=1`` was set. Every published board ran
the trim, so the trim is now the only path, installed package or not.
"""

from __future__ import annotations

import sys
import tomllib
import types
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _install_fake_headroom(monkeypatch):
    """Put a fake headroom-ai in sys.modules whose compressors are obvious."""

    class _Result:
        compressed = "KOMPRESSED"

    class _Compressor:
        def __init__(self, *args, **kwargs):
            pass

        def compress(self, *args, **kwargs):
            return _Result()

    pkg = types.ModuleType("headroom")
    transforms = types.ModuleType("headroom.transforms")
    pkg.transforms = transforms
    monkeypatch.setitem(sys.modules, "headroom", pkg)
    monkeypatch.setitem(sys.modules, "headroom.transforms", transforms)
    for sub, cls in (
        ("kompress_compressor", "KompressCompressor"),
        ("log_compressor", "LogCompressor"),
        ("diff_compressor", "DiffCompressor"),
        ("code_compressor", "CodeAwareCompressor"),
    ):
        mod = types.ModuleType(f"headroom.transforms.{sub}")
        setattr(mod, cls, _Compressor)
        setattr(transforms, sub, mod)
        monkeypatch.setitem(sys.modules, f"headroom.transforms.{sub}", mod)
    monkeypatch.delenv("CYMATIX_DISABLE_HEADROOM", raising=False)


@pytest.mark.parametrize("domains", [None, ["markdown"], ["log"], ["diff"]])
def test_compress_text_trims_even_with_headroom_installed(monkeypatch, domains):
    from cymatix_context.encoding import headroom_bridge, splice_trim

    _install_fake_headroom(monkeypatch)
    # Clear any probe or singleton cached by an older bridge.
    for name in ("_HEADROOM_AVAILABLE", "_KOMPRESS", "_LOG_COMPRESSOR", "_DIFF_COMPRESSOR"):
        monkeypatch.setattr(headroom_bridge, name, None, raising=False)

    content = "alpha line\n" * 300 + "the server_port is 8080\n"
    expected = splice_trim._query_aware_trim(content, 400, ["server_port"])
    for fn in (splice_trim.compress_text, headroom_bridge.compress_text):
        out = fn(content, target_chars=400, content_type=domains, query_terms=["server_port"])
        assert out == expected
        assert "KOMPRESSED" not in out


def test_old_import_path_reexports_the_trim():
    from cymatix_context.encoding import headroom_bridge, splice_trim

    assert headroom_bridge.compress_text is splice_trim.compress_text
    assert headroom_bridge._query_aware_trim is splice_trim._query_aware_trim


def test_splice_trim_never_imports_headroom():
    source = (ROOT / "cymatix_context" / "encoding" / "splice_trim.py").read_text(encoding="utf-8")
    assert "import headroom" not in source
    assert "from headroom" not in source


def test_codec_extra_still_installs_the_headroom_proxy():
    # The launcher's Headroom proxy runs `python -m headroom.cli proxy` in this
    # environment, so removing Kompress must not drop the package it needs.
    extras = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"]["optional-dependencies"]
    assert any(dep.startswith("headroom-ai[proxy") for dep in extras["codec"])


def test_disable_headroom_env_is_now_a_no_op(monkeypatch):
    from cymatix_context.encoding import splice_trim

    content = "word " * 400
    monkeypatch.delenv("CYMATIX_DISABLE_HEADROOM", raising=False)
    off = splice_trim.compress_text(content, target_chars=300)
    monkeypatch.setenv("CYMATIX_DISABLE_HEADROOM", "1")
    assert splice_trim.compress_text(content, target_chars=300) == off == content[:300].strip()
