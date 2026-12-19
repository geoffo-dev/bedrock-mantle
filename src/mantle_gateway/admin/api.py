"""Routes for the admin UI: sign-in, the static app, and its JSON API.

Access is by OIDC session only. Gateway API keys are never accepted here.
"""

from __future__ import annotations

import html
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from importlib import resources
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from pydantic import ValidationError

from ..config import Settings
from ..security.config import KeyEntry
from ..security.core import Security
from ..security.identity import hash_key
from ..security.usage_store import METRICS, SECURITY_EVENTS, SEP, hours_between
from .oidc import Oidc, OidcError, describe, pkce_pair
from .session import sign, verify

log = logging.getLogger(__name__)

SESSION_COOKIE, LOGIN_COOKIE = "mgw_admin_session", "mgw_admin_login"
_STATIC = {"app.js": "text/javascript", "app.css": "text/css"}
_KEY_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._@-]{0,63}")
_RANGES = {"24h": (24, "hour"), "7d": (24 * 7, "hour"), "30d": (24 * 30, "day")}
_EDITABLE = (
    "owner",
    "note",
    "models",
    "endpoints",
    "max_tokens",
    "limits",
    "inspect",
    "expires_at",
    "disabled",
)
_HEADERS = {
    "content-security-policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
    ),
    "x-frame-options": "DENY",
    "x-content-type-options": "nosniff",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
}


def _asset(name: str) -> bytes:
    return resources.files(__package__).joinpath("static", name).read_bytes()


def _page(title: str, message: str, status: int) -> HTMLResponse:
    body = (
        "<!doctype html><meta charset=utf-8><title>Mantle Gateway</title>"
        '<link rel="stylesheet" href="/admin/static/app.css">'
        f'<main class="notice"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>'
        '<p><a href="/admin/login">Sign in again</a></p></main>'
    )
    return HTMLResponse(body, status_code=status, headers=_HEADERS)


