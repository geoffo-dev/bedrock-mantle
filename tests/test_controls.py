"""Content controls and limits per tier, per person and per key."""

import time

from fakeredis import FakeServer

from tests.conftest import AUTH, audit_events
from tests.mock_oidc import ADMIN, OTHER, USER
from tests.test_admin import ADMIN_SETTINGS, admin, bearer, chat
from tests.test_portal import PORTAL, fake_redis, new_key, sign_in
from tests.test_security import AWS_KEY, key

GREETING = {"custom": [{"name": "greeting", "pattern": "Hi from", "action": "redact"}]}


def leak(client, headers=AUTH) -> int:
    return chat(client, text=f"my key is {AWS_KEY}", headers=headers).status_code


def test_dlp_can_be_switched_per_key_and_by_default(gateway):
    security = {
        "defaults": {"controls": {"dlp": False}},
        "keys": [key("strict", "s", controls={"dlp": True}), key("plain", "p")],
    }
    client = gateway(dlp_enabled=True, security=security)
    assert leak(client, bearer("p")) == 200  # the default switches scanning off
    assert leak(client, bearer("s")) == 400  # one key switches it back on
    # A control cannot run without its engine: on for the key, but DLP is not enabled here.
    assert leak(gateway(security=security), bearer("s")) == 200


def test_guardrail_and_dlp_are_separate_switches(gateway, mock):
    security = {
        "keys": [
            key("no-guardrail", "g", controls={"guardrail": False}),
            key("no-dlp", "d", controls={"dlp": False}),
            key("exempt", "x", inspect=False, controls={"dlp": True}),
        ]
    }
    client = gateway(dlp_enabled=True, guardrail_id="gr-1", security=security)
    forbidden = "tell me about FORBIDDEN things"
    assert chat(client, text=forbidden).status_code == 400
    assert leak(client) == 400
    assert chat(client, text=forbidden, headers=bearer("g")).status_code == 200
    assert leak(client, bearer("g")) == 400
    calls = len([c for c in mock.state.calls if c["path"].startswith("/guardrail")])
    assert (
        leak(client, bearer("d")) == 200
        and chat(client, text=forbidden, headers=bearer("d")).status_code == 400
    )
    assert len([c for c in mock.state.calls if c["path"].startswith("/guardrail")]) == calls + 2
    # inspect: false still exempts a key from everything
    assert leak(client, bearer("x")) == 200
    assert chat(client, text=forbidden, headers=bearer("x")).status_code == 200


def test_output_inspection_per_key(gateway):
    said = lambda r: r.json()["choices"][0]["message"]["content"]  # noqa: E731
    keys = [key("on", "on", controls={"output": True}), key("off", "off", controls={"output": False})]
    client = gateway(dlp_enabled=True, security={"dlp": GREETING, "keys": keys})
    assert said(chat(client)).startswith("Hi from")  # INSPECT_OUTPUT is off
    assert said(chat(client, headers=bearer("on"))).startswith("[REDACTED:greeting]")
    client = gateway(dlp_enabled=True, inspect_output=True, security={"dlp": GREETING, "keys": keys})
    assert said(chat(client)).startswith("[REDACTED:greeting]")
    assert said(chat(client, headers=bearer("off"))).startswith("Hi from")
    assert said(chat(client, headers=bearer("on"))).startswith("[REDACTED:greeting]")


