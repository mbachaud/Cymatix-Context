"""Rules-only stand-in for the spaCy pipeline (EXPERIMENTAL, opt-in).

Selected with ``CYMATIX_TAGGER_IMPL=rules``. It exists to measure how much
retrieval depends on the statistical tagger before any Rust port: no model,
no POS tags, only regular expressions and word lists. A bed built with it is
a different bed (different tags, entities and codons) from a spaCy bed, so
it is never comparable to spaCy receipts without a paired rebuild.

It implements only the duck-typed doc surface CpuTagger reads:

* ``doc.sents``: spans with ``text``, ``start``, ``end``
* ``doc.ents``: spans with ``text``, ``label_``, ``start``, ``end``
* ``doc.noun_chunks``: spans with ``text`` and ``root.text``

Offsets are character offsets (spaCy uses token offsets); CpuTagger only
compares entity offsets with sentence offsets, so either unit works as long
as both use the same one.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Set

# ── word lists ────────────────────────────────────────────────────────

_ABBREVIATIONS = frozenset({
    "mr", "mrs", "ms", "dr", "prof", "sr", "jr", "st", "inc", "corp", "co",
    "ltd", "llc", "vs", "etc", "e.g", "i.e", "p.m", "a.m", "u.s", "u.k",
    "no", "fig", "approx", "dept", "est", "jan", "feb", "mar", "apr", "jun",
    "jul", "aug", "sep", "sept", "oct", "nov", "dec", "mt", "ft", "gen",
})

# Capitalised words that are not entities on their own (spaCy tags these as
# DATE/TIME/CARDINAL/NORP or not at all).
_NOT_ENTITY = frozenset({
    "i", "i'm", "i've", "i'll", "i'd", "we", "you", "he", "she", "they", "it",
    "the", "a", "an", "this", "that", "these", "those", "my", "our", "your",
    "his", "her", "their", "its", "if", "and", "or", "but", "so", "as", "at",
    "in", "on", "of", "to", "for", "from", "by", "with", "re", "fw", "fwd",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "january", "february", "march", "april", "may", "june", "july",
    "august", "september", "october", "november", "december", "today",
    "tomorrow", "yesterday", "mr", "mrs", "ms", "dr", "am", "pm", "ok", "yes",
    "no", "not", "please", "thanks", "thank", "hi", "hello", "dear", "regards",
    "best", "sincerely", "cheers", "note", "attached", "original", "message",
    "sent", "subject", "cc", "bcc", "to", "from", "date",
})

# Lower-case connectors allowed inside a capitalised run ("Bank of America").
_CONNECTORS = frozenset({"of", "and", "&", "de", "la", "van", "von", "der", "du", "for"})

_DETERMINERS = frozenset({
    "the", "a", "an", "this", "that", "these", "those", "my", "our", "your",
    "his", "her", "their", "its", "some", "any", "each", "every", "no", "all",
})

# Words that break a noun chunk: function words plus very common verbs and
# adverbs (a POS-free approximation of "not part of a noun phrase").
_CHUNK_BREAK = frozenset("""
i me we us you he him she they them it what which who whom whose where when why how
is are was were be been being am do does did done doing have has had having
will would shall should can could may might must ought
and or but nor so yet if then than because while although though unless until since
of to in on at by for with from into onto upon about above below over under between
through during before after against among within without across along around behind
beyond near off out up down via per as like not only also just very too more most less
there here now ever never always often again still already even much many few
get gets got make makes made take takes took go goes went going say says said
see sees saw know knows knew think thinks thought want wants wanted need needs needed
use uses used let lets please thanks thank yes ok hi hello re fw fwd
""".split())

# Common sentence openers that are capitalised only because they start a
# sentence ("Then Jeff Skilling spoke" -> "Jeff Skilling").
_OPENERS = frozenset("""
then also however but so when after before if as while since thanks please
yesterday today tomorrow here there what why how where who which attached per
regarding following unfortunately hopefully meanwhile finally additionally again
all both each many most some our my your their his her its we they you he she
i it this that these those the a an and or not no yes ok just only even still
""".split())

_ORG_SUFFIXES = frozenset({
    "inc", "corp", "corporation", "co", "company", "llc", "ltd", "group",
    "bank", "university", "association", "partners", "holdings", "services",
    "energy", "capital", "trust", "fund", "committee", "commission",
})

# ── regexes ───────────────────────────────────────────────────────────

_TOKEN_RE = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9'&._-]*[A-Za-z0-9])?|[^\sA-Za-z0-9]")
_PARA_RE = re.compile(r"\n[ \t]*\n\s*")
# Candidate sentence end: terminal punctuation (+ closing quotes/brackets)
# followed by whitespace and a sentence-starting character.
_SENT_END_RE = re.compile(r"[.!?]+[\"')\]]*(?=\s+[\"'(\[]?[A-Z0-9])")
_WORD_BEFORE_RE = re.compile(r"([A-Za-z][A-Za-z.]*)$")
_CAP_RE = re.compile(r"^[A-Z][A-Za-z0-9'&.-]*$")
_ACRONYM_RE = re.compile(r"^[A-Z][A-Z0-9&]{1,7}$")
_LOWER_WORD_RE = re.compile(r"(?<![A-Za-z])[a-z][a-z'-]*")
_ALPHA_RE = re.compile(r"^[A-Za-z][A-Za-z0-9'_-]*$")


@dataclass
class _Root:
    text: str


@dataclass
class _Span:
    text: str
    start: int
    end: int
    label_: str = ""
    root: Optional[_Root] = None


@dataclass
class RuleDoc:
    text: str
    sents: List[_Span] = field(default_factory=list)
    ents: List[_Span] = field(default_factory=list)
    noun_chunks: List[_Span] = field(default_factory=list)


class RuleNlp:
    """Callable with spaCy's ``nlp(text) -> doc`` shape."""

    max_length = 200_000

    def __init__(self, patterns: Optional[Sequence[Dict]] = None):
        if patterns is None:
            from .tagger import _build_project_patterns
            patterns = _build_project_patterns()
        # Exact-phrase gazetteer (the EntityRuler stand-in), longest first.
        self._gazetteer: Dict[str, str] = {}
        for p in patterns:
            pat = p.get("pattern")
            if isinstance(pat, str) and pat:
                self._gazetteer.setdefault(pat, p.get("label", "PRODUCT"))
        self._gaz_re = None
        if self._gazetteer:
            alts = sorted(self._gazetteer, key=len, reverse=True)
            self._gaz_re = re.compile(
                r"(?<![A-Za-z0-9])(?:" + "|".join(re.escape(a) for a in alts) + r")(?![A-Za-z0-9])"
            )

    def __call__(self, text: str) -> RuleDoc:
        doc = RuleDoc(text=text)
        if not text or not text.strip():
            return doc
        doc.sents = _split_sentences(text)
        tokens_by_sent = [_tokens(text, s) for s in doc.sents]
        mid_caps = _mid_sentence_capitals(tokens_by_sent)
        lower_words = set(_LOWER_WORD_RE.findall(text))
        gaz = self._gazetteer_hits(text)
        doc.ents = _entities(tokens_by_sent, mid_caps, lower_words, gaz)
        doc.noun_chunks = _noun_chunks(text, tokens_by_sent)
        return doc

    def _gazetteer_hits(self, text: str) -> List[_Span]:
        if self._gaz_re is None:
            return []
        return [
            _Span(m.group(0), m.start(), m.end(), self._gazetteer.get(m.group(0), "PRODUCT"))
            for m in self._gaz_re.finditer(text)
        ]


