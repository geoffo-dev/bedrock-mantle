"""Recording prompt and response text for the admin UI: the `record` control."""

import time

from fakeredis import FakeServer

from mantle_gateway.security.usage_store import MemoryUsageStore
from tests.conftest import AUTH, audit_events, sse_events
from tests.mock_oidc import ADMIN, USER
from tests.test_admin import ADMIN_SETTINGS, CLAUDE, admin, bearer, chat
from tests.test_portal import PORTAL, fake_redis, new_key, sign_in
from tests.test_security import AWS_KEY, key

ON = {"controls": {"record": True}}
SECURITY = {"keys": [key("watched", "w", **ON), key("plain", "p")]}
RECORDING = dict(activity_content=True, security=SECURITY, **ADMIN_SETTINGS)


def events(client, **params) -> list[dict]:
    return client.get("/admin/api/events", params=params).json()["events"]


def content(client, request_id: str):
    return client.get(f"/admin/api/events/{request_id}/content")


def test_recording_is_off_unless_the_gateway_and_the_key_allow_it(gateway, mock):
    off = gateway(security=SECURITY, **ADMIN_SETTINGS)  # the key asks, the gateway does not allow
    rid = chat(off, text="secret plan", headers=bearer("w")).headers["x-request-id"]
    admin(off, mock)
    assert off.get("/admin/api/me").json()["controls"]["record"] is False
    assert "has_content" not in events(off)[-1] and content(off, rid).status_code == 404
    assert [k["recording"] for k in off.get("/admin/api/keys").json()["keys"] if k["id"] == "watched"] == [
        False
    ]

    client = gateway(**RECORDING)
    watched = chat(client, text="secret plan", headers=bearer("w")).headers["x-request-id"]
    plain = chat(client, text="other plan", headers=bearer("p")).headers["x-request-id"]
    default = chat(client, text="third plan").headers["x-request-id"]
    assert content(client, watched).status_code == 401  # not signed in
    assert client.get(f"/admin/api/events/{watched}/content", headers=bearer("w")).status_code == 401
    admin(client, mock)
    me = client.get("/admin/api/me").json()
    assert me["controls"]["record"] is True and me["content_days"] == 7
    rows = {e["request_id"]: e for e in events(client) if "status" in e}
    assert rows[watched]["has_content"] is True
    assert "has_content" not in rows[plain] and "has_content" not in rows[default]
    got = content(client, watched).json()
    assert got["request"] == "secret plan" and got["response"] == f"Hi from {CLAUDE}"
    assert (got["principal"], got["days"]) == ("watched", 7)
    assert content(client, plain).status_code == 404 and content(client, default).status_code == 404
    # the text is never in the request list itself
    assert "secret plan" not in client.get("/admin/api/events").text
    recording = {k["id"]: k.get("recording") for k in client.get("/admin/api/keys").json()["keys"]}
    assert recording["watched"] is True and recording["plain"] is False


def test_reading_recorded_text_is_itself_recorded(gateway, mock):
    client = gateway(audit_log=True, **RECORDING)
    log = audit_events(client)
    rid = chat(client, text="hello there", headers=bearer("w")).headers["x-request-id"]
    admin(client, mock)
    assert content(client, rid).status_code == 200
    assert content(client, "missing").status_code == 404
    written = log.read()
    views = [e for e in written if e.get("action") == "view_content"]
    assert len(views) == 1 and views[0]["detail"] == f"{rid} (watched)"
    assert views[0]["admin"] == "admin@example.com" and views[0]["event"] == "admin_action"
    # AUDIT_LOG_CONTENT is off, so the audit log itself holds no text
    assert all("content" not in e for e in written) and "hello there" not in str(written)
    assert events(client, event="admin_action")[0]["action"] == "view_content"


def test_streams_blocked_requests_masking_and_truncation(gateway, mock):
    client = gateway(dlp_enabled=True, audit_content_max_bytes=40, **RECORDING)
    stream = chat(client, text="count to three", headers=bearer("w"), stream=True)
    said = "".join(
        e["choices"][0]["delta"].get("content", "")
        for e in sse_events(stream.text)
        if e != "[DONE]" and e["choices"]
    )
    card = chat(client, text="pay with 4111-1111-1111-1111", headers=bearer("w"))
    blocked = chat(client, text=f"key {AWS_KEY}", headers=bearer("w"))
    long = chat(client, text="word " * 50, headers=bearer("w"))
    messages = {"model": CLAUDE, "max_tokens": 5, "messages": [{"role": "user", "content": "via messages"}]}
    native = client.post("/v1/messages", json=messages, headers=bearer("w"))
    assert (card.status_code, blocked.status_code, native.status_code) == (200, 400, 200)
    admin(client, mock)
    text = lambda r: content(client, r.headers["x-request-id"]).json()  # noqa: E731
    assert text(stream)["request"] == "count to three" and text(stream)["response"] == said != ""
    assert text(card)["request"] == "pay with [REDACTED:credit_card]"
    refused = text(blocked)
    assert AWS_KEY not in refused["request"] and "response" not in refused
    assert text(long)["request"].endswith("…[truncated]") and len(text(long)["request"]) < 60
    assert text(native)["request"] == "via messages" and text(native)["response"]


