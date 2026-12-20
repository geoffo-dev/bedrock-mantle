"""Self-service key portal: users issue their own keys, limits come from tiers and count per person."""

from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from fakeredis import FakeAsyncRedis, FakeServer
from fastapi.testclient import TestClient

import mantle_gateway
from tests.conftest import AUTH, audit_events
from tests.mock_oidc import ADMIN, OTHER, POWER, USER, VIEWER
from tests.test_admin import ADMIN_SETTINGS, bearer, chat

PORTAL = {**ADMIN_SETTINGS, "self_service_enabled": True}
TIERS = {
    "tiers": [
        {"name": "power", "groups": ["mantle-power"], "limits": {"requests_per_minute": 50}},
        {"name": "standard", "limits": {"requests_per_minute": 3}, "max_tokens": 500},
    ]
}


@pytest.fixture
def server():
    return FakeServer()


def fake_redis(server):
    return FakeAsyncRedis(server=server, decode_responses=True)


def sign_in(client, mock, user, site="portal"):
    """Sign `user` in to /portal (or /admin) and return headers for mutating calls."""
    mock.state.oidc["user"] = user
    client.cookies.clear()
    start = client.get(f"/{site}/login", follow_redirects=False)
    to_idp = urlsplit(start.headers["location"])
    idp = TestClient(mock, base_url="http://mantle.test").get(
        f"{to_idp.path}?{to_idp.query}", follow_redirects=False
    )
    back = urlsplit(idp.headers["location"])
    done = client.get(f"{back.path}?{back.query}", follow_redirects=False)
    if done.status_code != 302:
        return done
    return {"x-csrf-token": client.get(f"/{site}/api/me").json()["csrf"]}


def new_key(client, headers, name="laptop"):
    made = client.post("/portal/api/keys", json={"name": name}, headers=headers)
    assert made.status_code == 201, made.text
    return made.json()["key"]["id"], made.json()["secret"]


def test_portal_is_off_by_default_and_needs_sign_in_config(gateway):
    client = gateway(**ADMIN_SETTINGS)
    for path in ("/portal", "/portal/login", "/portal/api/me", "/portal/static/portal.js"):
        assert client.get(path).status_code == 404
    with pytest.raises(ValueError, match="SELF_SERVICE_ENABLED=true requires PORTAL_BASE_URL"):
        gateway(self_service_enabled=True)
    with pytest.raises(ValueError, match="OIDC_USER_VALUE"):
        gateway(**PORTAL, oidc_user_value="")


def test_sign_in_needs_the_user_group_and_sessions_do_not_cross(gateway, mock, server):
    client = gateway(audit_log=True, redis=fake_redis(server), **PORTAL)
    events = audit_events(client)
    assert client.get("/portal", follow_redirects=False).headers["location"] == "/portal/login"
    start = client.get("/portal/login", follow_redirects=False)
    assert parse_qs(urlsplit(start.headers["location"]).query)["redirect_uri"] == [
        "http://testserver/portal/callback"
    ]

    refused = sign_in(client, mock, VIEWER)
    assert refused.status_code == 403 and "viewer@example.com" in refused.text
    assert client.get("/portal/api/me").status_code == 401

    headers = sign_in(client, mock, USER)
    me = client.get("/portal/api/me").json()
    assert me["version"] == mantle_gateway.__version__
    assert (me["email"], me["tier"], me["max_keys"], me["key_days"], me["available"], me["blocked"]) == (
        "jo@example.com",
        None,
        3,
        90,
        True,
        False,
    )
    page = client.get("/portal")
    assert page.status_code == 200 and 'data-base="/portal"' in page.text
    assert client.get("/portal/static/common.js").status_code == 200
    assert [e["event"] for e in events.read()] == ["portal_denied", "portal_login"]
    assert events[1]["user"] == "jo@example.com" and "admin" not in events[1]

    # a portal session is not an admin session, even if its cookie is presented under the admin name
    assert client.get("/admin/api/me").status_code == 401
    stolen = client.cookies.get("mgw_portal_session")
    client.cookies.set("mgw_admin_session", stolen, path="/admin")
    assert client.get("/admin/api/me").status_code == 401
    assert client.get("/admin/api/keys").status_code == 401
    # ... an API key does not open the portal, and the portal session does not open /v1
    assert client.get("/portal/api/keys", headers=AUTH).status_code == 200  # the cookie, not the key
    client.cookies.clear()
    assert client.get("/portal/api/keys", headers=AUTH).status_code == 401
    client.cookies.set("mgw_portal_session", stolen, path="/portal")
    assert chat(client, headers={}).status_code == 401
    assert client.post("/portal/api/keys", json={"name": "x"}).status_code == 403  # no CSRF token
    assert client.post("/portal/api/keys", json={"name": "x"}, headers=headers).status_code == 201

    # admins may use the portal too; anyone may with OIDC_USER_VALUE=*
    assert isinstance(sign_in(client, mock, ADMIN), dict)
    anyone = gateway(redis=fake_redis(server), **PORTAL, oidc_user_value="*")
    assert isinstance(sign_in(anyone, mock, VIEWER), dict)


