"""Per-request retrieval profiles: named bundles of query-time knobs.

A caller names a profile on ``POST /context``, ``POST /context/packet`` or the
MCP context tools (``retrieval_profile``). That one request then runs with the
profile's ``[retrieval]`` / ``[budget]`` values, on the same store and Tantivy
sidecar: no re-ingest, no restart, no change for any other request.

Profiles are defined in ``cymatix.toml``::

    [retrieval_profiles.code]
    description = "code and API docs"
    tantivy_meta_boost = 2.0
    rerank_enabled = false

Keys are flat; each belongs to ``[retrieval]`` or ``[budget]`` and must be on
the allowlist below. A key is allowlisted only if every reader of it runs per
query (a store attribute read inside ``query_docs`` or a ``ContextManager``
config read inside ``build_context``). Anything else is refused at config
load: unknown keys, ``[ingestion]`` keys, sidecar-build keys such as
``tantivy_schema``, and ``[retrieval]`` keys that are bound once when the
store is constructed (dense, SPLADE, fusion mode, ...).

How the override binds without touching shared state
----------------------------------------------------
The active override lives in a :class:`contextvars.ContextVar`, which is
per thread (and per asyncio task). ``KnowledgeStore`` declares each
allowlisted attribute (``_fts5_weight``, ``_tantivy_boosts``, ...) as a
:class:`ProfiledKnob` descriptor: assignment in ``__init__`` stores the
construction-time value as before; a read returns the active override's
value when one is set *in the reading thread*, else that stored value. The
store object is never written, so a concurrent request on the same store
keeps its defaults. ``ContextManager.config`` does the same for config
reads: it returns a cached overlaid copy while a profile is active.

Worker threads do not inherit context variables, so the few places that fan
query work out to a pool wrap the callable with :func:`bind_active_profile`.
With no profile active that function returns the callable unchanged, so the
no-profile path is exactly the pre-profile code path.

``default`` always exists and carries no keys: naming it, naming nothing, or
sending an empty string all take the untouched path.
"""
from __future__ import annotations

import contextlib
import contextvars
import dataclasses
import functools
import threading
from dataclasses import dataclass
from typing import Any, Callable, Dict, Iterator, Mapping, Optional, Tuple

DEFAULT_PROFILE = "default"
DESCRIPTION_KEY = "description"

# ``[retrieval]`` key -> the KnowledgeStore attribute that reads it per query
# (None: read only by ContextManager via ``self.config.retrieval``). The three
# tantivy boosts share one store tuple; see ``_TANTIVY_INDEX``.
QUERY_TIME_RETRIEVAL_KEYS: Dict[str, Optional[str]] = {
    "rrf_k": "_rrf_k",
    "fts5_weight": "_fts5_weight",
    "tag_exact_weight": "_tag_exact_weight",
    "tag_prefix_weight": "_tag_prefix_weight",
    "lex_anchor_weight": "_lex_anchor_weight",
    "harmonic_weight": "_harmonic_weight",
    "pki_weight": "_pki_weight",
    "sema_boost_weight": "_sema_boost_weight",
    "entity_graph_weight": "_entity_graph_weight",
    "dense_weight": "_dense_weight",
    "fts5_candidate_depth": "_fts5_candidate_depth",
    "filing_scope_enabled": "_filing_scope_enabled",
    "long_query_fts5_fallback": "_long_query_fts5_fallback",
    "long_query_fts5_min_terms": "_long_query_fts5_min_terms",
    "rerank_enabled": "_rerank_enabled",
    "rerank_depth": "_rerank_depth",
    "rerank_model": "_rerank_model",
    "rerank_pair_text": "_rerank_pair_text",
    "rerank_cascade_depths": "_rerank_cascade_depths",
    "rerank_cascade_tau": "_rerank_cascade_tau",
    "rerank_combinator": "_rerank_combinator",
    "rerank_band_delta": "_rerank_band_delta",
    "rerank_tier_weight": "_rerank_tier_weight",
    "tantivy_exact_boost": "_tantivy_boosts",
    "tantivy_stem_boost": "_tantivy_boosts",
    "tantivy_meta_boost": "_tantivy_boosts",
    # ContextManager resolves these per query from the stage-0 class; they
    # win over the store-level rerank_enabled / rerank_combinator.
    "rerank_enabled_by_class": None,
    "rerank_combinator_by_class": None,
}

