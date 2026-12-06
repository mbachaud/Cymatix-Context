"""Model-free parent-folder entity + period scoping for multi-page filings & tables.

Multi-page PDFs, SEC filings (e.g. ``CORNING_2022_10K/page_0042.txt``), and
exported spreadsheets typically put the company/entity name and fiscal period in
the parent directory or document filename rather than repeating it on every
table page. Flat BM25 then confuses identical table phrasing across dozens of
unrelated filings.

This module builds a lightweight cached index of distinct parent-folder paths
in a ``KnowledgeStore`` and, when a query contains a crisp entity + period
match (1..max_folders folders), returns the ``gene_id`` set of those folders
using ``idx_genes_source`` so BM25 ranks pages *within* the right filing(s).
Zero hardcoded company names; gracefully returns ``None`` whenever no crisp
folder match exists.
"""
from __future__ import annotations

import os
import re
from typing import Dict, List, Optional, Set, Tuple

_YEAR_RE = re.compile(r"\b(?:fy\s*['\"]?(\d{2,4})|(20\d{2}|19\d{2}))\b", re.IGNORECASE)
_WORD_RE = re.compile(r"[a-z0-9]+", re.IGNORECASE)
_GENERIC_FOLDER_WORDS = frozenset({
    "10k", "10q", "8k", "20f", "annual", "report", "filing", "earnings",
    "statement", "financial", "corpus", "sources", "docs", "data", "files",
    "page", "pages", "sheet", "sheets", "table", "tables", "fy", "q1", "q2", "q3", "q4",
})


def _extract_years(text: str) -> Set[str]:
    years: Set[str] = set()
    for m in _YEAR_RE.finditer(text):
        y = m.group(1) or m.group(2)
        if not y:
            continue
        if len(y) == 2:
            yi = int(y)
            years.add(str(2000 + yi if yi < 50 else 1900 + yi))
        elif len(y) == 4:
            years.add(y)
    return years


def _normalize_alnum(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", text.lower())


class ParentFolderIndex:
    """Cached parent-directory token index for one SQLite store."""

    def __init__(self, entries: List[Tuple[str, Set[str], Set[str], str]]):
        # Each entry: (prefix_with_sep, entity_tokens, years, joined_entity_key)
        self.entries = entries

    @classmethod
    def from_store(cls, store) -> "ParentFolderIndex":
        rows = store.read_conn.execute(
            "SELECT DISTINCT source_id FROM genes WHERE source_id IS NOT NULL AND source_id != ''"
        ).fetchall()
        parents: Dict[str, str] = {}
        for r in rows:
            src = str(r[0])
            sep = "\\" if "\\" in src else "/"
            if sep not in src:
                continue
            parent = src.rsplit(sep, 1)[0]
            if parent in parents:
                continue
            folder_name = parent.rsplit(sep, 1)[-1]
            parents[parent] = parent + sep
        entries: List[Tuple[str, Set[str], Set[str], str]] = []
        for parent, prefix in parents.items():
            sep = "\\" if "\\" in parent else "/"
            fname = parent.rsplit(sep, 1)[-1]
            toks = [t.lower() for t in _WORD_RE.findall(fname)]
            years = {t for t in toks if len(t) == 4 and t.isdigit() and t.startswith(("19", "20"))}
            ent_toks = {t for t in toks if t not in years and t not in _GENERIC_FOLDER_WORDS and len(t) >= 2}
            joined = "".join(t for t in toks if t not in years and t not in _GENERIC_FOLDER_WORDS)
            if ent_toks:
                entries.append((prefix, ent_toks, years, joined))
        return cls(entries)

    def match_prefixes(self, query: str, *, max_folders: int = 8) -> Optional[List[str]]:
        """Return matching parent-folder prefixes when query crisply identifies 1..max_folders."""
        if not query or not self.entries:
            return None
        q_years = _extract_years(query)
        q_words = [w.lower() for w in _WORD_RE.findall(query)]
        q_word_set = set(q_words)
        # Also build 2-gram and 3-gram concatenated keys for folders like "americanwaterworks" or "bestbuy"
        q_ngrams = set(q_word_set)
        for n in (2, 3):
            for i in range(len(q_words) - n + 1):
                q_ngrams.add("".join(q_words[i:i + n]))

        scored: List[Tuple[int, str]] = []
        for prefix, ent_toks, f_years, joined in self.entries:
            # Entity match: either joined folder entity appears in query n-grams,
            # OR all entity tokens of the folder appear in the query words.
            ent_hit = (len(joined) >= 2 and joined in q_ngrams) or (
                bool(ent_toks) and ent_toks.issubset(q_word_set)
            )
            if not ent_hit:
                continue
            if q_years and f_years:
                if f_years & q_years:
                    scored.append((3, prefix))  # exact entity + year match
                else:
                    scored.append((1, prefix))  # right company, different year
            else:
                scored.append((2, prefix))      # entity match, no year constraint

        if not scored:
            return None
        best_tier = max(s for s, _ in scored)
        # If query named a year and we have exact entity+year hits, keep only those;
        # otherwise keep the entity hits (bounded by max_folders).
        chosen = [p for s, p in scored if s == best_tier]
        if 1 <= len(chosen) <= max_folders:
            return chosen
        return None


def resolve_filing_scope_gene_ids(store, query: str, *, max_folders: int = 8) -> Optional[Set[str]]:
    """Return gene_ids inside matched filing folder(s), or None if no crisp match."""
    idx = getattr(store, "_parent_folder_index", None)
    if idx is None:
        idx = ParentFolderIndex.from_store(store)
        store._parent_folder_index = idx
    prefixes = idx.match_prefixes(query, max_folders=max_folders)
    if not prefixes:
        return None
    gids: Set[str] = set()
    cur = store.read_conn.cursor()
    try:
        for p in prefixes:
            # Range scan on idx_genes_source: prefix <= source_id < prefix + '\uffff'
            for row in cur.execute(
                "SELECT gene_id FROM genes WHERE source_id >= ? AND source_id < ?",
                (p, p + "\uffff"),
            ).fetchall():
                gids.add(str(row[0]))
    finally:
        cur.close()
    return gids if gids else None