def test_key_lifecycle_and_ownership(gateway, mock, server):
    client = gateway(audit_log=True, redis=fake_redis(server), **PORTAL)
    events = audit_events(client)
    jo = sign_in(client, mock, USER)
    assert client.post("/portal/api/keys", json={"name": "bad name!"}, headers=jo).status_code == 400
    key_id, secret = new_key(client, jo)
    assert key_id == "jo@example.com-laptop" and secret.startswith("mgw_")
    assert client.post("/portal/api/keys", json={"name": "laptop"}, headers=jo).status_code == 409
    assert chat(client, headers=bearer(secret)).status_code == 200

    listed = client.get("/portal/api/keys").json()["keys"]
    assert [k["id"] for k in listed] == [key_id] and "key_sha256" not in str(listed)
    assert listed[0]["last_used"] and not listed[0]["expired"]
    expires = datetime.fromisoformat(listed[0]["expires_at"])
    assert timedelta(days=89) < expires - datetime.now(UTC) < timedelta(days=91)
    usage = client.get("/portal/api/usage").json()
    assert usage["totals"]["requests"] == 1 and [k["principal"] for k in usage["keys"]] == [key_id]
    assert "users" not in usage

    # another person sees and can touch nothing of Jo's, and their usage is separate
    chat(client)  # traffic on the shared API_KEY
    sam = sign_in(client, mock, OTHER)
    assert client.get("/portal/api/keys").json()["keys"] == []
    assert client.get("/portal/api/usage").json()["totals"]["requests"] == 0
    for method, path in (("post", "/rotate"), ("post", "/renew"), ("delete", "")):
        gone = getattr(client, method)(f"/portal/api/keys/{key_id}{path}", headers=sam)
        assert gone.status_code == 404
    assert chat(client, headers=bearer(secret)).status_code == 200

    # the limit on the number of keys
    for name in ("a", "b", "c"):
        new_key(client, sam, name)
    full = client.post("/portal/api/keys", json={"name": "d"}, headers=sam)
    assert full.status_code == 409 and "3 keys" in full.json()["error"]["message"]

    # rotate: new secret, old refused; renew keeps the secret; delete ends it
    jo = sign_in(client, mock, USER)
    rotated = client.post(f"/portal/api/keys/{key_id}/rotate", headers=jo).json()["secret"]
    assert chat(client, headers=bearer(secret)).status_code == 401
    assert chat(client, headers=bearer(rotated)).status_code == 200
    assert client.post(f"/portal/api/keys/{key_id}/renew", headers=jo).status_code == 200
    assert chat(client, headers=bearer(rotated)).status_code == 200
    assert client.delete(f"/portal/api/keys/{key_id}", headers=jo).status_code == 200
    assert chat(client, headers=bearer(rotated)).status_code == 401
    actions = [(e["user"], e["action"]) for e in events.read() if e["event"] == "portal_action"]
    assert actions[0] == ("jo@example.com", "create_key")
    assert [a for _, a in actions[-3:]] == ["rotate_key", "renew_key", "delete_key"]


