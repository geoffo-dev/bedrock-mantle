"""Routes for the admin UI: its JSON API on top of the shared sign-in (`site.Site`).

Access is by OIDC session only. Gateway API keys are never accepted here.
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import ValidationError

from .. import __version__
from ..config import Settings
from ..security.config import KeyEntry, PolicyFields
from ..security.core import Security
from ..security.identity import hash_key, user_bucket
from .site import Site, body_of, who
from .site import json_response as json
from .usage import blank, end_users, summarize, summarize_end_user

SESSION_COOKIE, LOGIN_COOKIE = "mgw_admin_session", "mgw_admin_login"
_KEY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
_EDITABLE = (
    "owner",
    "note",
    "models",
    "endpoints",
    "max_tokens",
    "limits",
    "inspect",
    "controls",
    "expires_at",
    "disabled",
    "tier",
)


def new_secret() -> str:
    return "mgw_" + secrets.token_urlsafe(32)


def public(entry: KeyEntry, source: str, last: dict) -> dict:
    data = entry.model_dump(mode="json", exclude={"key_sha256"})
    expires = entry.expires_at
    if expires is not None and expires.tzinfo is None:
        expires = expires.replace(tzinfo=UTC)
    return {
        **data,
        "source": source,
        "expired": bool(expires and expires <= datetime.now(UTC)),
        "last_used": last.get(entry.id),
    }


def build_router(settings: Settings, security: Security) -> APIRouter:
    def authorize(provider, sources, user):
        return {} if provider.is_admin(sources) else "does not have the admin role for this gateway"

    site = Site(
        settings,
        security,
        name="admin",
        base_url=settings.admin_base_url,
        page="index.html",
        role="admin",
        authorize=authorize,
    )
    router, admin = site.router, site.session

    def recorded(entry: KeyEntry | None) -> bool:
        return bool(security.recording and entry and security.identity.principal_of(entry).policy.record)

    # ------------------------------------------------------------------ usage
    @router.get("/api/me")
    async def me(session: dict = Depends(admin)):
        return json(
            {
                "name": session["name"],
                "email": session["email"],
                "csrf": session["csrf"],
                "version": __version__,
                "shared_store": security.usage.shared,
                "key_management": security.keys is not None,
                "retention_days": settings.usage_retention_days,
                "end_users": bool(settings.audit_user_header),
                "self_service": settings.self_service_enabled,
                "currency": security.currency,
                "priced": security.priced,
                # Which content controls this gateway can apply, and whether output is inspected by default.
                "controls": {
                    "dlp": security.dlp is not None,
                    "guardrail": bool(settings.guardrail_id),
                    "output": settings.inspect_output,
                    "record": security.recording,
                },
                "content_days": settings.activity_content_days,
            }
        )

    @router.get("/api/overview")
    async def overview(
        range: str = "24h",  # noqa: A002
        principal: str | None = None,
        end_user: str | None = None,
        _: dict = Depends(admin),
    ):
        if end_user:
            return json(await summarize_end_user(security, range, end_user))
        data = await summarize(security, range, principal)
        entry = security.identity.entry(principal) if principal else None
        if entry is not None:
            who_pays = security.identity.principal_of(entry)
            budget = who_pays.policy.limits.budget_per_month
            if budget is not None:
                spent = await security.limiter.spent(who_pays.limit_key)
                data["budget"] = {"limit": budget, "spent": spent / 1_000_000, "shared": bool(entry.user)}
        return json(data)

    @router.get("/api/events")
    async def events(
        limit: int = 200,
        principal: str | None = None,
        event: str | None = None,
        q: str | None = None,
        end_user: str | None = None,
        _: dict = Depends(admin),
    ):
        needle = q.lower() if q else None
        out = []
        await security.usage.flush()
        for item in await security.usage.events(2000):
            if principal and item.get("principal") != principal:
                continue
            if event and item.get("event") != event:
                continue
            if end_user and item.get("end_user") != end_user:
                continue
            if needle and needle not in " ".join(str(v) for v in item.values()).lower():
                continue
            out.append(item)
            if len(out) >= max(1, min(limit, 500)):
                break
        return json({"events": out})

    @router.get("/api/end-users")
    async def list_end_users(range: str = "24h", _: dict = Depends(admin)):  # noqa: A002
        return json(await end_users(security, range))

    @router.get("/api/events/{request_id}/content")
    async def event_content(request_id: str, request: Request, session: dict = Depends(admin)):
        """The recorded prompt and response of one request. Each read is itself recorded."""
        await security.usage.flush()
        content = await security.usage.content(request_id)
        if content is None:
            raise HTTPException(
                status_code=404, detail="Nothing is recorded for that request, or it has expired"
            )
        owner = content.get("principal") or "-"
        site.event(request, "action", who(session), action="view_content", detail=f"{request_id} ({owner})")
        return json({"request_id": request_id, **content, "days": settings.activity_content_days})

    # ------------------------------------------------------------------ keys
    @router.get("/api/keys")
    async def list_keys(_: dict = Depends(admin)):
        identity = security.identity
        await security.usage.flush()
        last = await security.usage.last_used()
        keys = [public(e, "managed", last) for e in identity.managed_entries.values()]
        keys += [public(e, "file", last) for e in identity.file_entries.values()]
        for key in keys:  # whether this key's prompts and responses are being recorded right now
            key["recording"] = recorded(identity.entry(key["id"]))
        keys.sort(key=lambda k: k["id"].lower())
        if identity.has_default_keys:
            keys.append(
                {
                    "id": "default",
                    "source": "env",
                    "note": "Keys from API_KEY",
                    "last_used": last.get("default"),
                }
            )
        defaults = identity.anonymous.policy
        return json(
            {
                "keys": keys,
                "manageable": security.keys is not None,
                "defaults": {"limits": defaults.limits.model_dump(), "max_tokens": defaults.max_tokens},
                "tiers": [
                    {
                        "name": t.name,
                        "groups": t.groups,
                        "limits": t.limits.model_dump(),
                        "controls": t.controls.model_dump(),
                        "inspect": t.inspect,
                    }
                    for t in identity.tiers.values()
                ],
            }
        )

    def store():
        if security.keys is None:
            raise HTTPException(status_code=409, detail="Key management needs REDIS_URL to be configured")
        return security.keys

    def managed(key_id: str) -> KeyEntry:
        entry = security.identity.managed_entries.get(key_id)
        if entry is None:
            if key_id in security.identity.file_entries or key_id == "default":
                raise HTTPException(
                    status_code=409, detail="This key is defined in configuration and is read-only"
                )
            raise HTTPException(status_code=404, detail=f"No key {key_id!r}")
        return entry

    def build(data: dict) -> KeyEntry:
        try:
            entry = KeyEntry.model_validate(data)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            raise HTTPException(status_code=400, detail=problems) from exc
        if entry.tier is not None and entry.tier not in security.identity.tiers:
            raise HTTPException(status_code=400, detail=f"Unknown tier {entry.tier!r}")
        return entry

    @router.post("/api/keys")
    async def create_key(request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        data = await body_of(request)
        key_id = data.get("id")
        identity = security.identity
        if not isinstance(key_id, str) or not _KEY_ID_RE.fullmatch(key_id):
            raise HTTPException(
                status_code=400, detail="id must be 1-64 characters: letters, digits and . _ @ -"
            )
        if key_id in identity.RESERVED or key_id in identity.named:
            raise HTTPException(status_code=409, detail=f"A key named {key_id!r} already exists")
        secret_value = new_secret()
        fields = {k: v for k, v in data.items() if k in _EDITABLE}
        entry = build(
            {**fields, "id": key_id, "key_sha256": hash_key(secret_value), "created_at": datetime.now(UTC)}
        )
        await keys.put(entry)
        site.event(request, "action", who(session), action="create_key", key_id=key_id)
        return json({"key": public(entry, "managed", {}), "secret": secret_value}, 201)

    @router.patch("/api/keys/{key_id}")
    async def update_key(key_id: str, request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        entry = managed(key_id)
        changes = {k: v for k, v in (await body_of(request)).items() if k in _EDITABLE}
        updated = build({**entry.model_dump(), **changes})
        await keys.put(updated)
        site.event(
            request,
            "action",
            who(session),
            action="update_key",
            key_id=key_id,
            detail=", ".join(sorted(changes)),
        )
        return json({"key": public(updated, "managed", {})})

    @router.post("/api/keys/{key_id}/rotate")
    async def rotate_key(key_id: str, request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        entry = managed(key_id)
        secret_value = new_secret()
        updated = entry.model_copy(update={"key_sha256": hash_key(secret_value)})
        await keys.put(updated)
        site.event(request, "action", who(session), action="rotate_key", key_id=key_id)
        return json({"key": public(updated, "managed", {}), "secret": secret_value})

    @router.delete("/api/keys/{key_id}")
    async def delete_key(key_id: str, request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        managed(key_id)
        await keys.delete(key_id)
        site.event(request, "action", who(session), action="delete_key", key_id=key_id)
        return json({"deleted": key_id})

    # ------------------------------------------------------------------ people (self-service keys)
    @router.get("/api/users")
    async def list_users(range: str = "24h", _: dict = Depends(admin)):  # noqa: A002
        identity = security.identity
        usage = {k["principal"]: k for k in (await summarize(security, range))["keys"]}
        last = await security.usage.last_used()
        people: dict[str, dict] = {}
        for entry in identity.managed_entries.values():
            if not entry.user:
                continue
            person = people.setdefault(
                entry.user,
                {"user": entry.user, "owner": entry.owner, "tier": entry.tier, "keys": [], "last_used": None}
                | blank(),
            )
            person["keys"].append({**public(entry, "managed", last), "recording": recorded(entry)})
            for metric, value in usage.get(entry.id, {}).items():
                if metric in person and isinstance(value, int) and metric != "user":
                    person[metric] += value
            limits = identity.principal_of(entry).policy.limits
            if limits.budget_per_month is not None and "budget" not in person:
                spent = await security.limiter.spent(user_bucket(entry.user))
                person["budget"] = {"limit": limits.budget_per_month, "spent": spent / 1_000_000}
            person["last_used"] = max(filter(None, (person["last_used"], last.get(entry.id))), default=None)
        for user, info in identity.blocked_users.items():
            people.setdefault(
                user,
                {"user": user, "owner": info.get("owner"), "tier": None, "keys": [], "last_used": None}
                | blank(),
            )
        for user, person in people.items():
            person["blocked"] = identity.blocked_users.get(user)
            own = identity.user_policies.get(user)
            person["policy"] = own.model_dump(mode="json") if own is not None else None
            tier = person["tier"] if person["tier"] in identity.tiers else None
            # What applies to this person before any per-key setting: overrides, tier, then defaults.
            person["effective"] = identity.person_policy(user, tier).model_dump(mode="json")
        rows = sorted(people.values(), key=lambda p: (p["owner"] or p["user"]).lower())
        return json({"users": rows, "manageable": security.keys is not None})

    @router.put("/api/users/policy")
    async def set_user_policy(request: Request, session: dict = Depends(admin)):
        """Give one person their own limits or content controls (or clear them with policy: null)."""
        keys = store()
        await keys.refresh()
        data = await body_of(request)
        user, wanted = data.get("user"), data.get("policy")
        if not isinstance(user, str) or not user or not (wanted is None or isinstance(wanted, dict)):
            raise HTTPException(status_code=400, detail="Body must be {user: string, policy: object or null}")
        owned = security.identity.keys_of(user)
        if not owned and user not in security.identity.user_policies:
            raise HTTPException(status_code=404, detail="No self-service keys belong to that person")
        policy = None
        if wanted is not None:
            try:
                policy = PolicyFields.model_validate(wanted)
            except ValidationError as exc:
                problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
                raise HTTPException(status_code=400, detail=problems) from exc
            if policy == PolicyFields():  # nothing set: the same as clearing
                policy = None
        await keys.set_user_policy(user, policy)
        label = (owned[0].owner if owned else None) or user
        changed = ", ".join(sorted(policy.model_dump(exclude_defaults=True))) if policy else "cleared"
        site.event(request, "action", who(session), action="set_user_policy", detail=f"{label}: {changed}")
        return json({"user": user, "policy": policy.model_dump(mode="json") if policy else None})

    @router.post("/api/users/block")
    async def block_user(request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        data = await body_of(request)
        user, blocked = data.get("user"), data.get("blocked")
        if not isinstance(user, str) or not user or not isinstance(blocked, bool):
            raise HTTPException(status_code=400, detail="Body must be {user: string, blocked: boolean}")
        owned = security.identity.keys_of(user)
        if blocked:
            if not owned and user not in security.identity.blocked_users:
                raise HTTPException(status_code=404, detail="No self-service keys belong to that person")
            owner = owned[0].owner if owned else None
            info = {"by": who(session), "at": datetime.now(UTC).isoformat(timespec="seconds"), "owner": owner}
            await keys.set_blocked(user, info)
        else:
            await keys.set_blocked(user, None)
        label = (owned[0].owner if owned else None) or user
        site.event(
            request, "action", who(session), action="block_user" if blocked else "unblock_user", detail=label
        )
        return json({"user": user, "blocked": blocked})

    return router
