"""Admin UI: OIDC sign-in, usage API, key management."""

import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from fastapi.testclient import TestClient

import mantle_gateway
from mantle_gateway.admin.oidc import claim_values
from mantle_gateway.admin.session import sign, verify
from tests.conftest import AUTH, audit_events
from tests.mock_oidc import CLIENT_ID, CLIENT_SECRET, VIEWER

CLAUDE = "anthropic.claude-opus-5-5"
SECRET = "s" * 40
ADMIN_SETTINGS = {
    "admin_ui_enabled": True,
    "admin_base_url": "http://testserver",
    "oidc_issuer": "http://mantle.test/realms/test",
    "oidc_client_id": CLIENT_ID,
    "oidc_client_secret": CLIENT_SECRET,
    "admin_session_secret": SECRET,
}


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def chat(client, model=CLAUDE, text="Hello", headers=AUTH, **extra):
    body = {"model": model, "messages": [{"role": "user", "content": text}], **extra}
    return client.post("/v1/chat/completions", json=body, headers=headers)


def sign_in(client, mock, mangle=None):
    """Walk the redirect chain a browser would: gateway -> identity provider -> gateway callback."""
    start = client.get("/admin/login", follow_redirects=False)
    assert start.status_code == 302
    to_idp = urlsplit(start.headers["location"])
    idp = TestClient(mock, base_url="http://mantle.test").get(
        f"{to_idp.path}?{to_idp.query}", follow_redirects=False
    )
    back = urlsplit(idp.headers["location"])
    query = mangle(back.query) if mangle else back.query
    return client.get(f"{back.path}?{query}", follow_redirects=False)


def admin(client, mock) -> dict:
    """Sign in as the admin user and return headers for mutating API calls."""
    assert sign_in(client, mock).headers["location"] == "/admin"
    return {"x-csrf-token": client.get("/admin/api/me").json()["csrf"]}


@pytest.fixture
def server():
    return FakeServer()


def fake_redis(server):
    return FakeAsyncRedis(server=server, decode_responses=True)


# ------------------------------------------------------------------ enabling


def test_admin_ui_is_off_by_default(gateway):
    client = gateway()
    for path in ("/admin", "/admin/login", "/admin/api/me", "/admin/static/app.js"):
        assert client.get(path).status_code == 404


@pytest.mark.parametrize(
    "missing", ["admin_base_url", "oidc_issuer", "oidc_client_secret", "admin_session_secret"]
)
def test_enabling_without_auth_config_fails_startup(gateway, missing):
    with pytest.raises(ValueError, match=missing.upper()):
        gateway(**{**ADMIN_SETTINGS, missing: ""})
    with pytest.raises(ValueError, match="32 characters"):
        gateway(**{**ADMIN_SETTINGS, "admin_session_secret": "short"})


# ------------------------------------------------------------------ sign-in


def test_sign_in_flow_and_session(gateway, mock):
    client = gateway(audit_log=True, **ADMIN_SETTINGS)
    events = audit_events(client)
    first = client.get("/admin", follow_redirects=False)
    assert first.status_code == 302 and first.headers["location"] == "/admin/login"
    assert client.get("/admin/api/me").status_code == 401
    start = client.get("/admin/login", follow_redirects=False)
    query = parse_qs(urlsplit(start.headers["location"]).query)
    assert query["redirect_uri"] == ["http://testserver/admin/callback"]
    assert query["code_challenge_method"] == ["S256"] and query["response_type"] == ["code"]
    assert "HttpOnly" in start.headers["set-cookie"] and "SameSite=lax" in start.headers["set-cookie"]

    done = sign_in(client, mock)
    assert done.status_code == 302 and done.headers["location"] == "/admin"
    me = client.get("/admin/api/me").json()
    assert me["version"] == mantle_gateway.__version__  # shown in the corner of the UI
    assert (me["name"], me["email"], me["shared_store"], me["key_management"]) == (
        "Ada Admin",
        "admin@example.com",
        False,
        False,
    )
    page = client.get("/admin")
    assert page.status_code == 200 and "Mantle Gateway" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert "script-src 'self'" in page.headers["content-security-policy"]
    assert client.get("/admin/static/app.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/admin/static/../api.py").status_code == 404

    # mutations need the CSRF token from the session
    assert client.post("/admin/api/logout").status_code == 403
    out = client.post("/admin/api/logout", headers={"x-csrf-token": me["csrf"]})
    assert "/realms/test/protocol/openid-connect/logout" in out.json()["redirect"]
    assert client.get("/admin/api/me").status_code == 401
    assert [e["event"] for e in events.read()] == ["admin_login"]
    assert events[0]["admin"] == "admin@example.com"


