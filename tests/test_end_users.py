"""End users: people behind a shared application key, named by a header the application sends."""

import time

from fakeredis import FakeServer

from tests.test_admin import ADMIN_SETTINGS, admin, bearer, chat
from tests.test_portal import fake_redis
from tests.test_security import AWS_KEY, key

OPUS, SONNET = "anthropic.claude-opus-5-5", "anthropic.claude-sonnet-5-5"
SECURITY = {"keys": [key("chat-ui", "c"), key("wiki-bot", "w")]}
SETTINGS = dict(audit_user_header="x-user", dlp_enabled=True, security=SECURITY, **ADMIN_SETTINGS)


def as_user(secret: str, user: str) -> dict:
    return {**bearer(secret), "x-user": user}


def test_end_user_list_and_dashboard_across_keys(gateway, mock):
    client = gateway(**SETTINGS)
    jo, sam = "jo@example.com", "sam@example.com"
    assert chat(client, OPUS, headers=as_user("c", jo)).status_code == 200
    assert chat(client, SONNET, headers=as_user("c", jo)).status_code == 200
    assert chat(client, OPUS, headers=as_user("w", jo)).status_code == 200
    assert chat(client, OPUS, text=AWS_KEY, headers=as_user("c", jo)).status_code == 400  # blocked by DLP
    assert chat(client, OPUS, headers=as_user("c", sam)).status_code == 200
    assert chat(client, OPUS, headers=bearer("c")).status_code == 200  # no end user named

    admin(client, mock)
    assert client.get("/admin/api/me").json()["end_users"] is True
    listed = client.get("/admin/api/end-users").json()["users"]
    people = {u["end_user"]: u for u in listed}
    assert set(people) == {jo, sam} and listed[0]["end_user"] == jo  # busiest first
    assert people[jo]["keys"] == ["chat-ui", "wiki-bot"] and people[sam]["keys"] == ["chat-ui"]
    assert (people[jo]["requests"], people[jo]["inspection_blocked"]) == (4, 1)
    assert people[sam]["requests"] == 1

    one = client.get("/admin/api/overview", params={"end_user": jo}).json()
    assert one["end_user"] == jo and one["totals"]["requests"] == 4
    assert one["totals"]["inspection_blocked"] == 1 and one["totals"]["input_tokens"] > 0
    assert {k["principal"]: k["requests"] for k in one["keys"]} == {"chat-ui": 3, "wiki-bot": 1}
    # a request refused before its model is resolved is counted under "-", as on a key's page
    assert {m["model"]: m["requests"] for m in one["models"]} == {OPUS: 2, SONNET: 1, "-": 1}
    assert sum(p["requests"] for p in one["series"]) == 4
    assert client.get("/admin/api/overview", params={"end_user": "nobody"}).json()["totals"]["requests"] == 0
    assert client.get("/admin/api/end-users?range=1y").status_code == 400

    # the request list filters on the exact name, not a substring
    mine = client.get("/admin/api/events", params={"end_user": jo}).json()["events"]
    assert len(mine) == 4 and {e["end_user"] for e in mine} == {jo}
    assert client.get("/admin/api/events", params={"end_user": "jo"}).json()["events"] == []

    # the key's own page still lists its end users
    per_key = client.get("/admin/api/overview?principal=chat-ui").json()["users"]
    assert {u["end_user"]: u["requests"] for u in per_key} == {jo: 3, sam: 1}


def test_end_user_names_cannot_break_the_rollups(gateway, mock):
    client = gateway(**SETTINGS)
    long = "x" * 500
    assert chat(client, headers=as_user("c", "a\tb\tc")).status_code == 200
    assert chat(client, headers=as_user("c", long)).status_code == 200
    admin(client, mock)
    names = {u["end_user"] for u in client.get("/admin/api/end-users").json()["users"]}
    assert names == {"a b c", "x" * 200}
    assert client.get("/admin/api/overview", params={"end_user": "a\tb\tc"}).json()["totals"]["requests"] == 1
    assert client.get("/admin/api/overview").json()["totals"]["requests"] == 2


def test_end_users_are_shared_across_replicas_and_need_an_admin(gateway, mock):
    server = FakeServer()
    one = gateway(redis=fake_redis(server), **SETTINGS)
    two = gateway(redis=fake_redis(server), **SETTINGS)
    assert chat(one, headers=as_user("c", "jo")).status_code == 200
    assert chat(two, headers=as_user("w", "jo")).status_code == 200
    assert one.get("/admin/api/end-users").status_code == 401
    assert one.get("/admin/api/end-users", headers=bearer("c")).status_code == 401
    admin(one, mock)
    deadline = time.time() + 12  # the other replica writes its totals every few seconds
    while time.time() < deadline:
        users = one.get("/admin/api/end-users").json()["users"]
        if users and users[0]["requests"] == 2:
            break
        time.sleep(0.2)
    assert users[0]["keys"] == ["chat-ui", "wiki-bot"] and users[0]["requests"] == 2
    models = one.get("/admin/api/overview?end_user=jo").json()["models"]
    assert [m["requests"] for m in models] == [2]
