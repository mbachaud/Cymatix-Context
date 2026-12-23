"""Opt-in record of what every retrieval stage produced, for comparing engines.

Unlike :mod:`.measurement`, which keeps counts and gold ids only, this holds
whole ranked lists and text hashes, so it is never on by default and the server
serves it only when ``CYMATIX_STAGE_DUMP=1``. Stage names and value shapes:
``docs/specs/2026-12-23-rust-phase-0-answer-key-plan.md``, task 3. A stage that
did not run is absent.
"""
from __future__ import annotations

import functools
import hashlib
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any, Callable, Collection, Dict, Iterable, Iterator, List, Mapping, Optional, Tuple

VERSION = 1

_active: ContextVar["StageDump | None"] = ContextVar("stage_dump", default=None)


class StageDump:
    """``only`` limits recording to the named stages (None = every stage)."""

    def __init__(self, only: Optional[Collection[str]] = None):
        self._only = None if only is None else frozenset(only)
        self._stages: Dict[str, Any] = {}

    def wants(self, stage: str) -> bool:
        return self._only is None or stage in self._only

    def put(self, stage: str, value: Any) -> None:
        if self.wants(stage):
            self._stages[stage] = value

    def put_pairs(self, stage: str, pairs: Iterable[Tuple[str, float]]) -> None:
        """Pairs in the order given."""
        if self.wants(stage):
            self._stages[stage] = [[gid, float(score)] for gid, score in pairs]

    def put_scores(self, stage: str, scores: Mapping[str, float]) -> None:
        """A score map, best first, ties by gene_id."""
        self.put_pairs(stage, sorted(scores.items(), key=lambda kv: (-kv[1], kv[0])))

    def as_dict(self) -> dict:
        return {"version": VERSION, "stages": dict(self._stages), "order": list(self._stages)}


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()


@contextmanager
def dump_stages(only: Optional[Collection[str]] = None) -> Iterator[StageDump]:
    dump = StageDump(only)
    token = _active.set(dump)
    try:
        yield dump
    finally:
        _active.reset(token)


def current_dump() -> Optional[StageDump]:
    return _active.get()


def bind_dump(fn: Callable) -> Callable:
    """Carry the active dump into ``fn`` on a thread that does not inherit context."""
    dump = _active.get()
    if dump is None:
        return fn

    @functools.wraps(fn)
    def run(*args, **kwargs):
        token = _active.set(dump)
        try:
            return fn(*args, **kwargs)
        finally:
            _active.reset(token)

    return run


def record_tiers(fuser: Any, dump: StageDump) -> None:
    """Record each tier handed to ``fuser``, in the order the fuser ranks it.

    Not the order given: that depends on whether the native kernels ran, and
    the fuser sorts by ``(-score, gene_id)`` before it uses the list.
    """
    add_tier = fuser.add_tier

    def recording(name: str, ranked: List[Tuple[str, float]], weight: float = 1.0):
        dump.put_pairs(f"tier.{name}", sorted(ranked, key=lambda kv: (-kv[1], kv[0])))
        return add_tier(name, ranked, weight=weight)

    fuser.add_tier = recording


#: Stages that need the full tag tiers in Python, i.e. no compact mode.
FULL_TIER_STAGES = ("tier.tag_exact", "tier.tag_prefix", "tier.lex_anchor")