def test_people_see_their_own_requests_only_and_never_content(gateway, mock, server):
    redis = fake_redis(server)
    client = gateway(redis=redis, **PORTAL, audit_log=True, audit_log_content=True, dlp_enabled=True)
    jo = sign_in(client, mock, USER)
    _, laptop = new_key(client, jo, "laptop")
    _, ci = new_key(client, jo, "ci")
    assert chat(client, text="a very private question", headers=bearer(laptop)).status_code == 200
    assert chat(client, text="key AKIAABCDEFGHIJKLMNOP", headers=bearer(ci)).status_code == 400
    chat(client, text="someone else entirely")  # API_KEY traffic
    sam = sign_in(client, mock, OTHER)
    chat(client, headers=bearer(new_key(client, sam)[1]))
    assert [e["principal"] for e in client.get("/portal/api/events").json()["events"]] == [
        "sam@example.com-laptop"
    ]
    assert client.get("/portal/api/events?key=jo@example.com-laptop").json()["events"] == []

    sign_in(client, mock, USER)
    rows = client.get("/portal/api/events").json()["events"]
    assert [(e["principal"], e["event"], e["status"]) for e in rows] == [
        ("jo@example.com-ci", "inspection_blocked", 400),
        ("jo@example.com-laptop", "request_completed", 200),
    ]
    assert rows[0]["findings"][0]["detector"] == "aws_access_key" and rows[1]["input_tokens"] > 0
    assert "client_ip" not in rows[0] and "content" not in rows[0]
    only = client.get("/portal/api/events?key=jo@example.com-laptop").json()["events"]
    assert [e["principal"] for e in only] == ["jo@example.com-laptop"]

    # captured prompt text goes to the audit log only: not to the portal, the admin API or Redis
    boss = sign_in(client, mock, ADMIN, "admin")
    assert boss and "private question" not in client.get("/admin/api/events").text
    stream = client.portal.call(redis.xrange, "mgw:events")
    assert len(stream) >= 4 and "private question" not in str(stream) and '"content":' not in str(stream)


def test_keys_expire_and_can_be_renewed(gateway, mock, server):
    redis = fake_redis(server)
    client = gateway(redis=redis, **PORTAL, self_service_key_days=30)
    jo = sign_in(client, mock, USER)
    key_id, secret = new_key(client, jo)
    entry = client.app.state.security.identity.managed_entries[key_id]
    lapsed = entry.model_copy(update={"expires_at": datetime.now(UTC) - timedelta(minutes=1)})
    client.portal.call(client.app.state.security.keys.put, lapsed)
    assert chat(client, headers=bearer(secret)).status_code == 401
    assert client.get("/portal/api/keys").json()["keys"][0]["expired"] is True
    assert client.post(f"/portal/api/keys/{key_id}/renew", headers=jo).status_code == 200
    assert chat(client, headers=bearer(secret)).status_code == 200

    forever = gateway(redis=fake_redis(server), **PORTAL, self_service_key_days=0)
    jo = sign_in(forever, mock, USER)
    new_key(forever, jo, "second")
    keys = {k["id"]: k for k in forever.get("/portal/api/keys").json()["keys"]}
    assert keys["jo@example.com-second"]["expires_at"] is None


