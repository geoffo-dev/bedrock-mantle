"""Sign-in, session and static files for one browser-facing site (the admin UI or the key portal).

Each site has its own cookie names, cookie path, session purpose and redirect URI, so a session for
one is never accepted by the other.
"""

from __future__ import annotations

import html
import logging
import secrets
from collections.abc import Callable
from importlib import resources
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from ..config import Settings
from ..security.core import Security
from .oidc import Oidc, OidcError, describe, pkce_pair
from .session import sign, verify

log = logging.getLogger(__name__)

_STATIC = {"common.js": "text/javascript", "app.js": "text/javascript", "portal.js": "text/javascript"}
_STATIC["app.css"] = "text/css"
HEADERS = {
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


def _same(presented: str, expected: str) -> bool:
    """Constant-time comparison that also copes with non-ASCII input (compare_digest on str does not)."""
    return bool(expected) and secrets.compare_digest(presented.encode(), str(expected).encode())


def json_response(data: Any, status: int = 200) -> JSONResponse:
    return JSONResponse(data, status_code=status, headers=HEADERS)


def who(session: dict) -> str:
    return session.get("email") or session.get("name") or session["sub"]


async def body_of(request: Request) -> dict:
    try:
        data = await request.json()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="Body must be JSON") from exc
    if not isinstance(data, dict):
        raise HTTPException(status_code=400, detail="Body must be a JSON object")
    return data


