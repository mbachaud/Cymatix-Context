"""Plugin API: the contract between cymatix-context and optional add-ons.

A plugin is any object with ``name``, ``version`` and ``requires_core``
attributes. Every hook below is optional; the loader calls a hook only if the
plugin defines it. An add-on package advertises itself through the
``cymatix.plugins`` entry-point group; the entry-point value is a zero-argument
factory that returns a plugin object.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple, runtime_checkable


@dataclass(frozen=True)
class MenuItem:
    """One entry a plugin contributes to a host menu (e.g. the tray)."""

    id: str
    label: str
    enabled: bool = True


@dataclass(frozen=True)
class Panel:
    """A named block of content; ``render`` returns an HTML fragment."""

    id: str
    title: str
    render: Callable[[], str]


@dataclass(frozen=True)
class ServiceSpec:
    """A long-running helper process a plugin asks the host to supervise."""

    name: str
    argv: List[str]
    env: Optional[Dict[str, str]] = None


@dataclass(frozen=True)
class Principal:
    """Verified caller identity attached to a request by an auth plugin."""

    subject: str
    org_id: Optional[str] = None
    party_id: Optional[str] = None
    participant_id: Optional[str] = None
    agent_id: Optional[str] = None
    roles: Tuple[str, ...] = ()
    scopes: Tuple[str, ...] = ()
    auth_method: str = "anonymous"
    attributes: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class AuthzDecision:
    """Result of an authorization plugin hook."""

    allowed: bool
    reason: str = ""
    status_code: int = 403
    obligations: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class QueryScope:
    """Fail-closed retrieval scope enforced across store queries and doc fetches."""

    org_id: Optional[str] = None
    party_id: Optional[str] = None
    participant_id: Optional[str] = None
    allowed_acl_tags: Optional[Tuple[str, ...]] = None
    allow_unattributed: bool = True
    denied_source_kinds: Tuple[str, ...] = ()
    deny_all: bool = False

    @property
    def is_unrestricted(self) -> bool:
        return (
            not self.deny_all
            and self.org_id is None
            and self.party_id is None
            and self.participant_id is None
            and self.allowed_acl_tags is None
            and self.allow_unattributed
            and not self.denied_source_kinds
        )

    def intersect(self, other: Optional["QueryScope"]) -> "QueryScope":
        """Return the narrowest scope satisfying both ``self`` and ``other``."""
        if other is None:
            return self
        if self.deny_all or other.deny_all:
            return QueryScope(allow_unattributed=False, deny_all=True)

        def _narrow_id(a: Optional[str], b: Optional[str]) -> Tuple[Optional[str], bool]:
            if a is None:
                return b, False
            if b is None or a == b:
                return a, False
            return None, True

        org_id, org_conflict = _narrow_id(self.org_id, other.org_id)
        party_id, party_conflict = _narrow_id(self.party_id, other.party_id)
        part_id, part_conflict = _narrow_id(self.participant_id, other.participant_id)
        if org_conflict or party_conflict or part_conflict:
            return QueryScope(allow_unattributed=False, deny_all=True)

        if self.allowed_acl_tags is None:
            acl_tags = other.allowed_acl_tags
        elif other.allowed_acl_tags is None:
            acl_tags = self.allowed_acl_tags
        else:
            acl_tags = tuple(sorted(set(self.allowed_acl_tags) & set(other.allowed_acl_tags)))

        denied_kinds = tuple(sorted(set(self.denied_source_kinds) | set(other.denied_source_kinds)))
        return QueryScope(
            org_id=org_id,
            party_id=party_id,
            participant_id=part_id,
            allowed_acl_tags=acl_tags,
            allow_unattributed=self.allow_unattributed and other.allow_unattributed,
            denied_source_kinds=denied_kinds,
            deny_all=False,
        )


@dataclass(frozen=True)
class AuditEvent:
    """Metadata-only security/audit event emitted by the core HTTP surface."""

    event_id: str
    ts: float
    action: str
    outcome: str
    method: str
    path: str
    status_code: int
    principal_subject: Optional[str] = None
    org_id: Optional[str] = None
    party_id: Optional[str] = None
    agent_id: Optional[str] = None
    auth_method: Optional[str] = None
    request_id: Optional[str] = None
    client_ip: Optional[str] = None
    resource_ids: Tuple[str, ...] = ()
    reason: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class IngestDecision:
    """Result of an ingest policy/redaction hook."""

    allowed: bool = True
    reason: str = ""
    content: Optional[str] = None
    metadata_patch: Dict[str, Any] = field(default_factory=dict)


@runtime_checkable
class CymatixPlugin(Protocol):
    """Required attributes. Optional hooks (each may be absent):

    * ``cli_commands() -> dict[str, Callable[[list[str]], int]]``
    * ``services() -> list[ServiceSpec]``
    * ``routes() -> fastapi.APIRouter``
    * ``panels() -> list[Panel]``
    * ``menu() -> list[MenuItem]``
    * ``on_action(action_id: str) -> dict``
    * ``status() -> dict`` with ``level`` in ``{"ok", "warn", "error"}`` and
      ``text: str``
    * ``security_enabled: bool`` (optional attribute/property, defaults ``True``;
      when ``False``, core skips the plugin's security/audit hooks)
    * ``classify_route(method, path) -> Optional[str]`` (optional action override)
    * ``authenticate(request) -> Optional[Principal]`` (sync or async)
    * ``authorize(principal, action, resource) -> AuthzDecision`` (sync or async)
    * ``retrieval_scope(principal, request_meta) -> Optional[QueryScope]`` (sync or async)
    * ``ingest_policy(content, content_type, metadata, principal) -> IngestDecision``
    * ``on_audit_event(event: AuditEvent) -> None``
    * ``server_routes(app_context) -> fastapi.APIRouter``
    """

    name: str
    version: str
    requires_core: str  # PEP 440 specifier, e.g. ">=0.12,<0.13"


__all__ = [
    "AuditEvent",
    "AuthzDecision",
    "CymatixPlugin",
    "IngestDecision",
    "MenuItem",
    "Panel",
    "Principal",
    "QueryScope",
    "ServiceSpec",
]
