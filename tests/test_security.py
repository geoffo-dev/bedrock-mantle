"""Optional security controls: identity and policy, limits, inspection, audit log, metrics."""

import hashlib
import json
from pathlib import Path

import pytest

from mantle_gateway.security.config import DlpConfig, Limits, SecurityFile
from mantle_gateway.security.inspect.dlp import Dlp
from mantle_gateway.security.inspect.text import request_refs, texts
from mantle_gateway.security.limits import FailureThrottle, MemoryLimiter, RedisLimiter
from tests.conftest import AUTH, audit_events, last_call, sse_events

CLAUDE = "anthropic.claude-opus-5-5"
OSS = "openai.gpt-oss-120b"
AWS_KEY = "AKIAABCDEFGHIJKLMNOP"


def sha(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def bearer(key: str) -> dict:
    return {"Authorization": f"Bearer {key}"}


def chat(client, model=CLAUDE, text="Hello", headers=AUTH, stream=False, **extra):
    body = {"model": model, "messages": [{"role": "user", "content": text}], "stream": stream, **extra}
    return client.post("/v1/chat/completions", json=body, headers=headers)


def key(key_id="app", secret="app-key", **policy) -> dict:
    return {"id": key_id, "key_sha256": sha(secret), **policy}


# ------------------------------------------------------------------ foundation


def test_request_id_generated_and_echoed(gateway):
    client = gateway()
    assert len(client.get("/health").headers["x-request-id"]) == 32
    r = client.get("/v1/models", headers={**AUTH, "x-request-id": "trace-123"})
    assert r.headers["x-request-id"] == "trace-123"
    bad = client.get("/health", headers={"x-request-id": "no spaces allowed"})
    assert bad.headers["x-request-id"] != "no spaces allowed"


def test_body_size_limit(gateway, mock):
    client = gateway(max_body_bytes=200)
    r = chat(client, text="x" * 500)
    assert r.status_code == 413 and r.json()["error"]["type"] == "invalid_request_error"
    # without a content-length header the body is counted as it arrives
    payload = json.dumps({"model": CLAUDE, "messages": [{"role": "user", "content": "x" * 500}]}).encode()
    r = client.post("/v1/chat/completions", content=iter([payload]), headers=AUTH)
    assert r.status_code == 413
    assert not [c for c in mock.state.calls if c["path"].startswith("/anthropic")]
    assert chat(client).status_code == 200


def test_passthrough_honours_allow_list_and_region(gateway):
    client = gateway(models={"allow_list": True, "models": [{"id": OSS}]})
    body = {"model": CLAUDE, "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    assert client.post("/v1/messages", json=body, headers=AUTH).status_code == 404
    assert (
        client.post(
            "/v1/responses", json={"model": "openai.gpt-5.5", "input": "hi"}, headers=AUTH
        ).status_code
        == 404
    )
    assert client.post("/v1/responses", json={"input": "hi"}, headers=AUTH).status_code == 400


# ------------------------------------------------------------------ identity and policy


def test_named_keys_and_legacy_key(gateway):
    client = gateway(security={"keys": [key(), key("old", "old-key", disabled=True)]})
    assert chat(client).status_code == 200  # API_KEY still works
    assert chat(client, headers=bearer("app-key")).status_code == 200
    assert chat(client, headers={"x-api-key": "app-key"}).status_code == 200
    assert chat(client, headers=bearer("old-key")).status_code == 401
    assert chat(client, headers=bearer(sha("app-key"))).status_code == 401  # the hash is not a credential


def test_security_file_rejects_typos():
    with pytest.raises(ValueError):
        SecurityFile.model_validate({"keys": [{"id": "a", "key_sha256": "not-a-hash"}]})
    with pytest.raises(ValueError):
        SecurityFile.model_validate({"defaults": {"model": ["x"]}})


def test_model_and_endpoint_policy(gateway, mock):
    client = gateway(
        models={"models": [{"id": CLAUDE, "alias": "claude-opus"}, {"id": OSS}]},
        security={
            "keys": [
                key("claude-only", "k1", models=["claude-*"], endpoints=["chat", "models", "messages"]),
                key("embed", "k2", endpoints=["embeddings"]),
            ]
        },
    )
    k1 = bearer("k1")
    assert chat(client, "claude-opus", headers=k1).status_code == 200
    denied = chat(client, OSS, headers=k1)
    assert denied.status_code == 403 and denied.json()["error"]["type"] == "permission_error"
    # the policy cannot be dodged through the native passthroughs or the upstream ID of another model
    body = {"model": OSS, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    assert client.post("/v1/messages", json=body, headers=k1).status_code == 403
    assert client.post("/v1/messages", json={**body, "model": "claude-opus"}, headers=k1).status_code == 200
    assert (
        client.post("/v1/responses", json={"model": "claude-opus", "input": "hi"}, headers=k1).status_code
        == 403
    )
    ids = [m["id"] for m in client.get("/v1/models", headers=k1).json()["data"]]
    assert ids == ["claude-opus"]
    assert client.get(f"/v1/models/{OSS}", headers=k1).status_code == 404
    assert chat(client, "claude-opus", headers=bearer("k2")).status_code == 403
    assert not [c for c in mock.state.calls if c["json"] and c["json"].get("model") == OSS]


def test_max_tokens_cap(gateway, mock):
    client = gateway(security={"defaults": {"max_tokens": 100}})
    chat(client, max_tokens=5000)
    assert last_call(mock, "/anthropic/v1/messages")["json"]["max_tokens"] == 100
    chat(client, max_tokens=50)
    assert last_call(mock, "/anthropic/v1/messages")["json"]["max_tokens"] == 50
    chat(client, OSS)
    assert last_call(mock, "/v1/chat/completions")["json"]["max_tokens"] == 100
    client.post("/v1/responses", json={"model": "openai.gpt-5.5", "input": "hi"}, headers=AUTH)
    assert last_call(mock, "/openai/v1/responses")["json"]["max_output_tokens"] == 100
    body = {"model": CLAUDE, "messages": [{"role": "user", "content": "hi"}]}
    assert client.post("/v1/messages/count_tokens", json=body, headers=AUTH).status_code == 200
    assert "max_tokens" not in last_call(mock, "/anthropic/v1/messages/count_tokens")["json"]


# ------------------------------------------------------------------ limits


def test_requests_per_minute(gateway):
    client = gateway(
        security={
            "defaults": {"limits": {"requests_per_minute": 2}},
            "keys": [key(limits={"requests_per_minute": 1})],
        }
    )
    assert chat(client).status_code == 200 and chat(client).status_code == 200
    r = chat(client)
    assert r.status_code == 429 and r.json()["error"]["type"] == "rate_limit_error"
    assert 1 <= int(r.headers["retry-after"]) <= 60
    assert chat(client, headers=bearer("app-key")).status_code == 200  # separate budget per key
    assert chat(client, headers=bearer("app-key")).status_code == 429


def test_token_limits_are_debited_from_usage(gateway):
    # the mock's Claude reply uses 12 input (10 + 2 cached) + 7 output tokens
    client = gateway(security={"defaults": {"limits": {"tokens_per_minute": 30}}})
    assert chat(client).status_code == 200
    assert chat(client).status_code == 200  # 19 used, still under 30
    r = chat(client)
    assert r.status_code == 429 and "tokens_per_minute" in r.json()["error"]["message"]


def test_streamed_tokens_count_towards_daily_quota(gateway):
    client = gateway(security={"defaults": {"limits": {"tokens_per_day": 5}}})
    assert chat(client, stream=True).status_code == 200
    r = chat(client)
    assert r.status_code == 429 and "tokens_per_day" in r.json()["error"]["message"]


def test_concurrency_limit(gateway):
    client = gateway(security={"defaults": {"limits": {"concurrent": 1}}})
    gate = client.app.state.security.gate
    assert chat(client).status_code == 200 and chat(client).status_code == 200  # slot is released
    assert gate.acquire("default", 1)  # someone else is mid-request
    assert chat(client).status_code == 429
    gate.release("default")
    assert chat(client).status_code == 200


def test_auth_failure_throttle(gateway):
    client = gateway(auth_fail_limit=2)
    for _ in range(2):
        assert chat(client, headers=bearer("nope")).status_code == 401
    assert chat(client, headers=bearer("nope")).status_code == 429
    assert chat(client).status_code == 429  # the address is locked out for the rest of the minute
    throttle = FailureThrottle(1, max_entries=2)
    for ip in ("a", "b", "c"):
        throttle.record(ip)
    assert throttle.blocked("c") and not throttle.blocked(None)


async def test_redis_limiter_shares_counters():
    from fakeredis import FakeAsyncRedis

    redis = FakeAsyncRedis(decode_responses=True)
    a, b = RedisLimiter(redis), RedisLimiter(redis)  # two replicas
    limits = Limits(requests_per_minute=2, tokens_per_minute=100)
    assert await a.acquire("k", limits) is None
    assert await b.acquire("k", limits) is None
    assert (await a.acquire("k", limits)).limit == "requests_per_minute"
    assert await a.acquire("other", limits) is None
    await b.debit("other", limits, 150)
    assert (await a.acquire("other", limits)).limit == "tokens_per_minute"


async def test_redis_outage_fails_open_or_closed():
    from mantle_gateway.security.limits import LimiterUnavailable

    class Down:
        def register_script(self, _):
            async def call(**_):
                raise ConnectionError("redis down")

            return call

        def pipeline(self, **_):
            raise ConnectionError("redis down")

    limits = Limits(requests_per_minute=1, tokens_per_minute=10)
    errors = []
    open_ = RedisLimiter(Down(), fail_open=True, on_error=lambda: errors.append(1))
    assert await open_.acquire("k", limits) is None
    assert (await open_.acquire("k", limits)).limit == "requests_per_minute"  # per-replica fallback
    await open_.debit("k", limits, 5)
    assert errors
    closed = RedisLimiter(Down(), fail_open=False)
    with pytest.raises(LimiterUnavailable):
        await closed.acquire("k", limits)
    await closed.debit("k", limits, 5)  # never raises


def test_limiter_unavailable_returns_503(gateway):
    class Closed(MemoryLimiter):
        async def acquire(self, pid, limits):
            from mantle_gateway.security.limits import LimiterUnavailable

            raise LimiterUnavailable("down")

    client = gateway(limiter=Closed(), security={"defaults": {"limits": {"requests_per_minute": 5}}})
    assert chat(client).status_code == 503


# ------------------------------------------------------------------ DLP


def test_dlp_detectors():
    dlp = Dlp(
        DlpConfig(
            detectors={"email": "redact", "jwt": "off"}, custom=[{"name": "proj", "pattern": r"PRJ-\d{6}"}]
        )
    )
    hits, out = dlp.scan(
        f"key {AWS_KEY} card 4111 1111 1111 1111 not-a-card 1234 5678 9012 3456 a@b.io PRJ-123456"
    )
    assert {h.detector: h.action for h in hits} == {
        "aws_access_key": "block",
        "credit_card": "redact",
        "email": "redact",
        "proj": "log",
    }
    assert "[REDACTED:credit_card]" in out and "1234 5678 9012 3456" in out and "[REDACTED:email]" in out
    assert AWS_KEY in out and AWS_KEY not in dlp.redact(out)
    assert dlp.scan("-----BEGIN RSA PRIVATE KEY-----")[0][0].detector == "private_key"
    assert dlp.scan("nothing to see 2024-01-01 12345")[0] == []
    with pytest.raises(ValueError):
        Dlp(DlpConfig(detectors={"nope": "block"}))


def test_text_refs_scope():
    body = {
        "system": "sys",
        "messages": [
            {"role": "user", "content": "old"},
            {"role": "assistant", "content": [{"type": "text", "text": "reply"}]},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "new"},
                    {"type": "image", "source": {"type": "base64", "data": "AAAA"}},
                    {"type": "tool_result", "content": [{"type": "text", "text": "tool"}]},
                ],
            },
        ],
    }
    assert texts(request_refs(body, "messages")) == ["new", "tool"]
    assert texts(request_refs(body, "messages", "all")) == ["sys", "old", "reply", "new", "tool"]
    responses = {
        "instructions": "i",
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "q"}]}],
    }
    assert texts(request_refs(responses, "responses", "all")) == ["i", "q"]
    assert texts(request_refs({"input": ["a", "b"]}, "embeddings")) == ["a", "b"]