class Site:
    def __init__(
        self,
        settings: Settings,
        security: Security,
        *,
        name: str,  # admin | portal: URL prefix, cookie names, audit event names
        base_url: str,
        page: str,
        role: str,  # audit field naming the signed-in person: admin | user
        authorize: Callable[[Oidc, list[dict], dict], dict | str],
    ) -> None:
        self.security = security
        self.name, self.prefix, self.role = name, f"/{name}", role
        self.base_url = base_url.rstrip("/")
        self._page_file = page
        self._authorize = authorize
        self._secret = settings.admin_session_secret
        self._secure = self.base_url.lower().startswith("https://")
        self._ttl = settings.admin_session_hours * 3600
        self._session_cookie, self._login_cookie = f"mgw_{name}_session", f"mgw_{name}_login"
        # The admin purposes keep their original names so existing sessions stay valid across an upgrade.
        self._purpose = "session" if name == "admin" else f"{name}-session"
        self._login_purpose = "login" if name == "admin" else f"{name}-login"
        self.router = APIRouter(prefix=self.prefix, include_in_schema=False)
        self._routes()

    # ------------------------------------------------------------------ helpers
    def event(self, request: Request, kind: str, actor: str | None, **fields: Any) -> None:
        self.security.admin_event(request.state.ctx, f"{self.name}_{kind}", actor, role=self.role, **fields)

    def _cookie(self, resp: Response, name: str, value: str, max_age: int) -> None:
        resp.set_cookie(
            name, value, max_age=max_age, path=self.prefix, httponly=True, secure=self._secure, samesite="lax"
        )

    def session_of(self, request: Request) -> dict | None:
        return verify(request.cookies.get(self._session_cookie), self._secret, self._purpose)

    async def session(self, request: Request) -> dict:
        """Dependency: the signed-in session; mutating requests must also carry its CSRF token."""
        session = self.session_of(request)
        if session is None:
            raise HTTPException(status_code=401, detail="Sign in required")
        if request.method not in ("GET", "HEAD") and not _same(
            request.headers.get("x-csrf-token", ""), session.get("csrf", "")
        ):
            raise HTTPException(status_code=403, detail="Missing or invalid CSRF token")
        return session

    def page(self, title: str, message: str, status: int) -> HTMLResponse:
        body = (
            "<!doctype html><meta charset=utf-8><title>Mantle Gateway</title>"
            f'<link rel="stylesheet" href="{self.prefix}/static/app.css">'
            f'<main class="notice"><h1>{html.escape(title)}</h1><p>{html.escape(message)}</p>'
            f'<p><a href="{self.prefix}/login">Sign in again</a></p></main>'
        )
        return HTMLResponse(body, status_code=status, headers=HEADERS)

    # ------------------------------------------------------------------ routes
    def _routes(self) -> None:
        router, prefix = self.router, self.prefix
        redirect_uri = f"{self.base_url}{prefix}/callback"

        def oidc(request: Request) -> Oidc:
            return request.app.state.oidc

        @router.get("")
        @router.get("/")
        async def index(request: Request):
            if self.session_of(request) is None:
                return RedirectResponse(f"{prefix}/login", status_code=302, headers=HEADERS)
            return HTMLResponse(_asset(self._page_file), headers=HEADERS)

        @router.get("/static/{name}")
        async def static(name: str):
            if name not in _STATIC:
                raise HTTPException(status_code=404, detail="Not Found")
            headers = {**HEADERS, "cache-control": "no-cache"}
            return Response(_asset(name), media_type=_STATIC[name], headers=headers)

        @router.get("/login")
        async def login(request: Request):
            state, nonce = secrets.token_urlsafe(24), secrets.token_urlsafe(24)
            verifier, challenge = pkce_pair()
            try:
                url = await oidc(request).authorize_url(state, nonce, challenge, redirect_uri)
            except OidcError as exc:
                log.error("Sign-in unavailable: %s", exc)
                return self.page("Sign-in unavailable", "The identity provider could not be reached.", 502)
            resp = RedirectResponse(url, status_code=302, headers=HEADERS)
            pending = {"state": state, "nonce": nonce, "verifier": verifier}
            self._cookie(resp, self._login_cookie, sign(pending, self._secret, 600, self._login_purpose), 600)
            return resp

        @router.get("/callback")
        async def callback(request: Request):
            pending = verify(request.cookies.get(self._login_cookie), self._secret, self._login_purpose)
            params = request.query_params
            if params.get("error"):
                return self.page("Sign-in failed", "The identity provider reported: " + params["error"], 400)
            if (
                pending is None
                or not params.get("code")
                or not _same(params.get("state", ""), pending.get("state", ""))
            ):
                return self.page(
                    "Sign-in failed", "This sign-in attempt has expired or was not started here.", 400
                )
            provider = oidc(request)
            try:
                tokens = await provider.exchange(params["code"], pending["verifier"], redirect_uri)
                claims = await provider.id_claims(tokens["id_token"], pending["nonce"])
                sources = await provider.role_claims(tokens, claims)
            except OidcError as exc:
                log.warning("Sign-in rejected: %s", exc)
                self.event(request, "denied", None, detail=str(exc))
                return self.page(
                    "Sign-in failed", "The identity provider's response could not be verified.", 400
                )
            user = describe(claims)
            granted = self._authorize(provider, sources, user)
            if isinstance(granted, str):  # the reason for refusing
                self.event(request, "denied", who(user), detail=granted)
                resp = self.page("Not authorised", f"{who(user)} is signed in but {granted}.", 403)
                resp.delete_cookie(self._login_cookie, path=prefix)
                return resp
            self.event(request, "login", who(user))
            resp = RedirectResponse(prefix, status_code=302, headers=HEADERS)
            payload = {**user, **granted, "csrf": secrets.token_urlsafe(24)}
            session = sign(payload, self._secret, self._ttl, self._purpose)
            self._cookie(resp, self._session_cookie, session, int(self._ttl))
            resp.delete_cookie(self._login_cookie, path=prefix)
            return resp

        @router.post("/api/logout")
        async def logout(request: Request):
            await self.session(request)
            try:
                url = await oidc(request).end_session_url(f"{self.base_url}{prefix}")
            except OidcError:
                url = None
            resp = json_response({"redirect": url or f"{prefix}/login"})
            resp.delete_cookie(self._session_cookie, path=prefix)
            return resp