# ── sentences ─────────────────────────────────────────────────────────

def _split_sentences(text: str) -> List[_Span]:
    cuts: List[int] = []
    for m in _PARA_RE.finditer(text):
        cuts.append(m.start())
    for m in _SENT_END_RE.finditer(text):
        before = _WORD_BEFORE_RE.search(text[max(0, m.start() - 24):m.start() + 1])
        if before and m.group(0).startswith("."):
            word = before.group(1).rstrip(".").lower()
            if word in _ABBREVIATIONS or len(word) == 1:
                continue
        cuts.append(m.end())
    cuts = sorted(set(c for c in cuts if 0 < c < len(text)))

    sents: List[_Span] = []
    prev = 0
    for cut in cuts + [len(text)]:
        _push_sentence(text, prev, cut, sents)
        prev = cut
    return sents


def _push_sentence(text: str, start: int, end: int, out: List[_Span]) -> None:
    chunk = text[start:end]
    stripped = chunk.strip()
    if not stripped:
        return
    lead = len(chunk) - len(chunk.lstrip())
    s = start + lead
    out.append(_Span(stripped, s, s + len(stripped)))


# ── tokens ────────────────────────────────────────────────────────────

@dataclass
class _Tok:
    text: str
    start: int
    end: int
    first: bool  # first word token of its sentence


def _tokens(text: str, sent: _Span) -> List[_Tok]:
    out: List[_Tok] = []
    seen_word = False
    for m in _TOKEN_RE.finditer(text, sent.start, sent.end):
        t = m.group(0)
        is_word = t[0].isalnum()
        out.append(_Tok(t, m.start(), m.end(), is_word and not seen_word))
        seen_word = seen_word or is_word
    return out