def test_secure_cookie_on_https(gateway, mock):
    client = gateway(**{**ADMIN_SETTINGS, "admin_base_url": "https://gw.example.com"})
    assert "Secure" in client.get("/admin/login", follow_redirects=False).headers["set-cookie"]


def test_user_without_admin_role_is_refused(gateway, mock):
    client = gateway(audit_log=True, **ADMIN_SETTINGS)
    events = audit_events(client)
    mock.state.oidc["user"] = VIEWER
    r = sign_in(client, mock)
    assert r.status_code == 403 and "viewer@example.com" in r.text
    assert client.get("/admin/api/me").status_code == 401
    assert events.read()[0]["event"] == "admin_denied"


def test_admin_role_from_a_custom_claim(gateway, mock):
    client = gateway(
        **ADMIN_SETTINGS, oidc_admin_claim="realm_access.roles", oidc_admin_value="offline_access"
    )
    mock.state.oidc["user"] = VIEWER
    assert sign_in(client, mock).status_code == 302
    assert claim_values({"groups": ["a", "b"]}, "groups") == {"a", "b"}
    assert claim_values({"role": "admin"}, "role") == {"admin"}
    assert claim_values({"a": {"b": 1}}, "a.b.c") == set()


@pytest.mark.parametrize("broken", ["signature", "audience", "nonce", "expired"])
def test_invalid_id_tokens_are_rejected(gateway, mock, broken):
    client = gateway(**ADMIN_SETTINGS)
    mock.state.oidc["break"] = broken
    assert sign_in(client, mock).status_code == 400
    assert client.get("/admin/api/me").status_code == 401


def test_callback_requires_matching_state_and_login_cookie(gateway, mock):
    client = gateway(**ADMIN_SETTINGS)
    assert sign_in(client, mock, mangle=lambda q: q.replace("state=", "state=x")).status_code == 400
    assert client.get("/admin/callback?code=abc&state=def").status_code == 400
    fresh = gateway(**ADMIN_SETTINGS)  # a browser that never started a sign-in
    assert fresh.get("/admin/callback?code=abc&state=def").status_code == 400
    assert client.get("/admin/callback?error=access_denied").status_code == 400


def test_session_cookie_cannot_be_forged(gateway, mock):
    client = gateway(**ADMIN_SETTINGS)
    payload = {"sub": "x", "name": "x", "email": "x@example.com", "csrf": "c"}
    for forged in (
        sign(payload, "another-secret" * 4, 3600, "session"),  # wrong key
        sign(payload, SECRET, -10, "session"),  # expired
        sign(payload, SECRET, 3600, "login"),  # a cookie minted for another purpose
        "garbage",
    ):
        client.cookies.set("mgw_admin_session", forged, path="/admin")
        assert client.get("/admin/api/me").status_code == 401
        client.cookies.clear()
    token = sign(payload, SECRET, 3600, "session")
    assert verify(token, SECRET, "session")["sub"] == "x"
    assert verify(token[:-2] + "AA", SECRET, "session") is None
    assert verify(None, SECRET, "session") is None


def test_api_keys_and_admin_sessions_do_not_cross(gateway, mock):
    client = gateway(**ADMIN_SETTINGS)
    assert client.get("/admin/api/overview", headers=AUTH).status_code == 401
    admin(client, mock)
    assert client.get("/v1/models").status_code == 401  # a signed-in admin still needs an API key


# ------------------------------------------------------------------ usage


