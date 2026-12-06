"""List config defaults a branch changed and every doc line that names them.

Usage:
    python scripts/wiki_drift.py                 # compare HEAD's tree with origin/beta
    python scripts/wiki_drift.py --base v0.13.1  # compare with a tag or any ref

It loads ``cymatix_context/config.py`` and ``cymatix.toml`` twice, once from
the base ref and once from the working tree, and computes each key's shipped
default (the cymatix.toml value when set, else the dataclass default). It then
prints the keys whose shipped default changed, was added or was removed, and
for each one every line in the user-facing docs that mentions the key, so you
can see which pages still describe the old value.

It reads git and files only; it changes nothing. Exit code 0 always: this is
a finder, the ratchet is tests/test_wiki_config_defaults_sync.py.
"""

from __future__ import annotations

import argparse
import dataclasses
import importlib.util
import re
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import gen_config_reference as gen  # noqa: E402

DOC_GLOBS = [
    "wiki/*.md",
    "README.md",
    "CLAUDE.md",
    "docs/config-reference.md",
    "docs/clients/*.md",
]

Shipped = Dict[Tuple[str, str], Any]


def _git_show(ref: str, path: str) -> str:
    out = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if out.returncode != 0:
        raise SystemExit(f"git show {ref}:{path} failed: {out.stderr.strip()}")
    return out.stdout


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _default(field: dataclasses.Field) -> Any:
    if field.default is not dataclasses.MISSING:
        value = field.default
    elif field.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
        value = field.default_factory()  # type: ignore[misc]
    else:
        return "<required>"
    # Nested config dataclasses from two module loads never compare equal.
    return dataclasses.asdict(value) if dataclasses.is_dataclass(value) else value


def shipped_defaults(config_py: Path, toml_text: str, tag: str) -> Shipped:
    module = _load_module(config_py, f"_wiki_drift_config_{tag}")
    toml = tomllib.loads(toml_text)
    aliases = getattr(module, "_SECTION_ALIASES", {})
    result: Shipped = {}
    for section, class_name in gen.SECTION_TO_CLASS.items():
        if not class_name or not hasattr(module, class_name):
            continue
        tables = [toml.get(section)] + [toml.get(a) for a, c in aliases.items() if c == section]
        for field in dataclasses.fields(getattr(module, class_name)):
            value = _default(field)
            for table in tables:
                if isinstance(table, dict) and field.name in table:
                    value = table[field.name]
            result[(section, field.name)] = value
    return result


def changed_keys(base: Shipped, head: Shipped) -> List[Tuple[str, str, Any, Any]]:
    rows = []
    for key in sorted(set(base) | set(head)):
        old, new = base.get(key, "<absent>"), head.get(key, "<absent>")
        if old != new:
            rows.append((key[0], key[1], old, new))
    return rows


def doc_hits(section: str, key: str, ambiguous: bool) -> List[str]:
    """Doc lines naming *key*; for a key several sections share, only lines
    that also name the section (``[trace]``, ``trace``, ``CYMATIX_TRACE_``)."""
    key_re = re.compile(rf"\b{re.escape(key)}\b")
    section_re = re.compile(rf"\b{re.escape(section)}\b|CYMATIX_{section.upper()}_", re.IGNORECASE)
    hits = []
    for glob in DOC_GLOBS:
        for path in sorted(REPO_ROOT.glob(glob)):
            for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
                if key_re.search(line) and (not ambiguous or section_re.search(line)):
                    rel = path.relative_to(REPO_ROOT).as_posix()
                    hits.append(f"{rel}:{n}: {line.strip()[:160]}")
    return hits


def main(argv: List[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--base", default="origin/beta", help="ref to compare against (default origin/beta)")
    args = ap.parse_args(argv)

    with tempfile.TemporaryDirectory() as tmp:
        base_py = Path(tmp) / "config_base.py"
        base_py.write_text(_git_show(args.base, "cymatix_context/config.py"), encoding="utf-8")
        base = shipped_defaults(base_py, _git_show(args.base, "cymatix.toml"), "base")
    head = shipped_defaults(
        REPO_ROOT / "cymatix_context" / "config.py",
        (REPO_ROOT / "cymatix.toml").read_text(encoding="utf-8"),
        "head",
    )

    rows = changed_keys(base, head)
    if not rows:
        print(f"No shipped config default differs from {args.base}.")
        return 0
    sections_per_key: Dict[str, int] = {}
    for section, key in head:
        sections_per_key[key] = sections_per_key.get(key, 0) + 1

    print(f"{len(rows)} shipped default(s) differ from {args.base}:\n")
    for section, key, old, new in rows:
        print(f"[{section}] {key}: {old!r} -> {new!r}")
        hits = doc_hits(section, key, sections_per_key.get(key, 0) > 1)
        for hit in hits:
            print(f"    {hit}")
        if not any(h.startswith("wiki/") for h in hits):
            print("    NO WIKI PAGE names this key: add it to the [%s] row of "
                  "wiki/Configuration.md 'Every section' (and its section notes)." % section)
        print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
