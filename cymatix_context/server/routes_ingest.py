"""Ingest and consolidation routes: /ingest, /consolidate.

Extracted from the monolithic server.py -- NO logic changes.
"""

from __future__ import annotations

import logging
from typing import Optional

from fastapi import Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from ..identity.ownership import Owner
from .helpers import (
    _anonymous_party_id,
    _is_local_operator,
    _local_attribution_defaults,
    _local_timezone,
    _normalize_identity_token,
    build_admin_auth,
    run_store_call,
)
from .security import _PayloadTooLarge

log = logging.getLogger("cymatix.server")

#: Body fields that say who is ingesting.
_IDENTITY_FIELDS = (
    "party_id", "org_id", "participant_id", "participant_handle", "agent_id", "agent_handle",
)


def setup_ingest_routes(app: FastAPI, cymatix, config, registry, **_kw) -> None:
    """Register ingest routes on *app*."""

    # Same opt-in bearer guard as the /admin surface (2026-08-08 audit):
    # /ingest and /consolidate mutate the store, so they share the token.
    # Inert while [server] admin_token = "" (the default).
    _admin_auth = [Depends(build_admin_auth(config))]
    # /ingest bounds an org_admin to its own org below, so org_admin may pass the gate.
    _org_auth = [Depends(build_admin_auth(config, org_scoped=True))]

    @app.post("/ingest", dependencies=_org_auth)
    async def ingest_endpoint(request: Request):
        import time as _time
        cymatix._last_activity_ts = _time.time()

        # A frozen store is read-only: its upserts no-op, so accepting the
        # request would report success for a write that never lands.
        if getattr(cymatix.genome, "read_only", False):
            return JSONResponse(
                {"error": "This knowledge store is frozen (read-only). "
                          "Unfreeze it from the dashboard to ingest."},
                status_code=409,
            )

        try:
            data = await request.json()
        except _PayloadTooLarge:
            raise
        except Exception:
            return JSONResponse(
                {"error": "Request body must be valid JSON"},
                status_code=400,
            )
        if not isinstance(data, dict):
            return JSONResponse(
                {"error": "Request body must be a JSON object"},
                status_code=400,
            )
        content = data.get("content", "")
        content_type = data.get("content_type", "text")
        metadata = data.get("metadata")
        participant_id = data.get("participant_id")
        # Normalised once here so the gene's attribution, the registered
        # party and the /context filter all use the same token (before
        # 2026-12-21 the attribution kept the caller's case while the party
        # registry got the lowercased form).
        party_id = _normalize_identity_token(data.get("party_id"))
        org_id = data.get("org_id")
        agent_id = data.get("agent_id")
        participant_handle = _normalize_identity_token(data.get("participant_handle"))
        agent_handle_override = _normalize_identity_token(data.get("agent_handle"))
        agent_kind = data.get("agent_kind")  # e.g. "claude-code", "gemini"
        local_federation = data.get("local_federation", True)
        authored_tz = data.get("authored_tz") or _local_timezone()

        # Validate content BEFORE federation writes.
        if not isinstance(content, str):
            return JSONResponse(
                {"error": "content must be a string"},
                status_code=400,
            )
        if not content or not content.strip():
            return JSONResponse(
                {"error": "No content provided"},
                status_code=400,
            )

        # Reject binary content declared as text.
        if "\x00" in content:
            return JSONResponse(
                {
                    "error": (
                        "content contains NULL bytes (binary payload declared as "
                        "text). Base64-encode binary content before POSTing."
                    ),
                },
                status_code=400,
            )

        principal = getattr(request.state, "principal", None)
        is_authed = principal is not None and getattr(principal, "auth_method", "anonymous") != "anonymous"
        sec_runtime = getattr(getattr(app, "state", None), "security", None)
        if is_authed:
            roles = set(getattr(principal, "roles", ()) or ())
            p_org = _normalize_identity_token(getattr(principal, "org_id", None))
            if "admin" not in roles and "org_admin" in roles and p_org:
                # org_admin may attribute within its own org only (never another org's
                # org_id, party or participant); only the global admin role is unbounded.
                body_org = _normalize_identity_token(org_id)
                body_party = _normalize_identity_token(party_id)
                if body_org and body_org != p_org:
                    return JSONResponse(
                        {"error": "org_admin may only ingest into its own org"}, status_code=403,
                    )
                own_party = _normalize_identity_token(getattr(principal, "party_id", None))
                if body_party and body_party != own_party:
                    # Fail closed: the party must already exist AND be linked to this
                    # org. An unknown or org-less party would otherwise be claimed into
                    # this org by local_participant (only the global admin may do that).
                    conn = getattr(cymatix.genome, "conn", None)
                    row = await run_store_call(
                        lambda: conn.execute(
                            "SELECT org_id FROM parties WHERE party_id = ?", (body_party,),
                        ).fetchone()
                    ) if conn is not None else None
                    if row is None or not row[0] or row[0] != p_org:
                        return JSONResponse(
                            {"error": "party_id is not a party of the caller's org"}, status_code=403,
                        )
                org_id = p_org
                party_id = body_party or _normalize_identity_token(getattr(principal, "party_id", None))
                participant_id = getattr(principal, "participant_id", None)
                agent_id = getattr(principal, "agent_id", None)
                if not participant_handle and getattr(principal, "subject", None):
                    participant_handle = _normalize_identity_token(principal.subject)
            elif "admin" not in roles:
                # Verified non-global principal unconditionally controls attribution identity
                # (an org_admin without an org_id lands here and is held to its own identity).
                org_id = p_org
                party_id = _normalize_identity_token(getattr(principal, "party_id", None))
                participant_id = getattr(principal, "participant_id", None)
                agent_id = getattr(principal, "agent_id", None)
                if not participant_handle and getattr(principal, "subject", None):
                    participant_handle = _normalize_identity_token(principal.subject)
            else:
                if getattr(principal, "org_id", None) and not org_id:
                    org_id = _normalize_identity_token(principal.org_id)
                if getattr(principal, "party_id", None) and not party_id:
                    party_id = _normalize_identity_token(principal.party_id)
            if sec_runtime is not None and getattr(sec_runtime, "scope_plugins", None):
                if not org_id:
                    return JSONResponse(
                        {"error": "Authenticated principal lacks org_id for scoped ingest"},
                        status_code=403,
                    )
                local_federation = True
                if not party_id and not participant_id:
                    party_id = f"org:{org_id}"

        if sec_runtime is not None and getattr(sec_runtime, "ingest_plugins", None):
            decision = sec_runtime.evaluate_ingest_policy(
                content, str(content_type or "text"), metadata if isinstance(metadata, dict) else None, principal,
            )
            if not decision.allowed:
                request.state.audit_reason = decision.reason or "ingest_policy_denied"
                return JSONResponse(
                    {"error": decision.reason or "Ingest blocked by policy"},
                    status_code=403,
                )
            if decision.content is not None:
                content = decision.content
            if decision.metadata_patch:
                merged_meta = dict(metadata) if isinstance(metadata, dict) else {}
                merged_meta.update(decision.metadata_patch)
                metadata = merged_meta

        if local_federation and not participant_id:
            user_handle, default_device, default_org, agent_handle = (
                _local_attribution_defaults()
            )
            effective_user = participant_handle or user_handle
            # Anonymous callers act as the same party /context filters on
            # (_anonymous_party_id), and so does the admin token; principals
            # verified by a plugin keep the device party.
            effective_party = _normalize_identity_token(party_id) or (
                default_device if is_authed and not _is_local_operator(principal)
                else _anonymous_party_id(config)
            )
            effective_org = _normalize_identity_token(org_id) or default_org
            effective_agent = agent_handle_override or agent_handle

            def _federate(org_id, party_id, participant_id, agent_id):
                """Find or create the 4-layer identity; returns the four ids."""
                # Set first: the party owns the documents even if a step below fails.
                party_id = party_id or effective_party
                try:
                    # 4-layer find-or-create chain.
                    if effective_org:
                        org_id = registry.local_org(effective_org)
                    if effective_user and effective_party:
                        participant_id = registry.local_participant(
                            handle=effective_user,
                            party_id=effective_party,
                            org_id=org_id,
                            timezone=authored_tz,
                        )
                    # Agent layer is optional
                    if effective_agent and participant_id and not agent_id:
                        agent_id = registry.local_agent(
                            handle=effective_agent,
                            participant_id=participant_id,
                            kind=agent_kind,
                        )
                except Exception:
                    log.warning(
                        "OS-level federation failed (user=%s device=%s org=%s agent=%s)",
                        effective_user, effective_party, effective_org, effective_agent,
                        exc_info=True,
                    )
                return org_id, party_id, participant_id, agent_id

            org_id, party_id, participant_id, agent_id = await run_store_call(
                _federate, org_id, party_id, participant_id, agent_id,
            )

        attr_party = party_id
        if participant_id and not attr_party:
            attr_party = await run_store_call(registry.party_of_participant, str(participant_id))
        if not attr_party and org_id:
            attr_party = f"org:{org_id}"
        if not attr_party:
            # Without an owner every party finds the documents. Only a caller
            # that says nothing about who it is may ask for that.
            verified = is_authed and "admin" not in set(getattr(principal, "roles", ()) or ())
            if verified or any(data.get(field) for field in _IDENTITY_FIELDS):
                return JSONResponse(
                    {"error": "The caller's identity does not lead to a party, so nothing was stored. "
                              "Send party_id, or the participant_id that /sessions/register returned."},
                    status_code=400,
                )
        owner = None
        if attr_party:
            owner = Owner(
                attr_party, org_id,
                # A scope plugin may hide unowned documents from this caller.
                reads_unowned=not getattr(sec_runtime, "scope_plugins", None),
            )

        try:
            gene_ids = await cymatix.ingest_async(content, content_type, metadata, owner=owner)
        except Exception as exc:
            log.warning("Ingest failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Ingest failed: {exc}", "gene_ids": [], "count": 0},
                status_code=422,
            )

        request.state.audit_resource_ids = tuple(gene_ids)

        # The ingest recorded the owning party; add who, for whom and when.
        # Never fails the ingest. A text nobody owned stays that way.
        attributed = 0
        if attr_party:
            def _attribute_all() -> int:
                written = 0
                for gid in gene_ids:
                    try:
                        held = registry.get_attribution(gid)
                        if held is None or held.party_id != attr_party:
                            continue
                        result = registry.attribute_gene(
                            gene_id=gid,
                            participant_id=participant_id,
                            party_id=attr_party,
                            org_id=org_id,
                            agent_id=agent_id,
                            authored_tz=authored_tz,
                        )
                        if result is not None:
                            written += 1
                    except Exception:
                        log.warning(
                            "Attribution write failed for gene %s",
                            gid, exc_info=True,
                        )
                return written

            attributed = await run_store_call(_attribute_all)

        response = {"gene_ids": gene_ids, "count": len(gene_ids)}
        if participant_id or party_id or org_id:
            response["attributed"] = attributed
        return response

    @app.post("/consolidate", dependencies=_admin_auth)
    async def consolidate_endpoint():
        """Trigger session memory consolidation."""
        if getattr(cymatix.genome, "read_only", False):
            return JSONResponse(
                {"error": "This knowledge store is frozen (read-only)."},
                status_code=409,
            )
        try:
            gene_ids = await cymatix.consolidate_session_async()
            return {
                "facts_extracted": len(gene_ids),
                "gene_ids": gene_ids,
            }
        except Exception as exc:
            log.warning("Consolidation endpoint failed: %s", exc, exc_info=True)
            return JSONResponse(
                {"error": f"Consolidation failed: {exc}", "facts_extracted": 0, "gene_ids": []},
                status_code=500,
            )