def test_dlp_blocks_and_redacts_requests(gateway, mock):
    client = gateway(dlp_enabled=True, security={"keys": [key("trusted", "t", inspect=False)]})
    r = chat(client, text=f"my key is {AWS_KEY}")
    assert r.status_code == 400 and "aws_access_key" in r.json()["error"]["message"]
    assert AWS_KEY not in r.text
    assert not [c for c in mock.state.calls if c["path"].startswith("/anthropic")]
    assert chat(client, text="pay with 4111-1111-1111-1111 please").status_code == 200
    sent = last_call(mock, "/anthropic/v1/messages")["json"]["messages"][-1]["content"]
    assert "4111" not in json.dumps(sent) and "[REDACTED:credit_card]" in json.dumps(sent)
    # every route is covered
    msg = {"model": CLAUDE, "max_tokens": 5, "messages": [{"role": "user", "content": AWS_KEY}]}
    assert client.post("/v1/messages", json=msg, headers=AUTH).status_code == 400
    assert (
        client.post(
            "/v1/responses", json={"model": "openai.gpt-5.5", "input": AWS_KEY}, headers=AUTH
        ).status_code
        == 400
    )
    emb = {"model": "amazon.titan-embed-text-v2:0", "input": [AWS_KEY]}
    assert client.post("/v1/embeddings", json=emb, headers=AUTH).status_code == 400
    # only the new turn is scanned by default, and exempt keys are not scanned
    history = [
        {"role": "user", "content": AWS_KEY},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "thanks"},
    ]
    body = {"model": CLAUDE, "messages": history}
    assert client.post("/v1/chat/completions", json=body, headers=AUTH).status_code == 200
    assert chat(client, text=AWS_KEY, headers=bearer("t")).status_code == 200