def test_usage_overview_and_events(gateway, mock):
    client = gateway(
        dlp_enabled=True,
        audit_user_header="x-user",
        security={
            "keys": [
                {"id": "app", "key_sha256": hashlib.sha256(b"app-key").hexdigest(), "models": ["anthropic.*"]}
            ]
        },
        **ADMIN_SETTINGS,
    )
    app = bearer("app-key")
    chat(client, text="TOP SECRET PROMPT", headers={**app, "x-user": "jo@example.com"})
    chat(client, headers={**app, "x-user": "jo@example.com"})
    chat(client)
    chat(client, "openai.gpt-oss-120b", headers=app)  # policy_denied
    chat(client, text="AKIAABCDEFGHIJKLMNOP")  # inspection_blocked
    chat(client, headers=bearer("wrong"))  # auth_failure
    admin(client, mock)

    data = client.get("/admin/api/overview?range=24h").json()
    assert data["bucket"] == "hour" and len(data["series"]) == 24
    assert data["totals"] | {"errors": 0} == {
        "requests": 6,
        "input_tokens": 36,
        "output_tokens": 21,
        "cost_micros": 0,
        "errors": 0,
        "auth_failure": 1,
        "policy_denied": 1,
        "rate_limited": 0,
        "inspection_blocked": 1,
        "inspection_flagged": 0,
    }
    assert sum(p["requests"] for p in data["series"]) == 6
    by_key = {k["principal"]: k for k in data["keys"]}
    assert (by_key["app"]["requests"], by_key["app"]["input_tokens"], by_key["app"]["policy_denied"]) == (
        3,
        24,
        1,
    )
    assert (by_key["default"]["requests"], by_key["default"]["inspection_blocked"]) == (2, 1)
    assert by_key["-"]["auth_failure"] == 1
    assert data["users"] == [
        {
            "principal": "app",
            "end_user": "jo@example.com",
            "requests": 2,
            "input_tokens": 24,
            "output_tokens": 14,
        }
        | dict.fromkeys(
            (
                "cost_micros",
                "errors",
                "auth_failure",
                "policy_denied",
                "rate_limited",
                "inspection_blocked",
                "inspection_flagged",
            ),
            0,
        )
    ]
    one = client.get("/admin/api/overview?range=30d&principal=app").json()
    assert one["bucket"] == "day" and one["totals"]["requests"] == 3
    # The refused model is not configured here, so it is counted under "-" (see the activity view for names).
    assert [m["model"] for m in one["models"]] == [CLAUDE, "-"]
    assert client.get("/admin/api/overview?range=1y").status_code == 400

    events = client.get("/admin/api/events").json()["events"]
    assert [e["event"] for e in events[:3]] == [
        "admin_login",
        "auth_failure",
        "inspection_blocked",
    ]  # newest first
    assert len(events) == 7
    assert (
        "TOP SECRET" not in client.get("/admin/api/events").text
        and "AKIA" not in client.get("/admin/api/events").text
    )
    assert len(client.get("/admin/api/events?principal=app").json()["events"]) == 3
    assert len(client.get("/admin/api/events?event=policy_denied").json()["events"]) == 1
    assert len(client.get("/admin/api/events?q=jo@example").json()["events"]) == 2
    assert len(client.get("/admin/api/events?limit=2").json()["events"]) == 2

    keys = client.get("/admin/api/keys").json()
    assert keys["manageable"] is False
    assert {k["id"]: k["source"] for k in keys["keys"]} == {"app": "file", "default": "env"}
    assert "key_sha256" not in str(keys) and keys["keys"][0]["last_used"]
    # without Redis, keys cannot be created here
    assert client.post("/admin/api/keys", json={"id": "x"}, headers=admin(client, mock)).status_code == 409


def test_usage_is_shared_between_replicas(gateway, mock, server):
    one = gateway(redis=fake_redis(server), **ADMIN_SETTINGS)
    two = gateway(redis=fake_redis(server), **ADMIN_SETTINGS)
    chat(one)
    chat(two)
    chat(two)
    one.portal.call(one.app.state.security.usage.flush)
    admin(two, mock)
    assert two.get("/admin/api/me").json()["shared_store"] is True
    data = two.get("/admin/api/overview").json()
    assert (data["totals"]["requests"], data["totals"]["input_tokens"]) == (3, 36)
    assert (
        len([e for e in two.get("/admin/api/events").json()["events"] if e["event"] == "request_completed"])
        == 3
    )
    assert two.get("/admin/api/keys").json()["keys"][0]["last_used"]


