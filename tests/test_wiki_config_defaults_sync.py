"""Ratchet: wiki/Configuration.md's shipped defaults match the program's.

The wiki's "Every section" table lists each section's keys as backticked
``key = value`` pairs under "Key settings (shipped defaults)". Those values
drift when a PR flips a default and forgets the wiki. This test compares every
``key = <TOML literal>`` in that table with ``cymatix.toml``, and with
``docs/config-reference.md`` where that file does not set the key.

A value that is no TOML literal (prose, unset) is skipped, and keys the table
does not list are not required.
"""

from __future__ import annotations

import re
import sys
import tomllib
from pathlib import Path
from typing import Any, List, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
WIKI_CONFIG = REPO_ROOT / "wiki" / "Configuration.md"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import wiki_drift  # noqa: E402

_HEADER_MARK = "Key settings (shipped defaults)"
_SECTION_RE = re.compile(r"`\[\[?([a-z_]+)\]\]?`")
_PAIR_RE = re.compile(r"`([a-z_][a-z0-9_]*) = ([^`]+)`")
_UNSET = object()


def parse_wiki_default_rows(text: str) -> List[Tuple[str, str]]:
    """Return (section, defaults_cell) for each row of the "Every section" table."""
    rows: List[Tuple[str, str]] = []
    in_table = False
    for line in text.splitlines():
        stripped = line.strip()
        if not in_table:
            if stripped.startswith("|") and _HEADER_MARK in stripped:
                in_table = True
            continue
        if stripped.startswith("|---"):
            continue
        if not stripped.startswith("|"):
            break
        cells = [c.strip() for c in stripped.strip("|").split("|")]
        if len(cells) < 3:
            continue
        m = _SECTION_RE.search(cells[0])
        if m:
            rows.append((m.group(1), "|".join(cells[2:])))
    return rows


def _literal(value_text: str) -> Any:
    """Parse a TOML scalar or empty list; return _UNSET when it is not one."""
    try:
        return tomllib.loads(f"v = {value_text.strip()}")["v"]
    except tomllib.TOMLDecodeError:
        return _UNSET


def check_wiki_defaults(text: str) -> List[str]:
    shipped = wiki_drift.shipped_defaults((REPO_ROOT / wiki_drift.REFERENCE).read_text(encoding="utf-8"),
                                          (REPO_ROOT / "cymatix.toml").read_text(encoding="utf-8"))
    sections = {section for section, _ in shipped}
    rows = parse_wiki_default_rows(text)
    assert rows, f"Could not find the '{_HEADER_MARK}' table in {WIKI_CONFIG.name}"
    failures: List[str] = []
    for name, cell in rows:
        section = wiki_drift.ALIASES.get(name, name)
        if section not in sections:
            continue
        for key, value_text in _PAIR_RE.findall(cell):
            key = wiki_drift.KEY_ALIASES.get(key, key)
            wiki_value = _literal(value_text)
            if wiki_value is _UNSET or (section, key) in wiki_drift.IGNORED:
                continue
            if (section, key) not in shipped:
                failures.append(f"[{section}] {key}: no such setting")
            elif wiki_value != shipped[section, key]:
                failures.append(f"[{section}] {key}: wiki says {value_text.strip()}, "
                                f"shipped default is {shipped[section, key]!r}")
    return failures


def test_parser_reads_every_section_row():
    rows = parse_wiki_default_rows(WIKI_CONFIG.read_text(encoding="utf-8"))
    sections = {s for s, _ in rows}
    assert {"trace", "retrieval", "ingestion", "budget"} <= sections


def test_checker_flags_a_flipped_default():
    text = WIKI_CONFIG.read_text(encoding="utf-8")
    planted = "false" if "`enabled = true`" in next(cell for name, cell in parse_wiki_default_rows(text) if name == "trace") else "true"
    stale = re.sub(
        r"(\|\s*`\[trace\]`.*?)`enabled = (true|false)`",
        lambda m: f"{m.group(1)}`enabled = {planted}`",
        text,
        count=1,
    )
    assert stale != text, "could not plant a stale [trace] enabled value"
    assert any(f.startswith("[trace] enabled") for f in check_wiki_defaults(stale))


def test_wiki_configuration_defaults_match_the_program():
    failures = check_wiki_defaults(WIKI_CONFIG.read_text(encoding="utf-8"))
    assert not failures, (
        "wiki/Configuration.md 'Every section' table disagrees with the shipped "
        "defaults:\n  " + "\n  ".join(failures) + "\nUpdate the wiki row (and the "
        "other pages the wiki-sync skill lists) to the shipped default."
    )
