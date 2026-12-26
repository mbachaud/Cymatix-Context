"""List config defaults a branch changed and every doc line that names them.

Usage:
    python scripts/wiki_drift.py                 # compare the working tree with origin/beta
    python scripts/wiki_drift.py --base v0.16.0  # compare with a tag or any ref

It reads ``docs/config-reference.md``, which the program writes
(``cymatix config reference``), and ``cymatix.toml``, once from the base ref
and once from the working tree. A key's shipped default is the cymatix.toml
value when set, else the built-in one. It prints the keys whose shipped
default changed, was added or was removed, and for each one every line in the
user-facing docs that mentions it, so you can see which pages still describe
the old value.

It reads git and files only; it changes nothing. Exit code 0 always: this is
a finder, the ratchet is tests/test_wiki_config_defaults_sync.py.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import tomllib
from pathlib import Path
from typing import Any, Dict, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
REFERENCE = "docs/config-reference.md"
DOC_GLOBS = ["wiki/*.md", "README.md", "CLAUDE.md", "docs/clients/*.md"]
#: Sections with two names.
ALIASES = {"knowledge_store": "genome", "compressor": "ribosome"}
#: Settings with two names.
KEY_ALIASES = {"retrieval_tokens": "expression_tokens", "max_docs_per_turn": "max_genes_per_turn"}
#: Settings the program accepts and ignores, so its page leaves them out.
IGNORED = {("know", "lanes_platt_a"), ("know", "lanes_platt_b"), ("know", "lanes_ce_model")}

#: (section, key) -> value
Shipped = Dict[Tuple[str, str], Any]

_HEADING_RE = re.compile(r"^## `\[\[?([a-zA-Z_.]+)\]\]?`")
_ROW_RE = re.compile(r"^\| `([a-z_0-9]+)` \| [^|]+ \| (.+?) \| ")


def built_in_defaults(reference: str) -> Shipped:
    """What the program uses without a file. ``None`` where nothing is set."""
    found: Shipped = {}
    section = ""
    for line in reference.splitlines():
        if heading := _HEADING_RE.match(line):
            section = ALIASES.get(heading[1], heading[1])
        elif section and (row := _ROW_RE.match(line)):
            text = row[2].strip("`")
            try:
                found[section, row[1]] = tomllib.loads(f"v = {text}")["v"]
            except tomllib.TOMLDecodeError:
                found[section, row[1]] = None
    return found


def shipped_defaults(reference: str, toml_text: str) -> Shipped:
    """The same, with what ``cymatix.toml`` sets otherwise."""
    found = built_in_defaults(reference)
    for name, table in tomllib.loads(toml_text).items():
        section = ALIASES.get(name, name)
        if isinstance(table, dict):
            found.update({(section, key): value for key, value in table.items() if (section, key) in found})
    return found


def _git_show(ref: str, path: str) -> str:
    out = subprocess.run(
        ["git", "show", f"{ref}:{path}"],
        cwd=REPO_ROOT, capture_output=True, text=True, encoding="utf-8",
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if out.returncode != 0:
        raise SystemExit(f"git show {ref}:{path} failed: {out.stderr.strip()}")
    return out.stdout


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

    base = shipped_defaults(_git_show(args.base, REFERENCE), _git_show(args.base, "cymatix.toml"))
    head = shipped_defaults((REPO_ROOT / REFERENCE).read_text(encoding="utf-8"),
                            (REPO_ROOT / "cymatix.toml").read_text(encoding="utf-8"))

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
