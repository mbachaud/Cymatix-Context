"""Tests for pyproject.toml extras-matrix invariants."""

from pathlib import Path

try:
    import tomllib
except ImportError:
    import tomli as tomllib  # type: ignore


REPO = Path(__file__).resolve().parent.parent
PYPROJECT = REPO / "pyproject.toml"


def _extras() -> dict:
    with PYPROJECT.open("rb") as f:
        spec = tomllib.load(f)
    return spec["project"]["optional-dependencies"]


def test_launcher_extra_includes_platformdirs():
    """platformdirs is required for state-dir resolution; bundled in
    [launcher] because every launcher mode (UI, native, tray) uses it.
    Lock the dep so a future drop is caught."""
    extras = _extras()
    assert any("platformdirs" in d for d in extras["launcher"]), (
        "platformdirs must be in [launcher]"
    )


def test_launcher_tray_extra_includes_pywin32_with_windows_marker():
    """pywin32 (Job Object APIs) is Windows-only. Must carry an
    environment marker so pip on Linux/macOS doesn't try to install it."""
    extras = _extras()
    pyw = [d for d in extras["launcher-tray"] if "pywin32" in d]
    assert pyw, "pywin32 must be in [launcher-tray]"
    line = pyw[0]
    assert "sys_platform" in line and "win32" in line, (
        f"pywin32 entry must carry sys_platform marker; got {line!r}"
    )


def test_sdist_excludes_non_package_trees():
    """Bench receipts, research data and retired scripts are repo
    artifacts, not package sources. Each would bloat the sdist."""
    with PYPROJECT.open("rb") as f:
        spec = tomllib.load(f)
    exclude = spec["tool"]["hatch"]["build"]["targets"]["sdist"]["exclude"]
    for tree in ("/benchmarks", "/docs/research/data", "/archive"):
        assert tree in exclude, f"{tree} must be excluded from the sdist"


def _names(deps) -> set:
    """Bare distribution names of a dependency list (no version/marker)."""
    import re

    return {re.split(r"[<>=!~;\[ ]", d, maxsplit=1)[0].strip().lower() for d in deps}


def test_no_extra_pulls_a_retired_encoder_library():
    """#593: BGE-M3 dense, SPLADE and SEMA are gone; no extra may still pull
    their libraries."""
    for name, deps in _extras().items():
        bad = _names(deps) & {"sentence-transformers", "flagembedding"}
        assert not bad, f"[{name}] still pulls {sorted(bad)}"


def test_plr_extra_has_what_the_plr_head_loads():
    """[plr] enabled = true ships on; fusion_plr imports numpy + joblib and
    the pickled model needs scikit-learn to unpickle."""
    assert {"numpy", "joblib", "scikit-learn"} <= _names(_extras()["plr"])


def test_rerank_extra_has_the_cross_encoder_runtime():
    """The in-process cross-encoder rerank (backends/rerank_backend.py)
    imports torch + transformers."""
    assert {"torch", "transformers"} <= _names(_extras()["rerank"])


def test_embeddings_alias_keeps_old_installs_whole():
    """[embeddings] stays one release as a deprecated alias: it installs
    what it used to provide minus the retired encoder (numpy and torch, via
    the plr and rerank extras)."""
    extras = _extras()
    assert _names(extras["embeddings"]) == (
        _names(extras["plr"]) | _names(extras["rerank"])
    )


def test_all_extra_covers_plr_and_rerank():
    extras = _extras()
    assert _names(extras["plr"]) | _names(extras["rerank"]) <= _names(extras["all"])


def test_all_extra_includes_platformdirs():
    """[all] (the meta-extra) keeps the extras-matrix sensible by
    including everything from individual extras."""
    extras = _extras()
    assert any("platformdirs" in d for d in extras["all"])