# ------------------------------------------------------------------ key management


def test_key_lifecycle(gateway, mock, server):
    client = gateway(
        audit_log=True,
        redis=fake_redis(server),
        security={"keys": [{"id": "from-file", "key_sha256": "0" * 64}]},
        **ADMIN_SETTINGS,
    )
    other = gateway(redis=fake_redis(server), key_refresh_seconds=1, **ADMIN_SETTINGS)
    events = audit_events(client)
    csrf = admin(client, mock)

    assert client.post("/admin/api/keys", json={"id": "team-a"}).status_code == 403  # no CSRF token
    body = {
        "id": "team-a",
        "owner": "Team A",
        "models": ["anthropic.*"],
        "limits": {"requests_per_minute": 2},
    }
    made = client.post("/admin/api/keys", json=body, headers=csrf)
    assert made.status_code == 201
    secret = made.json()["secret"]
    assert secret.startswith("mgw_") and "key_sha256" not in made.text
    stored = client.portal.call(fake_redis(server).hget, "mgw:keys", "team-a")
    assert secret not in stored and hashlib.sha256(secret.encode()).hexdigest() in stored

    assert chat(client, headers=bearer(secret)).status_code == 200
    assert chat(client, "openai.gpt-oss-120b", headers=bearer(secret)).status_code == 403
    assert chat(client, headers=bearer(secret)).status_code == 429  # 2 requests/min from the key's own limits
    listed = {k["id"]: k for k in client.get("/admin/api/keys").json()["keys"]}
    assert listed["team-a"] | {"last_used": 0, "created_at": 0} == {
        "id": "team-a",
        "disabled": False,
        "owner": "Team A",
        "note": None,
        "expires_at": None,
        "created_at": 0,
        "tier": None,
        "user": None,
        "models": ["anthropic.*"],
        "endpoints": None,
        "max_tokens": None,
        "limits": {
            "requests_per_minute": 2,
            "tokens_per_minute": None,
            "tokens_per_day": None,
            "concurrent": None,
            "budget_per_month": None,
        },
        "inspect": None,
        "controls": {"dlp": None, "guardrail": None, "output": None, "record": None},
        "recording": False,
        "source": "managed",
        "expired": False,
        "last_used": 0,
    }

    # the other replica picks the key up on its next refresh
    deadline = time.time() + 5
    while chat(other, headers=bearer(secret)).status_code == 401:  # then 429: the limit is shared too
        assert time.time() < deadline, "key never reached the second replica"
        time.sleep(0.2)

    # validation and conflicts
    for bad in ({"id": "team-a"}, {"id": "from-file"}, {"id": "default"}):
        assert client.post("/admin/api/keys", json=bad, headers=csrf).status_code == 409
    assert client.post("/admin/api/keys", json={"id": "bad id!"}, headers=csrf).status_code == 400
    assert (
        client.post("/admin/api/keys", json={"id": "x", "limits": {"rpm": 1}}, headers=csrf).status_code
        == 400
    )
    assert client.patch("/admin/api/keys/from-file", json={"disabled": True}, headers=csrf).status_code == 409
    assert client.delete("/admin/api/keys/nope", headers=csrf).status_code == 404

    # edit: the id and the hash cannot be changed through the API
    edit = {"limits": {"requests_per_minute": 100}, "models": None, "id": "renamed", "key_sha256": "f" * 64}
    assert client.patch("/admin/api/keys/team-a", json=edit, headers=csrf).json()["key"]["id"] == "team-a"
    assert chat(client, "openai.gpt-oss-120b", headers=bearer(secret)).status_code == 200

    # disable -> refused; enable -> works
    client.patch("/admin/api/keys/team-a", json={"disabled": True}, headers=csrf)
    assert chat(client, headers=bearer(secret)).status_code == 401
    client.patch("/admin/api/keys/team-a", json={"disabled": False}, headers=csrf)
    assert chat(client, headers=bearer(secret)).status_code == 200

    # expiry
    client.patch("/admin/api/keys/team-a", json={"expires_at": "2020-01-01T00:00:00Z"}, headers=csrf)
    assert chat(client, headers=bearer(secret)).status_code == 401
    assert {k["id"]: k for k in client.get("/admin/api/keys").json()["keys"]}["team-a"]["expired"] is True
    client.patch("/admin/api/keys/team-a", json={"expires_at": None}, headers=csrf)

    # rotate: old secret dies, new one works
    rotated = client.post("/admin/api/keys/team-a/rotate", headers=csrf).json()["secret"]
    assert rotated != secret
    assert chat(client, headers=bearer(secret)).status_code == 401
    assert chat(client, headers=bearer(rotated)).status_code == 200

    assert client.delete("/admin/api/keys/team-a", headers=csrf).json() == {"deleted": "team-a"}
    assert chat(client, headers=bearer(rotated)).status_code == 401
    actions = [(e["action"], e["key_id"], e["admin"]) for e in events.read() if e["event"] == "admin_action"]
    assert [a[0] for a in actions] == [
        "create_key",
        "update_key",
        "update_key",
        "update_key",
        "update_key",
        "update_key",
        "rotate_key",
        "delete_key",
    ]
    assert all(a[1:] == ("team-a", "admin@example.com") for a in actions)