# ``[budget]`` keys ContextManager reads inside ``build_context``.
QUERY_TIME_BUDGET_KEYS = frozenset({
    "max_genes_per_turn",
    "expression_tokens",
    "min_delivered_docs",
    "tier_seat_floor_enabled",
    "tight_packet_enabled",
})

_TANTIVY_INDEX = {"tantivy_exact_boost": 0, "tantivy_stem_boost": 1, "tantivy_meta_boost": 2}

# Store attributes that become ProfiledKnob descriptors on KnowledgeStore.
PROFILED_STORE_ATTRS: Tuple[str, ...] = tuple(sorted(
    {a for a in QUERY_TIME_RETRIEVAL_KEYS.values() if a is not None}
))
_ATTR_TO_KEY: Dict[str, str] = {
    a: k for k, a in QUERY_TIME_RETRIEVAL_KEYS.items()
    if a is not None and a != "_tantivy_boosts"
}


class ProfileError(ValueError):
    """A retrieval profile is malformed, or a request named an unknown one."""

    def __init__(self, message: str, allowed: Optional[Tuple[str, ...]] = None):
        super().__init__(message)
        self.allowed = allowed


# ── Validation ────────────────────────────────────────────────────────


def _coerce(key: str, value: Any, base: Any, profile: str) -> Any:
    """Coerce a TOML value to the type of the section field's base value."""
    where = f"[retrieval_profiles.{profile}] {key}"
    if isinstance(base, bool):
        if not isinstance(value, bool):
            raise ProfileError(f"{where} must be a bool, got {value!r}")
        return value
    if isinstance(base, int):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ProfileError(f"{where} must be an int, got {value!r}")
        return int(value)
    if isinstance(base, float):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ProfileError(f"{where} must be a number, got {value!r}")
        return float(value)
    if isinstance(base, str):
        if not isinstance(value, str):
            raise ProfileError(f"{where} must be a string, got {value!r}")
        return value
    if isinstance(base, (list, tuple)):
        if not isinstance(value, (list, tuple)):
            raise ProfileError(f"{where} must be a list, got {value!r}")
        return list(value)
    if isinstance(base, dict):
        if not isinstance(value, dict):
            raise ProfileError(f"{where} must be a table, got {value!r}")
        return dict(value)
    raise ProfileError(f"{where}: unsupported type for {value!r}")  # pragma: no cover


def _section_of(key: str) -> Optional[str]:
    if key in QUERY_TIME_RETRIEVAL_KEYS:
        return "retrieval"
    if key in QUERY_TIME_BUDGET_KEYS:
        return "budget"
    return None


def _known_elsewhere(key: str) -> Optional[str]:
    """Name the section a non-allowlisted but real key belongs to, if any."""
    from ..config import BudgetConfig, IngestionConfig, RetrievalConfig

    for section, cls in (("retrieval", RetrievalConfig), ("budget", BudgetConfig),
                         ("ingestion", IngestionConfig)):
        if key in {f.name for f in dataclasses.fields(cls)}:
            return section
    return None


def validate_profile(name: str, raw: Mapping[str, Any], base_cfg) -> Dict[str, Any]:
    """Validate one profile table; return the coerced plain dict."""
    if not isinstance(name, str) or not name.strip():
        raise ProfileError("retrieval profile names must be non-empty strings")
    if not isinstance(raw, Mapping):
        raise ProfileError(f"[retrieval_profiles.{name}] must be a table")
    out: Dict[str, Any] = {}
    for key, value in raw.items():
        if key == DESCRIPTION_KEY:
            if not isinstance(value, str):
                raise ProfileError(f"[retrieval_profiles.{name}] description must be a string")
            out[key] = value
            continue
        section = _section_of(key)
        if section is None:
            home = _known_elsewhere(key)
            if home is None:
                raise ProfileError(f"[retrieval_profiles.{name}] unknown key {key!r}")
            raise ProfileError(
                f"[retrieval_profiles.{name}] {key!r} is not a per-request knob "
                f"([{home}] {key} is read at ingest, store construction or sidecar "
                "build); allowed keys: "
                + ", ".join(sorted([*QUERY_TIME_RETRIEVAL_KEYS, *QUERY_TIME_BUDGET_KEYS]))
            )
        base = getattr(getattr(base_cfg, section), key)
        out[key] = _coerce(key, value, base, name)
    if "rerank_combinator" in out:
        # The store validates this at construction; a profile bypasses that.
        from .rerank_combinators import VALID_COMBINATORS

        if out["rerank_combinator"] not in VALID_COMBINATORS:
            raise ProfileError(
                f"[retrieval_profiles.{name}] rerank_combinator must be one of "
                f"{VALID_COMBINATORS}, got {out['rerank_combinator']!r}"
            )
    if name == DEFAULT_PROFILE and set(out) - {DESCRIPTION_KEY}:
        raise ProfileError(
            "[retrieval_profiles.default] is reserved for the shipped defaults "
            "and cannot set knobs; name the profile something else"
        )
    # Let the sections' own __post_init__ validation judge the values.
    try:
        RetrievalOverride.from_mapping(name, out).overlay(base_cfg)
    except ProfileError:
        raise
    except (TypeError, ValueError) as exc:
        raise ProfileError(f"[retrieval_profiles.{name}] {exc}") from exc
    return out


