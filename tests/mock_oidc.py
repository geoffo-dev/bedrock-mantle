"""A tiny fake OpenID Connect provider shaped like a Keycloak realm, for tests and local demos.

Mounted on the mock Mantle app under /realms/test. It signs in whoever `app.state.oidc["user"]` says,
with no login page. As in Keycloak, realm roles are only in the access token, not the ID token.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
from urllib.parse import parse_qs

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse

REALM = "/realms/test"
CLIENT_ID, CLIENT_SECRET = "mantle-admin-ui", "oidc-secret"
ADMIN = {"sub": "u-1", "email": "admin@example.com", "name": "Ada Admin", "roles": ["mantle-admin"]}
VIEWER = {"sub": "u-2", "email": "viewer@example.com", "name": "Vic Viewer", "roles": ["offline_access"]}
USER = {"sub": "u-3", "email": "jo@example.com", "name": "Jo User", "roles": ["mantle-user"]}
OTHER = {"sub": "u-4", "email": "sam@example.com", "name": "Sam Other", "roles": ["mantle-user"]}
POWER = {
    "sub": "u-5",
    "email": "pat@example.com",
    "name": "Pat Power",
    "roles": ["mantle-user", "mantle-power"],
}


def add_oidc_routes(app: FastAPI) -> None:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    other_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk |= {"kid": "k1", "use": "sig", "alg": "RS256"}
    # `break`: None | signature | audience | nonce | expired   (what to get wrong in the ID token)
    app.state.oidc = {"user": ADMIN, "break": None, "codes": {}}
    base = REALM + "/protocol/openid-connect"

    def issuer(request: Request) -> str:
        return str(request.base_url).rstrip("/") + REALM

    @app.get(REALM + "/.well-known/openid-configuration")
    async def discovery(request: Request):
        iss = issuer(request)
        return {
            "issuer": iss,
            "authorization_endpoint": f"{iss}/protocol/openid-connect/auth",
            "token_endpoint": f"{iss}/protocol/openid-connect/token",
            "userinfo_endpoint": f"{iss}/protocol/openid-connect/userinfo",
            "end_session_endpoint": f"{iss}/protocol/openid-connect/logout",
            "jwks_uri": f"{iss}/protocol/openid-connect/certs",
            "token_endpoint_auth_methods_supported": ["client_secret_basic", "client_secret_post"],
        }

    @app.get(REALM + "/_as/{name}")
    async def switch_user(name: str):
        """Local demos only: choose who the next sign-in is (admin, viewer, user, other, power)."""
        people = {"admin": ADMIN, "viewer": VIEWER, "user": USER, "other": OTHER, "power": POWER}
        if name not in people:
            return JSONResponse(status_code=404, content={"error": "unknown user"})
        app.state.oidc["user"] = people[name]
        return {"user": people[name]["email"]}

    @app.get(base + "/certs")
    async def certs():
        return {"keys": [jwk]}

    @app.get(base + "/auth")
    async def auth(request: Request):
        q = request.query_params
        if q.get("client_id") != CLIENT_ID or q.get("code_challenge_method") != "S256":
            return JSONResponse(status_code=400, content={"error": "invalid_request"})
        code = secrets.token_urlsafe(16)
        app.state.oidc["codes"][code] = {
            "nonce": q.get("nonce"),
            "challenge": q.get("code_challenge"),
            "redirect_uri": q.get("redirect_uri"),
            "user": app.state.oidc["user"],
        }
        return RedirectResponse(
            f"{q['redirect_uri']}?code={code}&state={q.get('state', '')}", status_code=302
        )

    @app.post(base + "/token")
    async def token(request: Request):
        form = {k: v[0] for k, v in parse_qs((await request.body()).decode()).items()}
        basic = request.headers.get("authorization", "")
        expected = "Basic " + base64.b64encode(f"{CLIENT_ID}:{CLIENT_SECRET}".encode()).decode()
        grant = app.state.oidc["codes"].pop(form.get("code"), None)
        digest = hashlib.sha256(str(form.get("code_verifier", "")).encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if (
            basic != expected
            or grant is None
            or grant["challenge"] != challenge
            or grant["redirect_uri"] != form.get("redirect_uri")
        ):
            return JSONResponse(status_code=400, content={"error": "invalid_grant"})
        user, broken, now = grant["user"], app.state.oidc["break"], int(time.time())
        common = {"iss": issuer(request), "sub": user["sub"], "iat": now, "exp": now + 300}
        id_claims = {
            **common,
            "aud": "someone-else" if broken == "audience" else CLIENT_ID,
            "nonce": "wrong" if broken == "nonce" else grant["nonce"],
            "email": user["email"],
            "name": user["name"],
        }
        if "email_verified" in user:
            id_claims["email_verified"] = user["email_verified"]
        if broken == "expired":
            id_claims |= {"iat": now - 7200, "exp": now - 3600}
        signer = other_key if broken == "signature" else key
        access = {**common, "aud": "account", "realm_access": {"roles": user["roles"]}}
        return {
            "token_type": "Bearer",
            "expires_in": 300,
            "id_token": jwt.encode(id_claims, signer, algorithm="RS256", headers={"kid": "k1"}),
            "access_token": jwt.encode(access, key, algorithm="RS256", headers={"kid": "k1"}),
        }

    @app.get(base + "/userinfo")
    async def userinfo(request: Request):
        try:
            token = request.headers.get("authorization", "")[7:]
            claims = jwt.decode(token, key.public_key(), algorithms=["RS256"], audience="account")
        except jwt.PyJWTError:
            return JSONResponse(status_code=401, content={"error": "invalid_token"})
        return {"sub": claims["sub"]}

    @app.get(base + "/logout")
    async def logout(request: Request):
        return RedirectResponse(request.query_params.get("post_logout_redirect_uri", "/"), status_code=302)