def build_router(settings: Settings, security: Security) -> APIRouter:
    secret = settings.admin_session_secret
    secure = settings.admin_base_url.lower().startswith("https://")
    session_ttl = settings.admin_session_hours * 3600
    router = APIRouter(prefix="/admin", include_in_schema=False)

    def oidc(request: Request) -> Oidc:
        return request.app.state.oidc

    def cookie(resp: Response, name: str, value: str, max_age: int) -> None:
        resp.set_cookie(
            name, value, max_age=max_age, path="/admin", httponly=True, secure=secure, samesite="lax"
        )

    def session_of(request: Request) -> dict | None:
        return verify(request.cookies.get(SESSION_COOKIE), secret, "session")

    async def admin(request: Request) -> dict:
        session = session_of(request)
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in required")
        if request.method not in ("GET", "HEAD") and not secrets.compare_digest(
            request.headers.get("x-csrf-token", ""), session["csrf"]
        ):
            raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")
        return session

    def who(session: dict) -> str:
        return session.get("email") or session.get("name") or session["sub"]

    def json(data: Any, status: int = 200) -> JSONResponse:
        return JSONResponse(data, status_code=status, headers=_HEADERS)

    # ------------------------------------------------------------------ sign-in
    @router.get("")
    @router.get("/")
    async def index(request: Request):
        if session_of(request) is None:
            return RedirectResponse("/admin/login", status_code=302, headers=_HEADERS)
        return HTMLResponse(_asset("index.html"), headers=_HEADERS)

    @router.get("/static/{name}")
    async def static(name: str):
        if name not in _STATIC:
            raise HTTPException(status_code=404, detail="Not Found")
        headers = {**_HEADERS, "cache-control": "no-cache"}
        return Response(_asset(name), media_type=_STATIC[name], headers=headers)

    @router.get("/login")
    async def login(request: Request):
        state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
        verifier, challenge = pkce_pair()
        try:
            url = await oidc(request).authorize_url(state, nonce, challenge)
        except OidcError as exc:
            log.error("Admin sign-in unavailable: %s", exc)
            return _page("Sign-in unavailable", "The identity provider could not be reached.", 502)
        resp = RedirectResponse(url, status_code=302, headers=_HEADERS)
        pending = sign({"state": state, "nonce": nonce, "verifier": verifier}, secret, 600, "login")
        cookie(resp, LOGIN_COOKIE, pending, 600)
        return resp

    @router.get("/callback")
    async def callback(request: Request):
        ctx = request.state.ctx
        pending = verify(request.cookies.get(LOGIN_COOKIE), secret, "login")
        params = request.query_params
        if params.get("error"):
            return _page("Sign-in failed", "The identity provider reported: " + params["error"], 400)
        if (
            pending is None
            or not params.get("code")
            or not secrets.compare_digest(params.get("state", ""), pending["state"])
        ):
            return _page("Sign-in failed", "This sign-in attempt has expired or was not started here.", 400)
        provider = oidc(request)
        try:
            tokens = await provider.exchange(params["code"], pending["verifier"])
            claims = await provider.id_claims(tokens["id_token"], pending["nonce"])
            sources = await provider.role_claims(tokens, claims)
        except OidcError as exc:
            log.warning("Admin sign-in rejected: %s", exc)
            security.admin_event(ctx, "admin_denied", None, detail=str(exc))
            return _page("Sign-in failed", "The identity provider's response could not be verified.", 400)
        user = describe(claims)
        if not provider.is_admin(sources):
            security.admin_event(ctx, "admin_denied", who(user), detail="missing admin role")
            resp = _page(
                "Not authorised",
                f"{who(user)} is signed in but does not have the admin role for this gateway.",
                403,
            )
            resp.delete_cookie(LOGIN_COOKIE, path="/admin")
            return resp
        security.admin_event(ctx, "admin_login", who(user))
        resp = RedirectResponse("/admin", status_code=302, headers=_HEADERS)
        session = sign({**user, "csrf": secrets.token_urlsafe(24)}, secret, session_ttl, "session")
        cookie(resp, SESSION_COOKIE, session, int(session_ttl))
        resp.delete_cookie(LOGIN_COOKIE, path="/admin")
        return resp

    @router.post("/api/logout")
    async def logout(request: Request, session: dict = Depends(admin)):
        try:
            url = await oidc(request).end_session_url()
        except OidcError:
            url = None
        resp = json({"redirect": url or "/admin/login"})
        resp.delete_cookie(SESSION_COOKIE, path="/admin")
        return resp

    # ------------------------------------------------------------------ usage
    @router.get("/api/me")
    async def me(session: dict = Depends(admin)):
        return json(
            {
                "name": session["name"],
                "email": session["email"],
                "csrf": session["csrf"],
                "shared_store": security.usage.shared,
                "key_management": security.keys is not None,
                "retention_days": settings.usage_retention_days,
                "end_users": bool(settings.audit_user_header),
            }
        )

    @router.get("/api/overview")
    async def overview(range: str = "24h", principal: str | None = None, _: dict = Depends(admin)):  # noqa: A002
        if range not in _RANGES:
            raise HTTPException(status_code=400, detail="range must be one of 24h, 7d, 30d")
        count, bucket = _RANGES[range]
        end = datetime.now(UTC)
        hours = hours_between(end - timedelta(hours=count - 1), end)
        await security.usage.flush()
        model_rows = await security.usage.rollups("model", hours)
        user_rows = await security.usage.rollups("user", hours)

        def blank() -> dict:
            return dict.fromkeys(METRICS, 0)

        totals, series, keys, models, users = blank(), {}, {}, {}, {}
        for hour, row in zip(hours, model_rows, strict=True):
            stamp = datetime.strptime(hour, "%Y%m%d%H").replace(tzinfo=UTC)
            if bucket == "day":
                stamp = stamp.replace(hour=0)
            point = series.setdefault(stamp.isoformat(), blank())
            for field, value in row.items():
                key_id, model, metric = field.split(SEP)
                if metric not in totals:
                    continue
                keys.setdefault(key_id, blank())[metric] += value
                if principal is not None and key_id != principal:
                    continue
                totals[metric] += value
                point[metric] += value
                models.setdefault(model, blank())[metric] += value
        for row in user_rows:
            for field, value in row.items():
                key_id, user, metric = field.split(SEP)
                if principal is None or key_id == principal:
                    users.setdefault((key_id, user), blank())[metric] += value

        def ranked(data: dict, label) -> list[dict]:
            rows = [{**label(k), **v} for k, v in data.items()]
            return sorted(
                rows, key=lambda r: (r["input_tokens"] + r["output_tokens"], r["requests"]), reverse=True
            )

        return json(
            {
                "range": range,
                "bucket": bucket,
                "totals": totals,
                "series": [{"t": t, **v} for t, v in sorted(series.items())],
                "keys": ranked(keys, lambda k: {"principal": k}),
                "models": ranked(models, lambda m: {"model": m}),
                "users": ranked(users, lambda ku: {"principal": ku[0], "end_user": ku[1]})[:200],
                "security_events": list(SECURITY_EVENTS),
            }
        )

    @router.get("/api/events")
    async def events(
        limit: int = 200,
        principal: str | None = None,
        event: str | None = None,
        q: str | None = None,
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
            if needle and needle not in " ".join(str(v) for v in item.values()).lower():
                continue
            out.append(item)
            if len(out) >= max(1, min(limit, 500)):
                break
        return json({"events": out})

    # ------------------------------------------------------------------ keys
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

    @router.get("/api/keys")
    async def list_keys(_: dict = Depends(admin)):
        identity = security.identity
        await security.usage.flush()
        last = await security.usage.last_used()
        keys = [public(e, "managed", last) for e in identity.managed_entries.values()]
        keys += [public(e, "file", last) for e in identity.file_entries.values()]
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
            return KeyEntry.model_validate(data)
        except ValidationError as exc:
            problems = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['msg']}" for e in exc.errors())
            raise HTTPException(status_code=400, detail=problems) from exc

    async def body_of(request: Request) -> dict:
        try:
            data = await request.json()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Body must be JSON") from exc
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Body must be a JSON object")
        return data

    def new_secret() -> str:
        return "mgw_" + secrets.token_urlsafe(32)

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
        security.admin_event(
            request.state.ctx, "admin_action", who(session), action="create_key", key_id=key_id
        )
        return json({"key": public(entry, "managed", {}), "secret": secret_value}, 201)

    @router.patch("/api/keys/{key_id}")
    async def update_key(key_id: str, request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        entry = managed(key_id)
        changes = {k: v for k, v in (await body_of(request)).items() if k in _EDITABLE}
        updated = build({**entry.model_dump(), **changes})
        await keys.put(updated)
        security.admin_event(
            request.state.ctx,
            "admin_action",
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
        security.admin_event(
            request.state.ctx, "admin_action", who(session), action="rotate_key", key_id=key_id
        )
        return json({"key": public(updated, "managed", {}), "secret": secret_value})

    @router.delete("/api/keys/{key_id}")
    async def delete_key(key_id: str, request: Request, session: dict = Depends(admin)):
        keys = store()
        await keys.refresh()
        managed(key_id)
        await keys.delete(key_id)
        security.admin_event(
            request.state.ctx, "admin_action", who(session), action="delete_key", key_id=key_id
        )
        return json({"deleted": key_id})

    return router