def parse_retrieval_profiles(raw: Mapping[str, Any], base_cfg) -> Dict[str, Dict[str, Any]]:
    """Validate the ``[retrieval_profiles]`` table. ``default`` is always present."""
    if not isinstance(raw, Mapping):
        raise ProfileError("[retrieval_profiles] must be a table of tables")
    parsed: Dict[str, Dict[str, Any]] = {DEFAULT_PROFILE: {}}
    for name, body in raw.items():
        parsed[name] = validate_profile(name, body, base_cfg)
    return parsed


# ── The override ──────────────────────────────────────────────────────


@dataclass(frozen=True)
class RetrievalOverride:
    """An immutable bundle of query-time values for one named profile."""

    name: str
    retrieval: Tuple[Tuple[str, Any], ...] = ()
    budget: Tuple[Tuple[str, Any], ...] = ()

    @classmethod
    def from_mapping(cls, name: str, values: Mapping[str, Any]) -> "RetrievalOverride":
        """Build from an already-validated flat mapping (description ignored)."""
        r, b = [], []
        for key, value in values.items():
            if key == DESCRIPTION_KEY:
                continue
            section = _section_of(key)
            if section is None:
                raise ProfileError(f"retrieval profile {name!r}: key {key!r} is not allowlisted")
            (r if section == "retrieval" else b).append((key, value))
        return cls(name=name, retrieval=tuple(sorted(r)), budget=tuple(sorted(b)))

    def resolve_store(self, attr: str, base: Any) -> Any:
        """The value a store attribute reads while this override is active."""
        if attr == "_tantivy_boosts":
            boosts = list(base)
            hit = False
            for key, value in self.retrieval:
                idx = _TANTIVY_INDEX.get(key)
                if idx is not None:
                    boosts[idx] = float(value)
                    hit = True
            return tuple(boosts) if hit else base
        key = _ATTR_TO_KEY.get(attr)
        for k, value in self.retrieval:
            if k == key:
                if attr == "_rerank_cascade_depths":
                    return tuple(int(d) for d in value)
                return value
        return base

    def overlay(self, base_cfg):
        """A copy of ``base_cfg`` with this profile's values applied (cached)."""
        return _overlay_cached(base_cfg, self)

    @property
    def _cache_key(self) -> str:
        return repr((self.name, self.retrieval, self.budget))


_OVERLAY_LOCK = threading.Lock()
_OVERLAY_CACHE: Dict[Tuple[int, str], Tuple[Any, Any]] = {}
_OVERLAY_CACHE_MAX = 64


def _overlay_cached(base_cfg, ov: RetrievalOverride):
    key = (id(base_cfg), ov._cache_key)
    with _OVERLAY_LOCK:
        hit = _OVERLAY_CACHE.get(key)
        if hit is not None and hit[0] is base_cfg:
            return hit[1]
    cfg = base_cfg
    if ov.retrieval:
        cfg = dataclasses.replace(
            cfg, retrieval=dataclasses.replace(base_cfg.retrieval, **dict(ov.retrieval)))
    if ov.budget:
        cfg = dataclasses.replace(
            cfg, budget=dataclasses.replace(base_cfg.budget, **dict(ov.budget)))
    with _OVERLAY_LOCK:
        if len(_OVERLAY_CACHE) >= _OVERLAY_CACHE_MAX:
            _OVERLAY_CACHE.clear()
        _OVERLAY_CACHE[key] = (base_cfg, cfg)  # holds base so its id is not reused
    return cfg