def test_audit_log_content_alone_does_not_fill_the_ui_store(gateway, mock):
    client = gateway(audit_log=True, audit_log_content=True, security=SECURITY, **ADMIN_SETTINGS)
    log = audit_events(client)
    rid = chat(client, text="only for the log", headers=bearer("w")).headers["x-request-id"]
    assert log.read()[0]["content"]["request"] == "only for the log"
    admin(client, mock)
    assert content(client, rid).status_code == 404 and "has_content" not in events(client)[-1]


def test_record_follows_tier_person_and_key_and_the_portal_says_so(gateway, mock):
    server = FakeServer()
    tiers = {"tiers": [{"name": "standard", **ON}]}
    settings = dict(activity_content=True, security=tiers, **PORTAL)
    client = gateway(redis=fake_redis(server), **settings)
    other = gateway(redis=fake_redis(server), **settings)
    jo = sign_in(client, mock, USER)
    _, one = new_key(client, jo, "one")
    _, two = new_key(client, jo, "two")
    assert client.get("/portal/api/me").json()["recorded"] is True
    first = chat(client, text="tier says record", headers=bearer(one)).headers["x-request-id"]
    assert "tier says record" not in client.get("/portal/api/events").text
    assert client.get(f"/portal/api/events/{first}/content").status_code == 404  # no such route for users

    boss = sign_in(client, mock, ADMIN, "admin")
    assert content(client, first).json()["request"] == "tier says record"
    # the person is exempted, then one of their keys is switched back on
    put = client.put(
        "/admin/api/users/policy",
        json={"user": "u-3", "policy": {"controls": {"record": False}}},
        headers=boss,
    )
    assert put.status_code == 200
    second = chat(client, text="person says no", headers=bearer(one)).headers["x-request-id"]
    patch = client.patch("/admin/api/keys/jo@example.com-two", json=ON, headers=boss)
    assert patch.status_code == 200 and patch.json()["key"]["controls"]["record"] is True
    third = chat(client, text="key says yes", headers=bearer(two)).headers["x-request-id"]
    assert content(client, second).status_code == 404
    assert content(client, third).json()["request"] == "key says yes"
    people = client.get("/admin/api/users").json()["users"][0]
    assert {k["id"]: k["recording"] for k in people["keys"]} == {
        "jo@example.com-one": False,
        "jo@example.com-two": True,
    }

    # shared through Redis: the other replica can serve the text
    sign_in(other, mock, ADMIN, "admin")
    deadline = time.time() + 5
    while content(other, third).status_code != 200 and time.time() < deadline:
        time.sleep(0.2)
    assert content(other, third).json()["request"] == "key says yes"

    sign_in(client, mock, USER)
    assert client.get("/portal/api/me").json()["recorded"] is True  # one of their keys still is


def test_a_reused_request_id_cannot_replace_an_earlier_record(gateway, mock):
    client = gateway(**RECORDING)
    same = {**bearer("w"), "x-request-id": "abcdef0123456789"}
    assert chat(client, text="the original", headers=same).status_code == 200
    assert chat(client, text="an overwrite", headers=same).status_code == 200
    admin(client, mock)
    assert content(client, "abcdef0123456789").json()["request"] == "the original"


async def test_recorded_text_expires():
    store = MemoryUsageStore(30, 100, content_ttl=1)
    store.record({"request_id": "r1", "ts": "t"}, content={"request": "hi"})
    assert await store.content("r1") == {"request": "hi"}
    store._content["r1"] = (time.time() - 1, {"request": "hi"})
    assert await store.content("r1") is None and await store.content("nope") is None


async def test_recorded_text_expires_in_redis():
    from mantle_gateway.security.usage_store import RedisUsageStore

    redis = fake_redis(FakeServer())
    store = RedisUsageStore(redis, 30, 100, content_ttl=600)
    store.record({"request_id": "r1", "ts": "t"}, content={"request": "hi"})
    await store.flush()
    assert await store.content("r1") == {"request": "hi"}
    assert 0 < await redis.ttl("mgw:c:r1") <= 600
    assert AUTH  # the default key is never recorded unless `defaults` say so (covered above)