def _mid_sentence_capitals(tokens_by_sent: List[List[_Tok]]) -> Set[str]:
    seen: Set[str] = set()
    for toks in tokens_by_sent:
        for tok in toks:
            if not tok.first and _CAP_RE.match(tok.text):
                seen.add(tok.text)
    return seen


# ── entities ──────────────────────────────────────────────────────────

def _is_cap_word(tok: _Tok) -> bool:
    t = tok.text.rstrip(".")
    if not t or t.lower() in _NOT_ENTITY:
        return False
    return bool(_CAP_RE.match(t) or _ACRONYM_RE.match(t))


def _sentence_case(tok: _Tok, mid_caps: Set[str], lower_words: Set[str]) -> bool:
    """True when a sentence-initial capital is just sentence case."""
    word = tok.text.rstrip(".")
    if word in mid_caps or _ACRONYM_RE.match(word):
        return False
    lower = word.lower()
    return lower in _OPENERS or lower in lower_words


def _entities(tokens_by_sent: List[List[_Tok]], mid_caps: Set[str], lower_words: Set[str],
              gaz: List[_Span]) -> List[_Span]:
    ents: List[_Span] = []
    for toks in tokens_by_sent:
        i = 0
        while i < len(toks):
            if not _is_cap_word(toks[i]):
                i += 1
                continue
            j = i + 1
            while j < len(toks) and j - i < 6:
                if _is_cap_word(toks[j]):
                    j += 1
                elif (toks[j].text.lower() in _CONNECTORS and j + 1 < len(toks)
                      and _is_cap_word(toks[j + 1])):
                    j += 2
                else:
                    break
            run = toks[i:j]
            i = j
            # Sentence case: drop a sentence-initial word the doc never
            # capitalises mid-sentence ("Then Jeff Skilling" -> "Jeff Skilling").
            if len(run) > 1 and run[0].first and _sentence_case(run[0], mid_caps, lower_words):
                run = run[1:]
                while run and run[0].text.lower() in _CONNECTORS:
                    run = run[1:]
                if not run:
                    continue
            if len(run) == 1:
                tok = run[0]
                word = tok.text.rstrip(".")
                # A lone capitalised sentence-initial word is usually just
                # sentence case; keep it only when the doc capitalises it
                # mid-sentence too, or it is an acronym.
                if tok.first and (word not in mid_caps and not _ACRONYM_RE.match(word)):
                    continue
                if len(word) < 2:
                    continue
            last = run[-1]
            text = _join(run)
            label = "ORG" if (_ACRONYM_RE.match(run[0].text) or
                              last.text.rstrip(".").lower() in _ORG_SUFFIXES) else "PERSON"
            ents.append(_Span(text, run[0].start, last.end, label))
    # Gazetteer hits win over overlapping heuristic spans (EntityRuler runs
    # before NER in the spaCy pipeline).
    if gaz:
        kept = [e for e in ents if not any(g.start < e.end and e.start < g.end for g in gaz)]
        ents = sorted(kept + gaz, key=lambda e: e.start)
    return ents


def _join(run: List[_Tok]) -> str:
    parts = [run[0].text]
    for prev, tok in zip(run, run[1:]):
        parts.append(" " * (1 if tok.start > prev.end else 0) + tok.text)
    return "".join(parts).rstrip(".") if run[-1].text.endswith(".") and len(run) > 1 else "".join(parts)


# ── noun chunks ───────────────────────────────────────────────────────

def _noun_chunks(text: str, tokens_by_sent: List[List[_Tok]]) -> List[_Span]:
    chunks: List[_Span] = []
    for toks in tokens_by_sent:
        run: List[_Tok] = []
        det: Optional[_Tok] = None
        seq = toks + [None]  # sentinel flushes the last run
        for idx, tok in enumerate(seq):
            word = tok.text if tok is not None else ""
            lower = word.lower()
            nxt = seq[idx + 1] if idx + 1 < len(seq) else None
            # A word right before a determiner is almost never inside the
            # noun phrase ("report shows a loss"): treat it as a break.
            before_det = nxt is not None and nxt.text.lower() in _DETERMINERS
            if tok is not None and _ALPHA_RE.match(word) and lower not in _CHUNK_BREAK \
                    and lower not in _DETERMINERS and not before_det:
                run.append(tok)
                continue
            if run:
                for k in range(0, len(run), 4):
                    piece = run[k:k + 4]
                    first = det if (k == 0 and det is not None) else piece[0]
                    chunks.append(_Span(text[first.start:piece[-1].end], first.start, piece[-1].end,
                                        root=_Root(piece[-1].text)))
                run = []
            det = tok if (tok is not None and lower in _DETERMINERS) else None
    return chunks