def test_tier_limits_are_counted_per_person_across_keys(gateway, mock, server):
    client = gateway(redis=fake_redis(server), security=TIERS, **PORTAL)
    jo = sign_in(client, mock, USER)
    me = client.get("/portal/api/me").json()
    assert (me["tier"], me["limits"]["requests_per_minute"], me["max_tokens"]) == ("standard", 3, 500)
    _, first = new_key(client, jo, "one")
    _, second = new_key(client, jo, "two")
    assert [chat(client, headers=bearer(k)).status_code for k in (first, second, first)] == [200] * 3
    limited = chat(client, headers=bearer(second))  # a second key does not buy a second allowance
    assert limited.status_code == 429 and "requests_per_minute" in limited.json()["error"]["message"]

    # another person in the same tier has their own allowance; a member of the power group gets its tier
    sam = sign_in(client, mock, OTHER)
    assert chat(client, headers=bearer(new_key(client, sam)[1])).status_code == 200
    pat = sign_in(client, mock, POWER)
    assert client.get("/portal/api/me").json()["tier"] == "power"
    _, power_key = new_key(client, pat)
    assert [chat(client, headers=bearer(power_key)).status_code for _ in range(6)] == [200] * 6

    # API_KEY traffic and admin-made keys are unaffected by tiers unless they name one
    assert [chat(client).status_code for _ in range(5)] == [200] * 5


def test_tier_follows_group_changes_at_next_sign_in(gateway, mock, server):
    client = gateway(redis=fake_redis(server), security=TIERS, **PORTAL)
    jo = sign_in(client, mock, USER)
    key_id, secret = new_key(client, jo)
    identity = client.app.state.security.identity
    assert identity.managed_entries[key_id].tier == "standard"
    sign_in(client, mock, {**USER, "roles": ["mantle-user", "mantle-power"]})
    client.get("/portal/api/keys")
    assert identity.managed_entries[key_id].tier == "power"
    assert [chat(client, headers=bearer(secret)).status_code for _ in range(5)] == [200] * 5


def test_tiers_in_the_security_file(gateway):
    client = gateway(
        security={
            **TIERS,
            "keys": [{"id": "team", "key_sha256": bearer_hash("team-key"), "tier": "standard"}],
        }
    )
    assert [chat(client, headers=bearer("team-key")).status_code for _ in range(4)] == [200, 200, 200, 429]
    with pytest.raises(ValueError, match="unknown tier"):
        gateway(security={"keys": [{"id": "team", "key_sha256": "0" * 64, "tier": "nope"}]})
    with pytest.raises(ValueError, match="Duplicate tier"):
        gateway(security={"tiers": [{"name": "a"}, {"name": "a"}]})


def bearer_hash(key: str) -> str:
    import hashlib

    return hashlib.sha256(key.encode()).hexdigest()


