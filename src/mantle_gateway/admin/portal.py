"""Self-service key portal at /portal: signed-in users issue and manage their own API keys.

A key belongs to the identity-provider subject that created it. Its limits come from the owner's
tier and are counted per person, across all of that person's keys.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request

from .. import __version__
from ..config import Settings
from ..security.config import KeyEntry
from ..security.core import Security
from ..security.identity import _policy, hash_key, user_bucket
from .api import new_secret, public
from .site import Site, body_of, who
from .site import json_response as json
from .usage import summarize

_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,31}")
_EVENT_FIELDS = (
    "ts",
    "event",
    "request_id",
    "principal",
    "endpoint",
    "model",
    "stream",
    "status",
    "duration_ms",
    "input_tokens",
    "output_tokens",
    "cost",
    "detail",
    "findings",
)
_SHOWN = ("id", "note", "tier", "created_at", "expires_at", "expired", "disabled", "last_used")


def build_router(settings: Settings, security: Security) -> APIRouter:
    identity = security.identity

    def authorize(provider, sources, user):
        if not (provider.is_user(sources) or provider.is_admin(sources)):
            return "is not in the group that may create API keys for this gateway"
        return {"tier": identity.tier_for(provider.user_values(sources))}

    site = Site(
        settings,
        security,
        name="portal",
        base_url=settings.portal_url,
        page="portal.html",
        role="user",
        authorize=authorize,
    )
    router, signed_in = site.router, site.session

    def store():
        if security.keys is None:
            raise HTTPException(status_code=409, detail="Self-service keys need REDIS_URL to be configured")
        return security.keys

    def tier_of(session: dict) -> str | None:
        tier = session.get("tier")
        return tier if tier in identity.tiers else identity.tier_for(set()) if tier else None

    def own(session: dict, key_id: str) -> KeyEntry:
        entry = identity.managed_entries.get(key_id)
        if entry is None or entry.user != session["sub"]:
            raise HTTPException(status_code=404, detail=f"No key {key_id!r}")
        return entry

    def expiry() -> datetime | None:
        days = settings.self_service_key_days
        return datetime.now(UTC) + timedelta(days=days) if days > 0 else None

    def allowed(session: dict) -> None:
        if session["sub"] in identity.blocked_users:
            raise HTTPException(
                status_code=403, detail="Your access to this gateway has been blocked by an administrator"
            )

    @router.get("/api/me")
    async def me(session: dict = Depends(signed_in)):
        tier = tier_of(session)
        base = identity.person_policy(session["sub"], tier)  # an admin may have given this person more
        policy = _policy(KeyEntry(id="x", key_sha256="0" * 64), base)
        budget = None
        if policy.limits.budget_per_month is not None:
            spent = await security.limiter.spent(user_bucket(session["sub"]))
            budget = {"limit": policy.limits.budget_per_month, "spent": spent / 1_000_000}
        return json(
            {
                "name": session["name"],
                "email": session["email"],
                "csrf": session["csrf"],
                "version": __version__,
                "tier": tier,
                "limits": policy.limits.model_dump(),
                "max_tokens": policy.max_tokens,
                "models": list(policy.models) if policy.models is not None else None,
                "max_keys": settings.self_service_max_keys,
                "key_days": settings.self_service_key_days,
                "available": security.keys is not None,
                "blocked": session["sub"] in identity.blocked_users,
                "budget": budget,
                # Shown to the person: an admin can read prompts and responses sent with their keys.
                "recorded": security.recording
                and (
                    policy.record
                    or any(identity.principal_of(e).policy.record for e in identity.keys_of(session["sub"]))
                ),
                "currency": security.currency,
                "priced": security.priced,
            }
        )

    @router.get("/api/keys")
    async def list_keys(session: dict = Depends(signed_in)):
        if security.keys is None:
            return json({"keys": []})
        await security.keys.refresh()
        tier = tier_of(session)
        for entry in identity.keys_of(session["sub"]):
            if entry.tier != tier:  # the person's groups changed since the key was issued
                await security.keys.put(entry.model_copy(update={"tier": tier}))
        await security.usage.flush()
        last = await security.usage.last_used()
        rows = [public(e, "managed", last) for e in identity.keys_of(session["sub"])]
        rows.sort(key=lambda k: k["id"].lower())
        return json({"keys": [{name: row.get(name) for name in _SHOWN} for row in rows]})

    @router.get("/api/usage")
    async def usage(range: str = "24h", session: dict = Depends(signed_in)):  # noqa: A002
        visible = {e.id for e in identity.keys_of(session["sub"])}
        data = await summarize(security, range, visible=visible)
        data.pop("users")
        return json(data)

    @router.get("/api/events")
    async def events(limit: int = 100, key: str | None = None, session: dict = Depends(signed_in)):
        """The person's own recent requests (metadata only), newest first."""
        visible = {e.id for e in identity.keys_of(session["sub"])}
        if key is not None:
            visible &= {key}
        out = []
        if visible:
            await security.usage.flush()
            for item in await security.usage.events(settings.ui_events_max):
                if item.get("principal") in visible:
                    out.append({name: item.get(name) for name in _EVENT_FIELDS})
                    if len(out) >= max(1, min(limit, 500)):
                        break
        return json({"events": out})

    @router.post("/api/keys")
    async def create_key(request: Request, session: dict = Depends(signed_in)):
        keys = store()
        await keys.refresh()
        allowed(session)
        name = (await body_of(request)).get("name")
        if not isinstance(name, str) or not _NAME_RE.fullmatch(name):
            raise HTTPException(
                status_code=400, detail="Name must be 1-32 characters: letters, digits and . _ -"
            )
        if len(identity.keys_of(session["sub"])) >= settings.self_service_max_keys:
            raise HTTPException(
                status_code=409,
                detail=f"You already have {settings.self_service_max_keys} keys; delete one first",
            )
        person = re.sub(r"[^A-Za-z0-9._@-]", "_", session.get("email") or session["sub"])[:31]
        key_id = f"{person.lstrip('._@-') or 'user'}-{name}"
        if key_id in identity.RESERVED or key_id in identity.named:
            raise HTTPException(status_code=409, detail=f"You already have a key named {name!r}")
        secret_value = new_secret()
        entry = KeyEntry(
            id=key_id,
            key_sha256=hash_key(secret_value),
            owner=who(session),
            user=session["sub"],
            tier=tier_of(session),
            created_at=datetime.now(UTC),
            expires_at=expiry(),
        )
        await keys.put(entry)
        site.event(request, "action", who(session), action="create_key", key_id=key_id)
        return json({"key": public(entry, "managed", {}), "secret": secret_value}, 201)

    @router.post("/api/keys/{key_id}/rotate")
    async def rotate_key(key_id: str, request: Request, session: dict = Depends(signed_in)):
        keys = store()
        await keys.refresh()
        allowed(session)
        secret_value = new_secret()
        entry = own(session, key_id).model_copy(
            update={"key_sha256": hash_key(secret_value), "expires_at": expiry()}
        )
        await keys.put(entry)
        site.event(request, "action", who(session), action="rotate_key", key_id=key_id)
        return json({"key": public(entry, "managed", {}), "secret": secret_value})

    @router.post("/api/keys/{key_id}/renew")
    async def renew_key(key_id: str, request: Request, session: dict = Depends(signed_in)):
        keys = store()
        await keys.refresh()
        allowed(session)
        entry = own(session, key_id).model_copy(update={"expires_at": expiry()})
        await keys.put(entry)
        site.event(request, "action", who(session), action="renew_key", key_id=key_id)
        return json({"key": public(entry, "managed", {})})

    @router.delete("/api/keys/{key_id}")
    async def delete_key(key_id: str, request: Request, session: dict = Depends(signed_in)):
        keys = store()
        await keys.refresh()
        own(session, key_id)
        await keys.delete(key_id)
        site.event(request, "action", who(session), action="delete_key", key_id=key_id)
        return json({"deleted": key_id})

    return router