def resolve_profile(cfg, name: Optional[str]) -> Optional[RetrievalOverride]:
    """Map a request's profile name to an override; ``None`` = untouched path.

    Raises :class:`ProfileError` (carrying ``allowed``) for an unknown name.
    """
    if name is None:
        return None
    if not isinstance(name, str):
        raise ProfileError("retrieval_profile must be a string",
                           allowed=tuple(sorted(_profiles_of(cfg))))
    name = name.strip()
    if not name or name == DEFAULT_PROFILE:
        return None
    table = _profiles_of(cfg)
    if name not in table:
        raise ProfileError(f"unknown retrieval_profile {name!r}", allowed=tuple(sorted(table)))
    ov = RetrievalOverride.from_mapping(name, table[name])
    if not ov.retrieval and not ov.budget:
        return None
    return ov


def _profiles_of(cfg) -> Dict[str, Dict[str, Any]]:
    table = getattr(cfg, "retrieval_profiles", None) or {}
    return {DEFAULT_PROFILE: {}, **table}


def describe_profiles(cfg) -> Dict[str, str]:
    """``{name: description}`` for every configured profile."""
    return {
        name: str(body.get(DESCRIPTION_KEY, "")) if name != DEFAULT_PROFILE
        else str(body.get(DESCRIPTION_KEY, "shipped defaults (no override)"))
        for name, body in sorted(_profiles_of(cfg).items())
    }


# ── Activation ────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Active:
    override: RetrievalOverride
    base_config: Any = None
    config: Any = None


_ACTIVE: "contextvars.ContextVar[Optional[_Active]]" = contextvars.ContextVar(
    "cymatix_retrieval_profile", default=None,
)


def active_profile() -> Optional[RetrievalOverride]:
    act = _ACTIVE.get()
    return act.override if act is not None else None


@contextlib.contextmanager
def use_retrieval_profile(
    override: Optional[RetrievalOverride], base_config=None,
) -> Iterator[None]:
    """Activate ``override`` in the current thread for the ``with`` body.

    ``base_config``: the ContextManager's configured ``CymatixConfig``; when
    given, ``ContextManager.config`` returns the overlaid copy meanwhile.
    ``None`` override is a no-op (the untouched path).
    """
    if override is None:
        yield
        return
    act = _Active(
        override=override,
        base_config=base_config,
        config=override.overlay(base_config) if base_config is not None else None,
    )
    token = _ACTIVE.set(act)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def overlaid_config(base_config):
    """``base_config``, or its profile overlay when one is active for it."""
    act = _ACTIVE.get()
    if act is None or act.config is None or act.base_config is not base_config:
        return base_config
    return act.config


def bind_active_profile(fn: Callable) -> Callable:
    """Carry the current thread's active profile into ``fn`` on a worker thread.

    Only the profile is carried, not the whole context (request timing and
    measurement captures deliberately stay out of pool workers). With no
    profile active, ``fn`` is returned unchanged.
    """
    act = _ACTIVE.get()
    if act is None:
        return fn

    @functools.wraps(fn)
    def run(*args, **kwargs):
        token = _ACTIVE.set(act)
        try:
            return fn(*args, **kwargs)
        finally:
            _ACTIVE.reset(token)

    return run


def delivery_session_id(session_id: Optional[str]) -> Optional[str]:
    """Session key for delivery elision under the active profile.

    Deliveries made under a named profile are logged and looked up under
    ``<session_id>@profile:<name>``, so a retry under another profile is not
    elided by what the default (or another) profile already delivered. With
    no profile active the session id is returned unchanged.
    """
    act = _ACTIVE.get()
    if session_id is None or act is None:
        return session_id
    return f"{session_id}@profile:{act.override.name}"


# ── Store descriptor ──────────────────────────────────────────────────


class ProfiledKnob:
    """Data descriptor: the stored value, unless the active profile overrides it."""

    __slots__ = ("attr", "slot")

    def __init__(self, attr: str):
        self.attr = attr
        self.slot = "_knob_base" + attr

    def __get__(self, obj, objtype=None):
        if obj is None:
            return self
        try:
            base = obj.__dict__[self.slot]
        except KeyError:
            raise AttributeError(self.attr) from None
        act = _ACTIVE.get()
        if act is None:
            return base
        return act.override.resolve_store(self.attr, base)

    def __set__(self, obj, value) -> None:
        obj.__dict__[self.slot] = value

    def __delete__(self, obj) -> None:
        obj.__dict__.pop(self.slot, None)


def install_profiled_knobs(cls: type) -> type:
    """Declare every allowlisted store attribute on ``cls`` as a ProfiledKnob."""
    for attr in PROFILED_STORE_ATTRS:
        setattr(cls, attr, ProfiledKnob(attr))
    return cls
