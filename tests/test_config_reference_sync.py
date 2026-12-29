"""Every setting that CLAUDE.md names in its table of settings exists.

``docs/config-reference.md`` lists them all. The program writes it, and a test
in ``rust/cymatix-core/src/config/reference.rs`` fails when it is out of date.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import List, Set, Tuple

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import wiki_drift  # noqa: E402

CLAUDE_MD = REPO_ROOT / "CLAUDE.md"

_ROW_RE = re.compile(r"^\|\s*`\[([a-zA-Z_]+)\]`\s*\|(.*)\|\s*$")
_BACKTICK_BARE_IDENT_RE = re.compile(r"`([a-z_][a-z0-9_]*)`")
_LEADING_IDENT_RE = re.compile(r"^[a-z_][a-z0-9_]*")


def parse_claude_md_config_rows(text: str) -> List[Tuple[str, str]]:
    """Extract (section, cell_text) pairs from CLAUDE.md's Configuration table.

    Locates the table by its header row (`| Section | Key settings |`) so
    we don't accidentally scan unrelated tables (package structure, HTTP
    endpoints, etc.) elsewhere in the file.
    """
    rows: List[Tuple[str, str]] = []
    in_table = False
    for line in text.splitlines():
        stripped = line.strip()
        if not in_table:
            if stripped.startswith("| Section") and "Key settings" in stripped:
                in_table = True
            continue
        if stripped.startswith("|---"):
            continue
        m = _ROW_RE.match(stripped)
        if m:
            rows.append((m.group(1), m.group(2).strip()))
            continue
        # First non-matching, non-empty-table-row line ends the table.
        break
    return rows


def _top_level_comma_split(text: str) -> List[str]:
    """Split on commas that are not nested inside ( ) or [ ] groups."""
    parts: List[str] = []
    depth = 0
    current: List[str] = []
    for ch in text:
        if ch in "([":
            depth += 1
            current.append(ch)
        elif ch in ")]":
            depth = max(0, depth - 1)
            current.append(ch)
        elif ch == "," and depth == 0:
            parts.append("".join(current))
            current = []
        else:
            current.append(ch)
    parts.append("".join(current))
    return parts


def extract_candidate_keys(cell_text: str) -> Set[str]:
    """Best-effort extraction of config key names from a CLAUDE.md cell.

    Lenient by design (false negatives -- missed keys -- are fine; false
    positives that would fail the ratchet on prose are not):

    - Any backticked bare lowercase identifier anywhere in the cell (e.g.
      `` `enabled` ``) -- this is the "backticked key names" convention
      the task asked for.
    - The leading identifier of each top-level comma-separated segment
      (parens/brackets don't count as top-level commas), e.g. in
      "model, backend (`"ollama"` / ...), timeout" the segments are
      "model", "backend (...)", "timeout" and the leading identifiers are
      model / backend / timeout. Segments that start with capitalized
      prose ("Rule-based query classifier: ...") are skipped because the
      identifier regex requires a lowercase start.
    """
    candidates: Set[str] = set()
    for m in _BACKTICK_BARE_IDENT_RE.finditer(cell_text):
        candidates.add(m.group(1))
    for segment in _top_level_comma_split(cell_text):
        segment = segment.strip().lstrip("`").strip()
        m = _LEADING_IDENT_RE.match(segment)
        if m:
            candidates.add(m.group(0))
    return candidates


def test_claude_md_config_table_keys_exist():
    known = wiki_drift.built_in_defaults((REPO_ROOT / wiki_drift.REFERENCE).read_text(encoding="utf-8"))
    sections = {section for section, _ in known}
    rows = parse_claude_md_config_rows(CLAUDE_MD.read_text(encoding="utf-8"))
    assert rows, "Could not locate CLAUDE.md's `| Section | Key settings |` config table"
    unknown = [f"[{section}] {key}" for section, cell in rows if section in sections
               for key in sorted(extract_candidate_keys(cell)) if (section, key) not in known]
    assert not unknown, f"CLAUDE.md names settings that do not exist: {unknown}"
