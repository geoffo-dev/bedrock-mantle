"""OpenID Connect sign-in (authorization code flow with PKCE) for the admin UI and the key portal.

Works with any standards-compliant provider: Keycloak, Microsoft Entra ID, Okta, Google, ...
"""

from __future__ import annotations

import base64
import hashlib
import logging
import secrets
import time
from typing import Any
from urllib.parse import urlencode

import httpx
import jwt

from ..config import Settings

log = logging.getLogger(__name__)

_ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA"]
_CACHE_SECONDS = 3600
_JWKS_MIN_REFETCH = 30


class OidcError(Exception):
    pass


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode()).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode()


def claim_values(claims: dict, path: str) -> set[str]:
    """Values at a dotted claim path, e.g. `realm_access.roles` or `groups` (string or list)."""
    node: Any = claims
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            return set()
        node = node[part]
    if isinstance(node, str):
        return {node}
    if isinstance(node, list):
        return {str(v) for v in node}
    return set()


class Oidc:
    def __init__(self, settings: Settings, client: httpx.AsyncClient) -> None:
        self.settings = settings
        self.client = client
        self.issuer = settings.oidc_issuer.rstrip("/")
        self._config: dict | None = None
        self._config_at = 0.0
        self._keys: dict[str, Any] = {}
        self._keys_at = float("-inf")  # never fetched; the monotonic clock can itself be near zero

    async def _get_json(self, url: str, **kwargs) -> dict:
        try:
            resp = await self.client.get(url, timeout=10, **kwargs)
            resp.raise_for_status()
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OidcError(f"Could not reach the identity provider ({url}): {exc}") from exc
        if not isinstance(data, dict):
            raise OidcError(f"Unexpected response from the identity provider ({url})")
        return data

    async def config(self) -> dict:
        if self._config is None or time.monotonic() - self._config_at > _CACHE_SECONDS:
            config = await self._get_json(f"{self.issuer}/.well-known/openid-configuration")
            if str(config.get("issuer", "")).rstrip("/") != self.issuer:
                raise OidcError("Identity provider metadata does not match OIDC_ISSUER")
            for field in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not config.get(field):
                    raise OidcError(f"Identity provider metadata has no {field}")
            self._config, self._config_at = config, time.monotonic()
        return self._config

    async def _signing_key(self, kid: str | None):
        if kid not in self._keys and time.monotonic() - self._keys_at > _JWKS_MIN_REFETCH:
            jwks = await self._get_json((await self.config())["jwks_uri"])
            keys = {}
            for item in jwks.get("keys") or []:
                if item.get("use", "sig") != "sig":
                    continue
                try:
                    keys[item.get("kid")] = jwt.PyJWK(item)
                except jwt.PyJWTError:
                    continue
            self._keys, self._keys_at = keys, time.monotonic()
        if kid in self._keys:
            return self._keys[kid]
        raise OidcError("Token was signed with a key the identity provider does not publish")

    async def authorize_url(self, state: str, nonce: str, challenge: str, redirect_uri: str) -> str:
        query = {
            "response_type": "code",
            "client_id": self.settings.oidc_client_id,
            "redirect_uri": redirect_uri,
            "scope": self.settings.oidc_scopes,
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        return f"{(await self.config())['authorization_endpoint']}?{urlencode(query)}"

    async def exchange(self, code: str, verifier: str, redirect_uri: str) -> dict:
        config = await self.config()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri,
            "code_verifier": verifier,
        }
        s = self.settings
        methods = config.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        auth = None
        if "client_secret_basic" in methods:
            auth = httpx.BasicAuth(s.oidc_client_id, s.oidc_client_secret)
        else:
            form |= {"client_id": s.oidc_client_id, "client_secret": s.oidc_client_secret}
        try:
            resp = await self.client.post(config["token_endpoint"], data=form, auth=auth, timeout=10)
            data = resp.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OidcError(f"Token request failed: {exc}") from exc
        if resp.status_code != 200 or not isinstance(data, dict) or not data.get("id_token"):
            reason = data.get("error_description") or data.get("error") if isinstance(data, dict) else None
            raise OidcError(f"Identity provider refused the sign-in ({reason or resp.status_code})")
        return data

    async def _decode(self, token: str, **options) -> dict:
        try:
            header = jwt.get_unverified_header(token)
            key = await self._signing_key(header.get("kid"))
            return jwt.decode(
                token, key.key, algorithms=_ALGORITHMS, issuer=self.issuer, leeway=30, **options
            )
        except jwt.PyJWTError as exc:
            raise OidcError(f"Invalid token from the identity provider: {exc}") from exc

    async def id_claims(self, id_token: str, nonce: str) -> dict:
        claims = await self._decode(
            id_token,
            audience=self.settings.oidc_client_id,
            options={"require": ["exp", "iat", "sub", "iss", "aud"]},
        )
        if not nonce or claims.get("nonce") != nonce:
            raise OidcError("Sign-in response does not match this browser session (nonce)")
        return claims

    async def role_claims(self, tokens: dict, id_claims: dict) -> list[dict]:
        """Every verified source of claims, in order: ID token, access token (if a JWT), userinfo."""
        sources = [id_claims]
        access = tokens.get("access_token")
        if isinstance(access, str) and access.count(".") == 2:
            try:
                # The access token's audience is the resource server, not this client, so only the
                # signature, issuer and expiry are checked. It came straight from the token endpoint.
                claims = await self._decode(access, options={"verify_aud": False, "require": ["exp"]})
                if claims.get("sub") in (None, id_claims["sub"]):
                    sources.append(claims)
            except OidcError as exc:
                log.debug("Access token not usable for role lookup: %s", exc)
        endpoint = (await self.config()).get("userinfo_endpoint")
        if endpoint and isinstance(access, str):
            try:
                info = await self._get_json(endpoint, headers={"authorization": f"Bearer {access}"})
                if info.get("sub") == id_claims["sub"]:
                    sources.append(info)
            except OidcError as exc:
                log.debug("Userinfo not usable for role lookup: %s", exc)
        return sources

    def is_admin(self, sources: list[dict]) -> bool:
        s = self.settings
        return any(s.oidc_admin_value in claim_values(c, s.oidc_admin_claim) for c in sources)

    def user_values(self, sources: list[dict]) -> set[str]:
        """Every role / group the person holds at OIDC_USER_CLAIM."""
        return set().union(*(claim_values(c, self.settings.user_claim) for c in sources))

    def is_user(self, sources: list[dict]) -> bool:
        wanted = self.settings.oidc_user_value
        return wanted == "*" or wanted in self.user_values(sources)

    async def end_session_url(self, return_to: str) -> str | None:
        endpoint = (await self.config()).get("end_session_endpoint")
        if not endpoint:
            return None
        query = {
            "client_id": self.settings.oidc_client_id,
            "post_logout_redirect_uri": return_to,
        }
        return f"{endpoint}?{urlencode(query)}"


