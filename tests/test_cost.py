"""Cost estimates from the prices in models.yaml, and monthly budgets."""

import pytest
from fakeredis import FakeAsyncRedis, FakeServer

from mantle_gateway.config import Price
from mantle_gateway.security.config import Limits
from mantle_gateway.security.context import RequestContext
from mantle_gateway.security.limits import MemoryLimiter, RedisLimiter
from tests.conftest import AUTH, audit_events
from tests.mock_oidc import OTHER, USER
from tests.test_admin import ADMIN_SETTINGS, admin, bearer, chat
from tests.test_portal import PORTAL, new_key, sign_in

CLAUDE, OSS, FREE = "anthropic.claude-opus-5-5", "openai.gpt-oss-120b", "openai.gpt-oss-20b"
SONNET = "anthropic.claude-sonnet-5-5"
# Per million tokens. The mock answers Claude with 10 input + 2 cache-read + 7 output tokens and
# gpt-oss with 5 prompt + 3 completion tokens.
MODELS = {
    "currency": "EUR",
    "models": [
        {"id": CLAUDE, "price": {"input": 3, "output": 15, "cache_read": 0.3}},
        {"id": OSS, "price": {"input": 100000, "output": 100000}},  # 0.80 per mock request
        {"id": SONNET, "price": {"input": 100000, "output": 100000}},
        {"id": FREE},
    ],
}
CLAUDE_MICROS = 136  # 10 * 3 + 2 * 0.3 + 7 * 15 = 135.6
OSS_MICROS = 800_000


def fake_redis(server):
    return FakeAsyncRedis(server=server, decode_responses=True)


def cost_of(usage: dict, **price) -> int | None:
    ctx = RequestContext(request_id="r", price=Price(**price) if price else None)
    ctx.merge_usage(usage)
    return ctx.estimate_cost()


def test_cost_estimate_per_usage_shape():
    assert cost_of({"prompt_tokens": 1000, "completion_tokens": 500}) is None  # no price configured
    assert cost_of({"prompt_tokens": 1000, "completion_tokens": 500}, input=2, output=8) == 6000
    # OpenAI shapes include cached tokens in the input count.
    cached = {"prompt_tokens": 1000, "completion_tokens": 0, "prompt_tokens_details": {"cached_tokens": 400}}
    assert cost_of(cached, input=2, output=8, cache_read=0.5) == 600 * 2 + 400 * 0.5
    assert cost_of(cached, input=2, output=8) == 2000  # no cache price: the input price
    responses = {"input_tokens": 1000, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 1000}}
    assert cost_of(responses, input=2, output=8, cache_read=0) == 80
    # Anthropic reports cache reads and writes beside input_tokens.
    anthropic = {
        "input_tokens": 100,
        "output_tokens": 50,
        "cache_read_input_tokens": 1000,
        "cache_creation_input_tokens": 200,
    }
    assert cost_of(anthropic, input=3, output=15, cache_read=0.3, cache_write=3.75) == 300 + 750 + 300 + 750
    assert cost_of(anthropic, input=3, output=15) == (100 + 1000 + 200) * 3 + 750
    with pytest.raises(ValueError):
        Price(input=-1)
    with pytest.raises(ValueError):
        Price(inptu=1)