def test_inspect_scope_all(gateway):
    client = gateway(dlp_enabled=True, inspect_scope="all")
    history = [
        {"role": "user", "content": AWS_KEY},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "thanks"},
    ]
    r = client.post("/v1/chat/completions", json={"model": CLAUDE, "messages": history}, headers=AUTH)
    assert r.status_code == 400


def test_output_inspection(gateway):
    # the mock replies "Hi from <model>" / "Hello from <model>"
    security = {"dlp": {"custom": [{"name": "greeting", "pattern": "Hi from", "action": "redact"}]}}
    client = gateway(dlp_enabled=True, inspect_output=True, audit_log=True, security=security)
    events = audit_events(client)
    r = chat(client)
    assert r.json()["choices"][0]["message"]["content"] == f"[REDACTED:greeting] {CLAUDE}"
    stream = chat(client, stream=True)  # already sent: recorded, not altered
    assert "Hi from " in "".join(
        e["choices"][0]["delta"].get("content", "")
        for e in sse_events(stream.text)
        if e != "[DONE]" and e["choices"]
    )
    body = {"model": CLAUDE, "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}], "stream": True}
    assert client.post("/v1/messages", json=body, headers=AUTH).status_code == 200
    first, second, third = events.read()
    assert first["findings"] == [
        {"engine": "dlp", "detector": "greeting", "action": "redact", "where": "output", "count": 1}
    ]
    for event in (second, third):
        assert event["event"] == "inspection_flagged" and event["findings"][0]["action"] == "log"

    blocking = {"dlp": {"custom": [{"name": "greeting", "pattern": "Hi from", "action": "block"}]}}
    client = gateway(dlp_enabled=True, inspect_output=True, security=blocking)
    assert chat(client).status_code == 400


# ------------------------------------------------------------------ Guardrails


def test_guardrail_blocks_masks_and_passes(gateway, mock):
    client = gateway(guardrail_id="gr-1", guardrail_version="3", audit_log=True)
    events = audit_events(client)
    assert chat(client).status_code == 200
    call = last_call(mock, "/guardrail/gr-1/version/3/apply")
    assert call["json"] == {"source": "INPUT", "content": [{"text": {"text": "Hello"}}]}
    assert call["headers"]["authorization"] == "Bearer good-token"
    blocked = chat(client, text="tell me about FORBIDDEN things")
    assert blocked.status_code == 400 and "not allowed" in blocked.json()["error"]["message"]
    assert chat(client, text="email Jane Doe").status_code == 200
    assert last_call(mock, "/anthropic/v1/messages")["json"]["messages"][-1]["content"] == [
        {"type": "text", "text": "email {NAME}"}
    ]
    ok, block, mask = events.read()
    assert ok["event"] == "request_completed" and "findings" not in ok
    assert block["event"] == "inspection_blocked" and block["findings"][0]["detector"] == "topicPolicy"
    assert mask["findings"][0] == {
        "engine": "guardrail",
        "detector": "sensitiveInformationPolicy",
        "action": "redact",
        "where": "input",
        "count": 1,
    }


def test_guardrail_failure_policy(gateway, mock):
    assert chat(gateway(guardrail_id="broken")).status_code == 503
    assert not [c for c in mock.state.calls if c["path"].startswith("/anthropic")]
    assert chat(gateway(guardrail_id="broken", guardrail_fail_open=True)).status_code == 200


# ------------------------------------------------------------------ audit log


def test_audit_events(gateway):
    client = gateway(
        audit_log=True,
        audit_user_header="x-openwebui-user-email",
        models={"models": [{"id": CLAUDE, "alias": "claude-opus"}]},
        security={"keys": [key(models=["claude-*"])]},
    )
    events = audit_events(client)
    app = bearer("app-key")
    chat(
        client,
        "claude-opus",
        text="SECRET PROMPT",
        headers={**app, "x-openwebui-user-email": "jo@example.com"},
    )
    chat(client, "claude-opus", headers=app, stream=True)
    chat(client, OSS, stream=True)
    client.post(
        "/v1/embeddings", json={"model": "amazon.titan-embed-text-v2:0", "input": "a b c"}, headers=AUTH
    )
    msg = {"model": "claude-opus", "max_tokens": 5, "messages": [{"role": "user", "content": "hi"}]}
    client.post("/v1/messages", json={**msg, "stream": True}, headers=app)
    client.post(
        "/v1/responses", json={"model": "openai.gpt-5.5", "input": "hi", "stream": True}, headers=AUTH
    )
    chat(client, headers=bearer("wrong"))
    chat(client, OSS, headers=app)
    chat(client, "anthropic.claude-nonexistent")
    client.get("/health")
    e = events.read()
    assert len(e) == 9  # /health is not audited
    assert e[0] | {"ts": 0, "duration_ms": 0, "bytes_in": 0, "bytes_out": 0, "request_id": ""} == {
        "ts": 0,
        "event": "request_completed",
        "request_id": "",
        "principal": "app",
        "client_ip": "testclient",
        "method": "POST",
        "path": "/v1/chat/completions",
        "endpoint": "chat",
        "model": "claude-opus",
        "upstream_model": CLAUDE,
        "stream": False,
        "status": 200,
        "duration_ms": 0,
        "bytes_in": 0,
        "bytes_out": 0,
        "input_tokens": 12,
        "output_tokens": 7,
        "end_user": "jo@example.com",
    }
    assert e[0]["bytes_in"] > 0 and e[0]["bytes_out"] > 0 and len(e[0]["request_id"]) == 32
    assert "SECRET PROMPT" not in json.dumps(e)  # no content unless asked for
    assert (e[1]["stream"], e[1]["input_tokens"], e[1]["output_tokens"]) == (True, 10, 12)
    assert (e[2]["principal"], e[2]["input_tokens"]) == ("default", 0)  # mock sends no usage chunk
    assert (e[3]["endpoint"], e[3]["input_tokens"], e[3]["output_tokens"]) == ("embeddings", 3, 0)
    assert (e[4]["endpoint"], e[4]["input_tokens"], e[4]["output_tokens"]) == ("messages", 10, 12)
    assert (e[5]["endpoint"], e[5]["input_tokens"], e[5]["output_tokens"]) == ("responses", 9, 4)
    assert (e[6]["event"], e[6]["status"], e[6]["principal"]) == ("auth_failure", 401, None)
    assert (e[7]["event"], e[7]["status"], e[7]["model"]) == ("policy_denied", 403, OSS)
    assert (e[8]["event"], e[8]["status"], e[8]["error"]) == ("request_completed", 404, "not_found_error")


def test_plain_chat_stream_requests_usage_only_when_metering(gateway, mock):
    chat(gateway(), OSS, stream=True)
    assert "stream_options" not in last_call(mock, "/v1/chat/completions")["json"]
    chat(gateway(audit_log=True), OSS, stream=True)
    assert last_call(mock, "/v1/chat/completions")["json"]["stream_options"] == {"include_usage": True}


def test_audit_content_capture(gateway):
    client = gateway(audit_log=True, audit_log_content=True, audit_content_max_bytes=40, dlp_enabled=True)
    events = audit_events(client)
    chat(client, text="card 4111 1111 1111 1111")
    chat(client, text="y" * 100, stream=True)
    chat(client, text=AWS_KEY)
    first, second, third = events.read()
    assert first["content"] == {"request": "card [REDACTED:credit_card]", "response": f"Hi from {CLAUDE}"}
    assert second["content"]["request"] == "y" * 40 + "…[truncated]"
    assert second["content"]["response"] == f"Hi from {CLAUDE}"
    assert third["event"] == "inspection_blocked"
    assert third["content"] == {"request": "[REDACTED:aws_access_key]"}  # secrets never reach the log


def test_audit_queue_drops_instead_of_blocking():
    from mantle_gateway.security.audit import AuditLog

    drops = []
    log = AuditLog(
        write=lambda _: (_ for _ in ()).throw(RuntimeError), max_queue=1, on_drop=lambda: drops.append(1)
    )
    for i in range(200):
        log.emit({"i": i})
    log.flush()
    log.close()
    assert log.dropped > 0 and drops


# ------------------------------------------------------------------ metrics


def test_metrics_endpoint(gateway):
    assert gateway().get("/metrics").status_code == 404
    client = gateway(metrics_enabled=True, metrics_token="scrape-me", dlp_enabled=True)
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers=bearer("wrong")).status_code == 401
    chat(client)
    chat(client, text=AWS_KEY)
    chat(client, headers=bearer("wrong"))
    chat(client, "anthropic.claude-nonexistent-made-up")  # rejected upstream
    text = client.get("/metrics", headers=bearer("scrape-me")).text
    assert (
        f'mantle_gateway_requests_total{{endpoint="chat",model="{CLAUDE}",outcome="ok",status="200"}} 1.0'
        in text
    )
    assert (
        f'mantle_gateway_tokens_total{{direction="input",model="{CLAUDE}",principal="default"}} 12.0' in text
    )
    assert 'mantle_gateway_principal_requests_total{outcome="ok",principal="default"} 1.0' in text
    assert (
        'mantle_gateway_principal_requests_total{outcome="inspection_blocked",principal="default"} 1.0'
        in text
    )
    assert 'mantle_gateway_security_events_total{event="inspection_blocked"} 1.0' in text
    assert 'mantle_gateway_security_events_total{event="auth_failure"} 1.0' in text
    assert 'detector="aws_access_key"' in text
    assert "made-up" not in text  # unknown models cannot create label values
    assert "mantle_gateway_in_flight_requests 1.0" in text  # the scrape itself


