"""Ratchet: wiki/Configuration.md's shipped defaults match config.py.

The wiki's "Every section" table lists each section's keys as backticked
``key = value`` pairs under "Key settings (shipped defaults)". Those values
drift when a PR flips a dataclass default and forgets the wiki (the packet
trace flip in #592 left the table saying ``enabled = false``). This test
parses every ``key = <TOML literal>`` span in that table and compares it with
the default of the matching ``config.py`` dataclass field.

Lenient on purpose: a span whose value is not a TOML literal (prose, unset,
"6 coefficients") is skipped, and keys the table does not list are not
required. It fails on a listed key that is not a field, or a listed value
that differs from the field's default.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import re
import sys
import tomllib
from pathlib import Path
from typing import Any, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
WIKI_CONFIG = REPO_ROOT / "wiki" / "Configuration.md"

sys.path.insert(0, str(REPO_ROOT / "scripts"))
import gen_config_reference as gen  # noqa: E402

_HEADER_MARK = "Key settings (shipped defaults)"
_SECTION_RE = re.compile(r"`\[\[?([a-z_]+)\]\]?`")
_PAIR_RE = re.compile(r"`([a-z_][a-z0-9_]*) = ([^`]+)`")
_UNSET = object()


def _config_module():
    return gen.load_config_module()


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


def _field_default(field: dataclasses.Field) -> Any:
    if field.default is not dataclasses.MISSING:
        return field.default
    if field.default_factory is not dataclasses.MISSING:  # type: ignore[misc]
        return field.default_factory()  # type: ignore[misc]
    return _UNSET


def _class_for(module, section: str) -> Optional[type]:
    canonical = module._SECTION_ALIASES.get(section, section)
    class_name = gen.SECTION_TO_CLASS.get(canonical)
    return getattr(module, class_name) if class_name else None


def _shipped_toml() -> dict:
    with open(REPO_ROOT / "cymatix.toml", "rb") as fh:
        return tomllib.load(fh)


def _shipped_value(shipped: dict, module, canonical: str, field_name: str,
                   field: dataclasses.Field) -> Any:
    """The value a fresh install runs: cymatix.toml's, else the dataclass default."""
    names = [canonical] + [a for a, c in module._SECTION_ALIASES.items() if c == canonical]
    for name in names:
        table = shipped.get(name)
        if isinstance(table, dict) and field_name in table:
            return table[field_name]
    return _field_default(field)


def check_wiki_defaults(text: str) -> List[str]:
    module = _config_module()
    shipped = _shipped_toml()
    rows = parse_wiki_default_rows(text)
    assert rows, f"Could not find the '{_HEADER_MARK}' table in {WIKI_CONFIG.name}"
    failures: List[str] = []
    for section, cell in rows:
        cls = _class_for(module, section)
        if cls is None:
            continue
        canonical = module._SECTION_ALIASES.get(section, section)
        key_aliases = module._KEY_ALIASES.get(canonical, {})
        fields = {f.name: f for f in dataclasses.fields(cls)}
        for key, value_text in _PAIR_RE.findall(cell):
            wiki_value = _literal(value_text)
            if wiki_value is _UNSET:
                continue
            field_name = key_aliases.get(key, key)
            if field_name not in fields:
                failures.append(f"[{section}] {key}: not a field on {cls.__name__}")
                continue
            default = _shipped_value(shipped, module, canonical, field_name,
                                     fields[field_name])
            if default is _UNSET:
                continue
            if isinstance(default, float) and isinstance(wiki_value, int):
                wiki_value = float(wiki_value)
            if wiki_value != default:
                failures.append(
                    f"[{section}] {key}: wiki says {value_text.strip()}, "
                    f"shipped default (cymatix.toml, else config.py) is {default!r}"
                )
    return failures


def test_parser_reads_every_section_row():
    rows = parse_wiki_default_rows(WIKI_CONFIG.read_text(encoding="utf-8"))
    sections = {s for s, _ in rows}
    assert {"trace", "retrieval", "ingestion", "budget"} <= sections


def test_checker_flags_a_flipped_default():
    text = WIKI_CONFIG.read_text(encoding="utf-8")
    module = _config_module()
    trace_default = module.TraceConfig().enabled
    planted = "false" if trace_default else "true"
    stale = re.sub(
        r"(\|\s*`\[trace\]`.*?)`enabled = (true|false)`",
        lambda m: f"{m.group(1)}`enabled = {planted}`",
        text,
        count=1,
    )
    assert stale != text, "could not plant a stale [trace] enabled value"
    assert any(f.startswith("[trace] enabled") for f in check_wiki_defaults(stale))


def test_wiki_configuration_defaults_match_config_py():
    failures = check_wiki_defaults(WIKI_CONFIG.read_text(encoding="utf-8"))
    assert not failures, (
        "wiki/Configuration.md 'Every section' table disagrees with config.py "
        "defaults:\n  " + "\n  ".join(failures) + "\nUpdate the wiki row (and the "
        "other pages the wiki-sync skill lists) to the shipped default."
    )