def test_cost_reaches_the_audit_log_metrics_and_dashboard(gateway, mock):
    client = gateway(
        models=MODELS,
        audit_log=True,
        metrics_enabled=True,
        audit_user_header="x-user",
        security={
            "keys": [{"id": "app", "key_sha256": __import__("hashlib").sha256(b"app-key").hexdigest()}]
        },
        **ADMIN_SETTINGS,
    )
    events = audit_events(client)
    app = {**bearer("app-key"), "x-user": "jo@example.com"}
    assert chat(client, CLAUDE, headers=app).status_code == 200
    assert chat(client, OSS, headers=app).status_code == 200
    assert chat(client, OSS).status_code == 200
    assert chat(client, SONNET, stream=True).status_code == 200  # streams are priced too
    assert chat(client, FREE).status_code == 200  # no price: no cost
    assert chat(client, OSS, headers=bearer("wrong")).status_code == 401

    by_model = {(e["principal"], e["model"]): e for e in events.read() if e["status"] == 200}
    assert by_model[("app", CLAUDE)]["cost"] == CLAUDE_MICROS / 1e6
    assert by_model[("app", OSS)]["cost"] == by_model[("default", OSS)]["cost"] == 0.8
    assert "cost" not in by_model[("default", FREE)]
    assert by_model[("default", SONNET)]["cost"] > 1
    assert all("cost" not in e for e in events if e["status"] == 401)
    streamed = round(by_model[("default", SONNET)]["cost"] * 1e6)

    metrics = client.get("/metrics").text
    assert f'mantle_gateway_estimated_cost_total{{model="{OSS}",principal="app"}} 0.8' in metrics
    assert f'model="{FREE}"' not in [line for line in metrics.splitlines() if "estimated_cost" in line]

    admin(client, mock)
    me = client.get("/admin/api/me").json()
    assert (me["currency"], me["priced"]) == ("EUR", True)
    data = client.get("/admin/api/overview").json()
    assert data["totals"]["cost_micros"] == CLAUDE_MICROS + 2 * OSS_MICROS + streamed
    assert (data["currency"], data["priced"]) == ("EUR", True)
    assert {k["principal"]: k["cost_micros"] for k in data["keys"]} == {
        "app": CLAUDE_MICROS + OSS_MICROS,
        "default": OSS_MICROS + streamed,
        "-": 0,
    }
    assert {m["model"]: m["cost_micros"] for m in data["models"]}[FREE] == 0
    assert sum(p["cost_micros"] for p in data["series"]) == data["totals"]["cost_micros"]
    assert data["users"][0]["cost_micros"] == CLAUDE_MICROS + OSS_MICROS
    shown = client.get("/admin/api/events?principal=app").json()["events"]
    assert sorted(e["cost"] for e in shown) == [CLAUDE_MICROS / 1e6, 0.8]


def test_no_prices_means_no_cost_anywhere(gateway, mock):
    client = gateway(audit_log=True, metrics_enabled=True, **ADMIN_SETTINGS)
    events = audit_events(client)
    chat(client, OSS)
    assert "cost" not in events.read()[0]
    assert "mantle_gateway_estimated_cost_total{" not in client.get("/metrics").text
    admin(client, mock)
    assert client.get("/admin/api/me").json()["priced"] is False
    assert client.get("/admin/api/overview").json()["totals"]["cost_micros"] == 0


@pytest.mark.parametrize("shared", [False, True])
def test_monthly_budget_refuses_once_spent(gateway, shared):
    limits = {"defaults": {"limits": {"budget_per_month": 2}}}
    client = gateway(
        models=MODELS, security=limits, redis=FakeAsyncRedis(decode_responses=True) if shared else None
    )
    for _ in range(20):
        assert chat(client, FREE).status_code == 200  # unpriced models never count
    assert [chat(client, OSS).status_code for _ in range(3)] == [200, 200, 200]  # 0.8, 1.6, 2.4
    refused = chat(client, OSS)
    assert refused.status_code == 429
    assert refused.json()["error"]["message"] == "Monthly budget reached (budget_per_month)"
    assert 1 <= int(refused.headers["retry-after"]) <= 3600
    assert chat(client, FREE).status_code == 429  # the budget is spent, whatever the model


def test_budget_is_charged_for_streams_and_overridden_per_key(gateway):
    import hashlib

    security = {
        "defaults": {"limits": {"budget_per_month": 0.5}},
        "keys": [
            {
                "id": "big",
                "key_sha256": hashlib.sha256(b"big-key").hexdigest(),
                "limits": {"budget_per_month": 100},
            }
        ],
    }
    client = gateway(models=MODELS, security=security)
    assert chat(client, SONNET, stream=True).status_code == 200
    assert chat(client, OSS).status_code == 429  # the stream cost more than the budget of 0.5
    for _ in range(5):
        assert chat(client, OSS, headers=bearer("big-key")).status_code == 200