# ------------------------------------------------------------------ hardening


async def test_remote_image_download_is_capped(monkeypatch):
    import httpx

    from mantle_gateway.config import Settings
    from mantle_gateway.routes import common
    from mantle_gateway.translate.common import TranslationError

    served = []

    async def body():
        for _ in range(100):
            served.append(1)
            yield b"x" * 1000

    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, content=body(), headers={"content-type": "image/png"})
    )
    monkeypatch.setattr(common, "_is_public_host", lambda _: True)
    block = {"source": {"url": "http://img.example/a.png"}}
    async with httpx.AsyncClient(transport=transport) as client:
        with pytest.raises(TranslationError, match="exceeds"):
            await common.inline_remote_images(
                [block], client, Settings(max_image_bytes=2500), block.__setitem__
            )
        assert len(served) < 100  # stopped reading early
        out = {}
        await common.inline_remote_images(
            [block],
            client,
            Settings(max_image_bytes=10**6),
            lambda b, mt, data: out.update(mt=mt, n=len(data)),
        )
    assert out["mt"] == "image/png" and out["n"] > 100_000


def test_example_security_config_is_valid():
    import yaml

    sec = SecurityFile.model_validate(yaml.safe_load(Path("config/security.example.yaml").read_text()))
    assert [k.id for k in sec.keys] == ["open-webui", "ci-agents"]
    Dlp(sec.dlp)