def test_managed_keys_load_at_startup_and_survive_redis_outage(gateway, mock, server):
    first = gateway(redis=fake_redis(server), **ADMIN_SETTINGS)
    secret = first.post("/admin/api/keys", json={"id": "svc"}, headers=admin(first, mock)).json()["secret"]
    # a gateway without the admin UI still honours keys managed elsewhere
    plain = gateway(redis=fake_redis(server), api_key="")
    assert chat(plain, headers=bearer(secret)).status_code == 200
    server.connected = False
    plain.portal.call(plain.app.state.security.keys.refresh)
    assert chat(plain, headers=bearer(secret)).status_code == 200  # last known keys stay in force


# ------------------------------------------------------------------ hardening


def test_client_supplied_model_names_cannot_break_or_bloat_the_dashboard(gateway, mock):
    client = gateway(models={"models": [{"id": CLAUDE}]}, **ADMIN_SETTINGS)
    assert chat(client).status_code == 200
    assert chat(client, model="made\tup\x00name").status_code == 200  # the mock accepts any model
    for i in range(5):
        assert chat(client, model=f"missing-{i}").status_code == 404
    admin(client, mock)
    data = client.get("/admin/api/overview")
    assert data.status_code == 200
    names = {m["model"] for m in data.json()["models"]}
    assert names == {CLAUDE, "made up name", "-"}  # refused names are counted together
    assert data.json()["totals"]["requests"] == 7
    # The activity view still shows what was asked for.
    asked = {e.get("model") for e in client.get("/admin/api/events").json()["events"]}
    assert "missing-0" in asked


def test_a_malformed_stored_rollup_field_is_ignored(gateway, mock):
    client = gateway(**ADMIN_SETTINGS)
    chat(client)
    store = client.app.state.security.usage
    hour = next(iter(store._rollups["model"]))
    for kind in store._rollups:
        store._rollups[kind][hour]["a\tb\tc\trequests"] = 9
    admin(client, mock)
    data = client.get("/admin/api/overview")
    assert data.status_code == 200 and data.json()["totals"]["requests"] == 1


def test_non_ascii_state_and_csrf_are_refused_not_crashed(gateway, mock):
    client = gateway(**ADMIN_SETTINGS)
    client.get("/admin/login", follow_redirects=False)
    assert client.get("/admin/callback?code=x&state=%C3%A9").status_code == 400
    admin(client, mock)
    odd = client.post("/admin/api/logout", headers={"x-csrf-token": "\u00e9".encode("latin-1")})
    assert odd.status_code == 403


def test_sign_in_works_when_the_monotonic_clock_is_near_zero(gateway, mock, monkeypatch):
    """On a host that has just booted, time.monotonic() is small; the first key fetch must still happen."""
    import mantle_gateway.admin.oidc as oidc

    class Clock:
        @staticmethod
        def monotonic():
            return 5.0

    monkeypatch.setattr(oidc, "time", Clock)
    client = gateway(**ADMIN_SETTINGS)
    assert sign_in(client, mock).status_code == 302