async def test_budget_counters_are_shared_and_survive_a_redis_outage():
    redis = FakeAsyncRedis(decode_responses=True)
    a, b = RedisLimiter(redis), RedisLimiter(redis)  # two replicas
    limits = Limits(budget_per_month=1.5)
    assert await a.acquire("k", limits) is None
    await a.debit("k", limits, 10, 1_000_000)
    assert await b.spent("k") == 1_000_000
    assert await b.acquire("k", limits) is None
    await b.debit("k", limits, 10, 600_000)
    assert (await a.acquire("k", limits)).limit == "budget_per_month"
    assert await a.acquire("other", limits) is None and await a.spent("other") == 0
    assert await redis.ttl(a._keys("k", __import__("time").time())[3]) > 31 * 86400
    # Nothing is charged against a key with no budget.
    await a.debit("free", Limits(tokens_per_day=5), 10, 1_000_000)
    assert await a.spent("free") == 0

    memory = MemoryLimiter()
    zero = Limits(budget_per_month=0)
    assert (await memory.acquire("k", zero)).limit == "budget_per_month"  # a zero budget allows nothing


def test_portal_shows_spend_and_a_per_person_budget(gateway, mock):
    server = FakeServer()
    tiers = {"tiers": [{"name": "standard", "limits": {"budget_per_month": 2}}]}
    client = gateway(models=MODELS, security=tiers, redis=fake_redis(server), **PORTAL)
    headers = sign_in(client, mock, USER)
    _, first = new_key(client, headers, "laptop")
    _, second = new_key(client, headers, "ci")
    assert chat(client, OSS, headers=bearer(first)).status_code == 200
    assert chat(client, OSS, headers=bearer(second)).status_code == 200
    assert chat(client, OSS, headers=bearer(first)).status_code == 200
    assert chat(client, OSS, headers=bearer(second)).status_code == 429  # one budget across both keys

    me = client.get("/portal/api/me").json()
    assert me["budget"] == {"limit": 2, "spent": 2.4} and me["limits"]["budget_per_month"] == 2
    assert (me["currency"], me["priced"]) == ("EUR", True)
    usage = client.get("/portal/api/usage").json()
    assert usage["totals"]["cost_micros"] == 3 * OSS_MICROS
    costs = [e.get("cost") for e in client.get("/portal/api/events").json()["events"]]
    assert costs == [None, 0.8, 0.8, 0.8]

    # Someone else has their own budget, and admins see each person's.
    theirs = new_key(client, sign_in(client, mock, OTHER))[1]
    assert chat(client, OSS, headers=bearer(theirs)).status_code == 200
    assert client.get("/portal/api/me").json()["budget"] == {"limit": 2, "spent": 0.8}
    sign_in(client, mock, {**USER, "roles": ["mantle-admin"]}, site="admin")
    people = {p["owner"]: p for p in client.get("/admin/api/users").json()["users"]}
    assert people["jo@example.com"]["budget"] == {"limit": 2, "spent": 2.4}
    assert people["jo@example.com"]["cost_micros"] == 3 * OSS_MICROS
    assert people["sam@example.com"]["budget"] == {"limit": 2, "spent": 0.8}
    one = client.get("/admin/api/overview?principal=jo@example.com-ci").json()
    assert one["budget"] == {"limit": 2, "spent": 2.4, "shared": True}


def test_admin_can_set_a_budget_on_a_key(gateway, mock):
    client = gateway(models=MODELS, redis=FakeAsyncRedis(decode_responses=True), **ADMIN_SETTINGS)
    headers = admin(client, mock)
    made = client.post(
        "/admin/api/keys", json={"id": "team", "limits": {"budget_per_month": 1}}, headers=headers
    ).json()
    assert made["key"]["limits"]["budget_per_month"] == 1
    key = bearer(made["secret"])
    assert [chat(client, OSS, headers=key).status_code for _ in range(3)] == [200, 200, 429]
    assert client.get("/admin/api/overview?principal=team").json()["budget"] == {
        "limit": 1,
        "spent": 1.6,
        "shared": False,
    }
    bad = client.patch("/admin/api/keys/team", json={"limits": {"budget_per_month": -5}}, headers=headers)
    assert bad.status_code == 400
    assert chat(client, OSS, headers=AUTH).status_code == 200  # other keys are unaffected