def test_admin_sees_people_and_can_block_them(gateway, mock, server):
    client = gateway(audit_log=True, redis=fake_redis(server), security=TIERS, **PORTAL)
    other = gateway(redis=fake_redis(server), security=TIERS, **PORTAL, key_refresh_seconds=1)
    events = audit_events(client)
    jo = sign_in(client, mock, USER)
    _, one = new_key(client, jo, "one")
    _, two = new_key(client, jo, "two")
    chat(client, headers=bearer(one))
    chat(client, headers=bearer(two))

    boss = sign_in(client, mock, ADMIN, "admin")
    assert client.get("/admin/api/me").json()["self_service"] is True
    people = client.get("/admin/api/users").json()
    assert people["manageable"] is True and len(people["users"]) == 1
    person = people["users"][0]
    assert (person["owner"], person["tier"], person["requests"], person["blocked"]) == (
        "jo@example.com",
        "standard",
        2,
        None,
    )
    assert sorted(k["id"] for k in person["keys"]) == ["jo@example.com-one", "jo@example.com-two"]
    keys = {k["id"]: k for k in client.get("/admin/api/keys").json()["keys"]}
    assert keys["jo@example.com-one"]["user"] == "u-3" and keys["jo@example.com-one"]["tier"] == "standard"
    assert [t["name"] for t in client.get("/admin/api/keys").json()["tiers"]] == ["power", "standard"]

    assert client.post("/admin/api/users/block", json={"user": "u-3", "blocked": True}).status_code == 403
    assert (
        client.post(
            "/admin/api/users/block", json={"user": "nobody", "blocked": True}, headers=boss
        ).status_code
        == 404
    )
    done = client.post("/admin/api/users/block", json={"user": "u-3", "blocked": True}, headers=boss)
    assert done.status_code == 200
    assert chat(client, headers=bearer(one)).status_code == 401
    assert chat(client, headers=bearer(two)).status_code == 401
    blocked = client.get("/admin/api/users").json()["users"][0]["blocked"]
    assert blocked["by"] == "admin@example.com"

    import time

    deadline = time.time() + 5  # the other replica picks the block up on its next refresh
    while chat(other, headers=bearer(one)).status_code != 401 and time.time() < deadline:
        time.sleep(0.2)
    assert chat(other, headers=bearer(one)).status_code == 401

    # the blocked person can still sign in and delete keys, but not create, rotate or renew
    jo = sign_in(client, mock, USER)
    assert client.get("/portal/api/me").json()["blocked"] is True
    assert client.post("/portal/api/keys", json={"name": "three"}, headers=jo).status_code == 403
    assert client.post("/portal/api/keys/jo@example.com-one/rotate", headers=jo).status_code == 403
    assert client.post("/portal/api/keys/jo@example.com-one/renew", headers=jo).status_code == 403

    boss = sign_in(client, mock, ADMIN, "admin")
    client.post("/admin/api/users/block", json={"user": "u-3", "blocked": False}, headers=boss)
    assert chat(client, headers=bearer(one)).status_code == 200
    admin_actions = [(e["action"], e.get("detail")) for e in events.read() if e["event"] == "admin_action"]
    assert admin_actions == [("block_user", "jo@example.com"), ("unblock_user", "jo@example.com")]

    # an admin can give one key its own tier, but not one that does not exist
    patch = client.patch("/admin/api/keys/jo@example.com-one", json={"tier": "nope"}, headers=boss)
    assert patch.status_code == 400
    assert (
        client.patch("/admin/api/keys/jo@example.com-one", json={"tier": "power"}, headers=boss).status_code
        == 200
    )


def test_without_redis_the_portal_cannot_issue_keys(gateway, mock):
    client = gateway(**PORTAL)
    jo = sign_in(client, mock, USER)
    assert client.get("/portal/api/me").json()["available"] is False
    assert client.get("/portal/api/keys").json() == {"keys": []}
    assert client.post("/portal/api/keys", json={"name": "x"}, headers=jo).status_code == 409


def test_portal_can_run_without_the_admin_ui(gateway, mock, server):
    settings = {
        **PORTAL,
        "admin_ui_enabled": False,
        "admin_base_url": "",
        "portal_base_url": "http://testserver",
    }
    client = gateway(redis=fake_redis(server), **settings)
    assert client.get("/admin", follow_redirects=False).status_code == 404
    jo = sign_in(client, mock, USER)
    assert chat(client, headers=bearer(new_key(client, jo)[1])).status_code == 200


def test_an_unverified_email_address_does_not_name_keys(gateway, mock, server):
    """Some providers let people type any address into their profile; it must not label their keys."""
    client = gateway(redis=fake_redis(server), **PORTAL)
    claimed = {**OTHER, "email": USER["email"], "email_verified": False}
    headers = sign_in(client, mock, claimed)
    me = client.get("/portal/api/me").json()
    assert me["email"] == "" and me["name"] == "Sam Other"
    key_id, _ = new_key(client, headers)
    assert key_id == "u-4-laptop"
    entry = client.app.state.security.identity.managed_entries[key_id]
    assert entry.owner == "Sam Other" and entry.user == "u-4"
    # A verified address (or a provider that does not say) is used as before.
    headers = sign_in(client, mock, {**USER, "email_verified": True})
    assert new_key(client, headers)[0] == "jo@example.com-laptop"