def test_cors_is_off_by_default_and_limited_to_allowed_origins_on_v1(gateway):
    origin = {"Origin": "https://chat.example.com"}
    preflight = {
        **origin,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization",
    }
    plain = gateway()
    assert "access-control-allow-origin" not in chat(plain, headers={**AUTH, **origin}).headers
    assert plain.options("/v1/chat/completions", headers=preflight).status_code == 405

    client = gateway(cors_allow_origins="https://chat.example.com/, https://other.example.com")
    # the preflight carries no key and is answered without one
    pre = client.options("/v1/chat/completions", headers=preflight)
    assert pre.status_code == 200 and pre.headers["access-control-allow-origin"] == "https://chat.example.com"
    assert "authorization" in pre.headers["access-control-allow-headers"].lower()
    ok = chat(client, headers={**AUTH, **origin})
    assert ok.status_code == 200 and ok.headers["access-control-allow-origin"] == "https://chat.example.com"
    assert "x-request-id" in ok.headers["access-control-expose-headers"].lower()
    assert "access-control-allow-credentials" not in ok.headers
    # refusals are readable by the browser app too
    denied = chat(client, headers={**bearer("wrong"), **origin})
    assert (
        denied.status_code == 401
        and denied.headers["access-control-allow-origin"] == "https://chat.example.com"
    )
    # other origins get nothing, and so does everything outside /v1
    evil = {"Origin": "https://evil.example.com"}
    assert "access-control-allow-origin" not in chat(client, headers={**AUTH, **evil}).headers
    bad_pre = client.options("/v1/chat/completions", headers={**preflight, **evil})
    assert bad_pre.status_code == 400 and "access-control-allow-origin" not in bad_pre.headers
    assert "access-control-allow-origin" not in client.get("/health", headers=origin).headers

    anyone = gateway(cors_allow_origins="*")
    assert chat(anyone, headers={**AUTH, **evil}).headers["access-control-allow-origin"] == "*"