def describe(claims: dict) -> dict:
    """The few identity fields kept in the session.

    An address the provider marks as unverified is not used: it names keys and audit entries, and
    some providers let people type any address into their own profile.
    """
    email = claims.get("email") if claims.get("email_verified") is not False else None
    name = claims.get("name") or claims.get("preferred_username") or email or claims["sub"]
    return {"sub": str(claims["sub"]), "name": str(name), "email": str(email or "")}


def check_settings(settings: Settings) -> None:
    """Refuse to start an admin UI or key portal that would be unauthenticated or unusable."""
    what = "ADMIN_UI_ENABLED=true" if settings.admin_ui_enabled else "SELF_SERVICE_ENABLED=true"
    missing = [
        name.upper()
        for name in (
            "admin_base_url" if settings.admin_ui_enabled else "portal_url",
            "oidc_issuer",
            "oidc_client_id",
            "oidc_client_secret",
            "admin_session_secret",
        )
        if not getattr(settings, name)
    ]
    missing = ["PORTAL_BASE_URL" if m == "PORTAL_URL" else m for m in missing]
    if missing:
        raise ValueError(f"{what} requires {', '.join(missing)}")
    if len(settings.admin_session_secret) < 32:
        raise ValueError("ADMIN_SESSION_SECRET must be at least 32 characters (try: openssl rand -hex 32)")
    if not settings.oidc_admin_claim or not settings.oidc_admin_value:
        raise ValueError("OIDC_ADMIN_CLAIM and OIDC_ADMIN_VALUE must not be empty")
    if settings.self_service_enabled and not settings.oidc_user_value:
        raise ValueError("OIDC_USER_VALUE must not be empty (use * to let anyone who can sign in self-serve)")