def test_controls_follow_the_tier_and_the_person(gateway, mock):
    server = FakeServer()
    security = {
        "tiers": [
            {
                "name": "standard",
                "limits": {"requests_per_minute": 2},
                "controls": {"dlp": False},
            }
        ]
    }
    settings = dict(dlp_enabled=True, security=security, **PORTAL)
    client = gateway(audit_log=True, redis=fake_redis(server), **settings)
    other = gateway(redis=fake_redis(server), key_refresh_seconds=1, **settings)
    events = audit_events(client)
    jo = sign_in(client, mock, USER)
    _, one = new_key(client, jo, "one")
    _, two = new_key(client, jo, "two")
    _, sams = new_key(client, sign_in(client, mock, OTHER))
    assert leak(client) == 400  # the gateway default still scans
    assert leak(client, bearer(one)) == 200  # the tier does not
    assert [chat(client, headers=bearer(k)).status_code for k in (two, one)] == [200, 429]

    boss = sign_in(client, mock, ADMIN, "admin")
    assert client.get("/admin/api/me").json()["controls"] == {
        "dlp": True,
        "guardrail": False,
        "output": False,
        "record": False,
    }
    tier = client.get("/admin/api/keys").json()["tiers"][0]
    assert tier["controls"] == {"dlp": False, "guardrail": None, "output": None, "record": None}
    put = lambda body, headers=boss: client.put("/admin/api/users/policy", json=body, headers=headers)  # noqa: E731
    assert put({"user": "u-3", "policy": {}}, headers={}).status_code == 403
    assert put({"user": "nobody", "policy": {"max_tokens": 5}}).status_code == 404
    assert put({"user": "u-3", "policy": {"limits": {"budget_per_month": -1}}}).status_code == 400
    assert put({"user": "u-3", "policy": {"contorls": {}}}).status_code == 400
    assert put({"user": "u-3", "policy": "strict"}).status_code == 400
    wanted = {"limits": {"requests_per_minute": 50, "budget_per_month": 20}, "controls": {"dlp": True}}
    assert put({"user": "u-3", "policy": wanted}).status_code == 200

    # Jo's keys now scan and share the higher limit; Sam still follows the tier.
    assert leak(client, bearer(one)) == 400 and leak(client, bearer(two)) == 400
    assert all(chat(client, headers=bearer(k)).status_code == 200 for k in (one, two, one))
    assert leak(client, bearer(sams)) == 200
    people = {p["owner"]: p for p in client.get("/admin/api/users").json()["users"]}
    mine = people["jo@example.com"]
    assert mine["policy"]["controls"] == {"dlp": True, "guardrail": None, "output": None, "record": None}
    assert mine["policy"]["limits"]["requests_per_minute"] == 50
    assert mine["effective"]["limits"]["requests_per_minute"] == 50 and mine["budget"]["limit"] == 20
    assert people["sam@example.com"]["policy"] is None
    assert people["sam@example.com"]["effective"]["limits"]["requests_per_minute"] == 2

    # A setting on one key wins over the person's.
    one_id = "jo@example.com-one"
    patched = client.patch(f"/admin/api/keys/{one_id}", json={"controls": {"dlp": False}}, headers=boss)
    assert patched.status_code == 200 and patched.json()["key"]["controls"]["dlp"] is False
    assert leak(client, bearer(one)) == 200 and leak(client, bearer(two)) == 400
    bad = client.patch(f"/admin/api/keys/{one_id}", json={"controls": {"dlp": "maybe"}}, headers=boss)
    assert bad.status_code == 400

    deadline = time.time() + 5  # the other replica picks the person's settings up on its next refresh
    while leak(other, bearer(two)) != 400 and time.time() < deadline:
        time.sleep(0.2)
    assert leak(other, bearer(two)) == 400

    sign_in(client, mock, USER)
    me = client.get("/portal/api/me").json()
    assert me["limits"]["requests_per_minute"] == 50 and me["budget"]["limit"] == 20

    boss = sign_in(client, mock, ADMIN, "admin")
    assert put({"user": "u-3", "policy": None}, headers=boss).status_code == 200
    assert leak(client, bearer(two)) == 429  # back on the tier's two requests a minute
    person = client.get("/admin/api/users").json()["users"][0]
    assert person["policy"] is None and person["effective"]["controls"]["dlp"] is False
    actions = [(e["action"], e.get("detail")) for e in events.read() if e["event"] == "admin_action"]
    assert ("set_user_policy", "jo@example.com: controls, limits") in actions
    assert actions[-1] == ("set_user_policy", "jo@example.com: cleared")


def test_admin_sets_controls_when_creating_a_key(gateway, mock):
    client = gateway(dlp_enabled=True, redis=fake_redis(FakeServer()), **ADMIN_SETTINGS)
    headers = admin(client, mock)
    made = client.post(
        "/admin/api/keys", json={"id": "batch", "controls": {"dlp": False}}, headers=headers
    ).json()
    assert made["key"]["controls"] == {"dlp": False, "guardrail": None, "output": None, "record": None}
    assert leak(client, bearer(made["secret"])) == 200
    limits = {"limits": {"requests_per_minute": 1}, "controls": {"dlp": None}}
    assert client.patch("/admin/api/keys/batch", json=limits, headers=headers).status_code == 200
    assert leak(client, bearer(made["secret"])) == 400
    assert leak(client, bearer(made["secret"])) == 429
