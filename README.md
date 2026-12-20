# Mantle Gateway

A small, self-hosted **OpenAI-compatible gateway for Amazon Bedrock Mantle**. Point Open WebUI (or any OpenAI client) at it to use **Claude**, **GPT-5.x / GPT-6.x**, and the open-weight models (gpt-oss, Qwen, DeepSeek, Kimi, Gemma, Grok) on Bedrock. It also handles **embeddings** for RAG. It is a drop-in replacement for the retired Bedrock Access Gateway: one container, free, with no AWS-side infrastructure.

**Guides:** [Deployment](docs/deployment.md), from a single container to Redis, Keycloak sign-in and self-service keys · [Connecting clients](docs/clients.md): getting a key, Open WebUI, LibreChat, Claude Code, OpenCode, Strands Agents, kagent · [Admin guide](docs/admin.md): using the admin UI day to day.

## Why it's needed

Bedrock Mantle (`https://bedrock-mantle.<region>.api.aws`) serves three different API surfaces from one host. Open WebUI only speaks Chat Completions against one base URL:

| Models | Mantle surface | Works directly in Open WebUI? |
|---|---|---|
| gpt-oss, Qwen, DeepSeek, Kimi, … | `/v1/chat/completions` | yes |
| `openai.gpt-5.x`, `gpt-6.x` | `/openai/v1/responses` (some are Responses-only) | **no** |
| Gemma 4, Grok | `/openai/v1/chat/completions` | **no** (different base) |
| Claude (`anthropic.claude-*`) | `/anthropic/v1/messages` (Anthropic Messages API) | **no** |

The gateway exposes one OpenAI-compatible `/v1` and routes each model to the right surface. It translates requests and **streaming** responses both ways, including images, tool calling, reasoning ("thinking") display and usage.

## Endpoints

| Gateway endpoint | Goes to |
|---|---|
| `GET /v1/models` | Mantle `/v1/models` merged with `models.yaml` (aliases, names, hide / allow-list) |
| `POST /v1/chat/completions` | Claude → Anthropic Messages · GPT-5.x → Responses · others → Chat passthrough |
| `POST /v1/embeddings` | bedrock-runtime `InvokeModel` (Titan Text Embeddings v1/v2, Cohere Embed v3/v4) |
| `POST /v1/messages`, `/v1/messages/count_tokens` | Mantle `/anthropic/v1/messages…` passthrough (for Claude Code and other Anthropic SDK clients) |
| `POST /v1/responses` | Mantle `/openai/v1/responses` or `/v1/responses` passthrough (for Codex CLI and other Responses clients) |
| `GET /health` | liveness / readiness (no auth) |

## Quick start (Docker Compose + Open WebUI)

```bash
cp .env.example .env                      # set API_KEY, AWS_REGION and AWS credentials
docker compose up -d --build
open http://localhost:3000                # Open WebUI, already wired to the gateway
```

Open WebUI is preconfigured through environment variables. The chat connection uses `OPENAI_API_BASE_URL=http://mantle-gateway:8080/v1`. RAG embeddings use `RAG_EMBEDDING_ENGINE=openai` with `RAG_EMBEDDING_MODEL=titan-embed-v2`. To connect an existing Open WebUI instead, go to **Admin Settings → Connections → OpenAI API → +**. Use URL `http://<gateway>:8080/v1` and your `API_KEY` as the key.

**No AWS account handy?** `docker compose -f docker-compose.mock.yml up -d --build` runs the gateway against a fake Mantle (`tests/mock_mantle.py`). Add `--profile webui` to include Open WebUI.

Smoke-test a running gateway against real Bedrock:

```bash
GATEWAY=http://localhost:8080 API_KEY=... ./scripts/smoke.sh
```

## AWS credentials

Pick one:

1. **Bedrock API key**: set `AWS_BEARER_TOKEN_BEDROCK` to a Bedrock API key from the Bedrock console.
2. **IAM credentials**: leave `AWS_BEARER_TOKEN_BEDROCK` unset. The gateway uses the standard AWS credential chain (env keys, `AWS_PROFILE`, SSO, IRSA, EKS Pod Identity, ECS/EC2 roles). It mints short-lived Bedrock bearer tokens with AWS's [`aws-bedrock-token-generator`](https://pypi.org/project/aws-bedrock-token-generator/). Tokens are re-minted every 10 minutes and on any 401/403.

IAM permissions: the principal needs `bedrock:CallWithBearerToken` plus permission to invoke the models you use, on Mantle and on bedrock-runtime for embeddings. Check the current Bedrock Mantle IAM documentation for the exact action names and any model-access enablement in your account.

Mantle is regional. Set `AWS_REGION` to a Mantle region (for example `us-east-1`, `us-east-2`, `us-west-2`, `eu-west-1`, `eu-west-2`, `eu-central-1`, `eu-north-1`, `eu-south-1`, `ap-northeast-1`, `ap-south-1`, `ap-southeast-3`, `sa-east-1`). Model availability differs by region.

## Configuration

### Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `API_KEY` | – (required) | Key(s) clients must send, comma-separated. Accepted as `Authorization: Bearer` or `x-api-key`. |
| `ALLOW_NO_AUTH` | `false` | Allow requests without a key (only for isolated networks). |
| `AWS_REGION` | `us-east-1` | Mantle / bedrock-runtime region. |
| `AWS_BEARER_TOKEN_BEDROCK` | – | Bedrock API key. If unset, tokens are minted from IAM credentials. |
| `IN_REGION_ONLY` | `false` | Refuse and hide cross-region inference profiles (`eu.`/`us.`/`global.`… IDs, inference-profile ARNs), so all inference runs in `AWS_REGION`. Mantle is always regional. For a hard guarantee, also scope the IAM policy to that region. |
| `MANTLE_BASE_URL` / `BEDROCK_RUNTIME_URL` | regional defaults | Endpoint overrides (VPC endpoints, testing). |
| `MODELS_CONFIG` | `/app/config/models.yaml` | Path to the model catalog. |
| `MODEL_DISCOVERY` | `true` | Merge Mantle's `/v1/models` into the list. |
| `MODEL_CACHE_TTL` | `600` | Seconds to cache discovered models. |
| `REASONING_FORMAT` | `reasoning_content` | How thinking is returned: `reasoning_content` (Open WebUI shows a "Thinking" panel), `think_tags` (`<think>…</think>` in the content), or `none`. |
| `ANTHROPIC_VERSION` | `2023-06-01` | `anthropic-version` sent to the Claude surface. |
| `CLAUDE_PROMPT_CACHING` | `false` | Add top-level `cache_control` (automatic prompt caching) to Claude requests. |
| `FETCH_REMOTE_IMAGES` | `true` | Inline http(s) image URLs for Claude. Private / internal addresses are always refused. |
| `REQUEST_TIMEOUT` | `600` | Upstream timeout in seconds. |
| `LOG_LEVEL` | `INFO` | Prompts and completions are never logged (unless you opt in with `AUDIT_LOG_CONTENT`). |

The optional security settings are listed under [Security controls](#security-controls).

### `models.yaml`

See [`config/models.example.yaml`](config/models.example.yaml). Every entry is optional. Without a file, the gateway lists whatever Mantle returns and applies the routing rules below.

```yaml
discovery: true          # also list models discovered from Mantle
allow_list: false        # true = expose only the models below
hide: ["*safeguard*"]    # hide discovered models by glob
models:
  - id: anthropic.claude-opus-5-5   # Bedrock model ID
    alias: claude-opus-5-5          # ID clients use / see
    name: Claude Opus 5.5           # display name in Open WebUI
    default_effort: high
    price: {input: 5, output: 25}   # optional, per million tokens: see "Cost and budgets"
  - id: amazon.titan-embed-text-v2:0
    alias: titan-embed-v2
    type: embedding                 # hidden from /v1/models, used by /v1/embeddings
    dimensions: 1024
```

Routing rules (override with `api:` / `base:` per model):

| Model ID | `api` | `base` |
|---|---|---|
| contains `claude` | `messages` | – |
| `openai.gpt-<number>…` | `responses` | `openai/v1` |
| `google.gemma-4*`, `xai.grok*` | `chat` | `openai/v1` |
| anything else | `chat` | `v1` |

Anthropic-style IDs such as `claude-opus-5-5` are mapped to `anthropic.claude-opus-5-5` automatically.

**`api: bedrock`** sends Claude to bedrock-runtime `InvokeModel` (same Messages translation, streamed over AWS event stream) instead of Mantle. Use it where Mantle's regional catalogue lacks a Claude model, or for `eu.` / `global.` inference profiles, which Mantle doesn't support. Mantle eu-west-2, for example, serves no Claude, while bedrock-runtime eu-west-2 has `anthropic.claude-opus-5-5` and `eu.anthropic.claude-sonnet-5-5`. Set the model's `id` to the Bedrock model or inference-profile ID. IAM needs `bedrock:InvokeModel` and `bedrock:InvokeModelWithResponseStream` on the model or profile. The `/v1/messages` passthrough still goes to Mantle.

## Security controls

The gateway sits between every client and Bedrock, so it can also enforce and record. Each control below is **optional and off by default**; with none configured the gateway behaves as before.

| Control | Turn on with | What it does |
|---|---|---|
| Named keys and per-key policy | `SECURITY_CONFIG` | Keys stored as SHA-256 hashes, each with its own allowed models, endpoints, output-token cap and limits. |
| Rate limits and quotas | `limits:` in `security.yaml` | Requests/min, tokens/min, tokens/day and concurrent requests per key. Returns `429` with `retry-after`. |
| Content inspection | `DLP_ENABLED`, `GUARDRAIL_ID` | Scans prompts before they reach a model: built-in secret/card patterns and/or a Bedrock guardrail. Blocks, redacts or just records. |
| Audit log | `AUDIT_LOG` | One JSON line per `/v1` request on stdout: who, which model, tokens, latency, outcome, findings. |
| Metrics | `METRICS_ENABLED` | Prometheus `/metrics`, with ready-made alerts and a Grafana dashboard. |
| Admin UI | `ADMIN_UI_ENABLED` | Web dashboard of usage per key, and key management, behind OIDC (Keycloak) login. |
| Self-service keys | `SELF_SERVICE_ENABLED` | Portal where signed-in users issue their own keys, with limits per person set by tier. |

Always on: a request ID on every response (`x-request-id`, taken from the request when it sends one), a request body limit (`MAX_BODY_BYTES`), and the model allow-list on every route including `/v1/messages` and `/v1/responses`.

### Keys and policy

```bash
python -m mantle_gateway.security new-key open-webui   # prints the key and its security.yaml entry
```

See [`config/security.example.yaml`](config/security.example.yaml). `defaults` apply to every key; a key overrides them field by field. Keys in `API_KEY` keep working as the principal `default`. A request outside a key's policy gets `403`, and `/v1/models` lists only the models the key may use.

### Rate limits

Limits use fixed windows (a minute, a UTC day). Token limits are checked before a request and charged when its usage is known, so a key can overshoot by the requests in flight at that moment.

Counters live in memory, so by default each replica enforces the limit separately. Set `REDIS_URL` to share them and make the limits exact across replicas; that costs one Redis round trip per request. If Redis is unreachable the gateway falls back to per-replica counting, or returns `503` with `RATE_LIMIT_FAIL_OPEN=false`. Concurrency is always counted per replica.

`AUTH_FAIL_LIMIT=n` locks a client address out for the rest of the minute after `n` failed keys. Client addresses come from `X-Forwarded-For`, so set `FORWARDED_ALLOW_IPS` to your ingress or load balancer range (the image default `*` trusts any sender).

### Cost and budgets

The gateway can estimate what each request costs and stop a key, or a person, at a monthly amount. It ships no prices: give each model its `price` in `models.yaml`, taken from the Bedrock pricing page for your region.

```yaml
currency: USD                       # a label only; nothing is converted
models:
  - id: anthropic.claude-opus-5-5
    price: {input: 5, output: 25, cache_read: 0.5, cache_write: 6.25}   # per million tokens (example figures)
```

`cache_read` and `cache_write` default to the input price. With a price set, every audit event carries `cost`, `/metrics` exports `mantle_gateway_estimated_cost_total{principal,model}`, and the admin UI and key portal show estimated spend per key, person, model and request. A model without a price shows no cost and does not count toward a budget.

`budget_per_month` sits with the other limits, in `defaults`, a tier or a key:

```yaml
defaults:
  limits: {budget_per_month: 50}    # in `currency`, per UTC calendar month
```

Once the month's estimated spend reaches the budget, requests are refused with `429` (`Monthly budget reached`) until the next month or until the budget is raised. For self-service keys the budget is one amount per person across all their keys. Like token limits, it is charged when a request's usage is known, so requests in flight can take a key slightly over, and it is shared across replicas only with `REDIS_URL`; in-memory counters start again when a replica restarts.

These figures are estimates. They cover tokens only (not Guardrails, provisioned throughput or your infrastructure), they are only as right as the prices you enter, and a cache write made through `/v1/chat/completions` is priced as ordinary input. The AWS bill is the authority.

### Content inspection

- **DLP** (`DLP_ENABLED=true`) runs locally, with no network call. Each detector's action is `block` (the request is refused with `400`), `redact` (the match is replaced before the model sees it), `log` or `off`. Add your own patterns under `dlp.custom`.
- **Bedrock Guardrails** (`GUARDRAIL_ID`, `GUARDRAIL_VERSION`) calls `ApplyGuardrail`, one extra AWS call per request, billed by AWS. A blocked request is refused with the guardrail's message; masked PII is substituted into the prompt. IAM needs `bedrock:ApplyGuardrail`. If the call fails the request is refused with `503`, unless `GUARDRAIL_FAIL_OPEN=true`.
- By default only the **new turn** is inspected (`INSPECT_SCOPE=last_user`: the messages after the last assistant reply). Clients resend the whole conversation each time, so this inspects each message once. `INSPECT_SCOPE=all` inspects the system prompt and full history on every request.
- `INSPECT_OUTPUT=true` also inspects model output. Non-streaming responses can be blocked or redacted. A stream has already been sent by the time it can be judged, so findings on streams are recorded in the audit log and metrics but not enforced.
- Images, documents and tool-call arguments are not inspected.

**Who is inspected.** With an engine configured, every key is inspected unless told otherwise. `controls` switches each one on or off in `defaults`, a tier or a key:

```yaml
defaults:
  controls: {output: true}          # same as INSPECT_OUTPUT=true, but can differ per key
tiers:
  - name: engineering
    groups: [mantle-eng]
    controls: {guardrail: false}    # DLP still applies
keys:
  - id: batch-import
    key_sha256: "…"
    controls: {dlp: false, guardrail: false}
```

The inspection controls are `dlp`, `guardrail` and `output`; a fourth, `record`, is described under [Recording prompts and responses](#recording-prompts-and-responses). A control left out is inherited; the first setting found wins, looking at the key, then the person (set in the admin UI), then the tier, then `defaults`, then the gateway settings above. `controls` chooses who an engine applies to and cannot start one: `dlp: true` does nothing without `DLP_ENABLED`, nor `guardrail: true` without `GUARDRAIL_ID`. The older `inspect: false` still exempts a key from all three inspection controls.

### Audit log

```json
{"ts":"2026-12-19T10:16:09.580+00:00","event":"inspection_blocked","request_id":"7c6d…","principal":"open-webui",
 "client_ip":"10.0.4.17","method":"POST","path":"/v1/chat/completions","endpoint":"chat","model":"claude-opus-5-5",
 "upstream_model":"anthropic.claude-opus-5-5","stream":false,"status":400,"duration_ms":1,"bytes_in":99,"bytes_out":130,
 "input_tokens":0,"output_tokens":0,"detail":"Request blocked by content policy (aws_access_key)",
 "findings":[{"engine":"dlp","detector":"aws_access_key","action":"block","where":"input","count":1}]}
```

- `event` is `request_completed`, or the control that ended or flagged the request: `auth_failure`, `policy_denied`, `rate_limited`, `inspection_blocked`, `inspection_flagged`. These are the ones to alert on.
- Events are written by a background thread. If the log pipe stalls, events are dropped and counted (`mantle_gateway_audit_events_dropped_total`) rather than delaying requests.
- `AUDIT_USER_HEADER=x-openwebui-user-email` records the end user Open WebUI forwards (`ENABLE_FORWARD_USER_INFO_HEADERS`) as `end_user`.
- Prompts and responses are **not** logged. `AUDIT_LOG_CONTENT=true` adds the inspected request text and the response text, truncated to `AUDIT_CONTENT_MAX_BYTES` and with every DLP match masked when DLP is on. That makes the log store as sensitive as the conversations themselves.
- Metering a plain-chat stream needs `stream_options.include_usage`, so the gateway requests it when the audit log, metrics or token limits are on; the client then also receives the final usage chunk.
- `LOG_FORMAT=json` switches the ordinary application log to JSON lines with the request ID.

### Metrics

`METRICS_ENABLED=true` serves `/metrics` (set `METRICS_TOKEN` to require `Authorization: Bearer`). Series: `mantle_gateway_requests_total{endpoint,model,status,outcome}`, `…_principal_requests_total{principal,outcome}`, `…_request_duration_seconds{endpoint,stream}`, `…_tokens_total{principal,model,direction}`, `…_estimated_cost_total{principal,model}` (when models have a [price](#cost-and-budgets)), `…_in_flight_requests`, `…_security_events_total{event}`, `…_inspection_findings_total`, `…_limiter_errors_total`, `…_audit_events_dropped_total`. Each replica reports its own counts; Prometheus adds them up.

#### Prometheus and Grafana

[`deploy/monitoring`](deploy/monitoring) holds a scrape config, alert rules and a Grafana dashboard. To try them locally with the gateway:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d        # or docker-compose.mock.yml
```

That adds Prometheus (`localhost:9090`), Grafana (`localhost:3001`, `admin` / `admin`, dashboard **Mantle Gateway**) and Redis, and turns on `METRICS_ENABLED`, `AUDIT_LOG` and `REDIS_URL` for the gateway.

- **Dashboard** ([`mantle-gateway.json`](deploy/monitoring/grafana/dashboards/mantle-gateway.json)): traffic and latency, tokens and requests per API key and per model, security events, refusals per key, inspection findings, and the health of the controls. Filter by API key and model. To use it in an existing Grafana, import the JSON and pick your Prometheus data source.
- **Alerts** ([`alerts.yml`](deploy/monitoring/alerts.yml)): gateway down, 5xx rate, slow responses, bursts of failed keys, blocked content, policy denials, a key held at its rate limit, heavy token use by one key, dropped audit events, Redis errors. The thresholds are starting points. Routing them (Alertmanager, Grafana alerting) is left to your setup.
- **Kubernetes with the Prometheus Operator**: `kubectl apply -n mantle-gateway -f deploy/k8s/monitoring/` adds a `ServiceMonitor` and the same alerts as a `PrometheusRule`. Without the operator, use the scrape annotations in `deploy/k8s/deployment.yaml`.
- Per-key series use the key `id` as a label, so the number of series grows with the number of keys. End users are not a label; see them in the admin UI or the audit log.

### Settings

| Variable | Default | Purpose |
|---|---|---|
| `SECURITY_CONFIG` | – | Path to `security.yaml`. |
| `MAX_BODY_BYTES` | `104857600` | Largest request body accepted (`0` = unlimited). |
| `CORS_ALLOW_ORIGINS` | – | Browser origins allowed to call `/v1` directly (comma-separated, `*` = any). Unset sends no CORS headers; `/admin` and `/portal` never get them. |
| `AUTH_FAIL_LIMIT` | `0` | Failed keys per client address per minute before `429` (`0` = off). |
| `REDIS_URL` | – | Share rate-limit counters across replicas; store admin UI usage and managed keys. |
| `RATE_LIMIT_FAIL_OPEN` | `true` | Redis down: per-replica limits (`true`) or `503` (`false`). |
| `DLP_ENABLED` | `false` | Built-in pattern scanning. |
| `GUARDRAIL_ID` / `GUARDRAIL_VERSION` | – / `DRAFT` | Bedrock guardrail to apply. |
| `GUARDRAIL_FAIL_OPEN` / `GUARDRAIL_TIMEOUT` | `false` / `10` | Behaviour and time limit when `ApplyGuardrail` fails. |
| `INSPECT_SCOPE` | `last_user` | `last_user` or `all`. |
| `INSPECT_OUTPUT` | `false` | Also inspect model output. |
| `AUDIT_LOG` | `false` | JSON audit events on stdout. |
| `AUDIT_LOG_CONTENT` / `AUDIT_CONTENT_MAX_BYTES` | `false` / `16384` | Write prompt and response text to the audit log, for every request. |
| `ACTIVITY_CONTENT` / `ACTIVITY_CONTENT_DAYS` | `false` / `7` | Let admins record prompt and response text for chosen keys and read it in the admin UI; days it is kept. See [Recording prompts and responses](#recording-prompts-and-responses). |
| `AUDIT_USER_HEADER` | – | Request header recorded as `end_user`. |
| `METRICS_ENABLED` / `METRICS_TOKEN` | `false` / – | Prometheus endpoint and its optional token. |
| `LOG_FORMAT` | `text` | `text` or `json`. |

## How requests are translated

**Claude (Chat Completions → Anthropic Messages)**

- Message content:
  - `system` / `developer` messages → `system`.
  - Images: data-URI images become base64 `image` blocks. PDFs become `document` blocks.
  - Tool calls: `tool_calls` and `tool` messages become `tool_use` / `tool_result` blocks, with pairing repaired when a client leaves gaps.
- Request parameters:
  - `tool_choice` and `parallel_tool_calls` are mapped. Forced tool choice (`required` or a named tool) is downgraded to `auto` while thinking is on, which Claude requires, and on models that reject it outright (Opus/Sonnet 5.5+, Fable/Mythos 5.1+). Set `thinking: none` on a model to keep forced tool choice.
  - `response_format: json_schema` → structured outputs (`output_config.format`).
  - `stop` → `stop_sequences`.
  - `max_tokens` defaults to 64k when streaming and 16k otherwise.
- **Thinking.** Current models (4.6+, 5.x) get adaptive thinking with summarized display, so Open WebUI shows the reasoning. Open WebUI's `reasoning_effort` (`low` … `max`) maps to `output_config.effort`. Older models (Haiku 4.5, Claude 4.5-era and earlier) get budget-based thinking, but only when an effort is requested.
- **Sampling.** `temperature` / `top_p` / `top_k` are dropped for current Claude models, which reject them. Enable with `allow_sampling: true` per model.
- **Earlier thinking.** Thinking from earlier turns is not replayed. Open WebUI doesn't keep thinking signatures, and leaving thinking out of the history is always valid.

**GPT-5.x / 6.x (Chat Completions → Responses)**

- system → `instructions`. Messages, images, tool calls and tool results → Responses input items.
- `max_tokens` → `max_output_tokens`. `reasoning_effort` → `reasoning.effort`, with `summary: auto` so reasoning summaries stream into Open WebUI's thinking panel.
- `response_format` → `text.format`. Sampling parameters are dropped.

**Everything else** is forwarded to Mantle's Chat Completions as-is, with the model ID resolved. The response stream is relayed byte-for-byte.

### Admin UI

`ADMIN_UI_ENABLED=true` serves a dashboard at `/admin` showing who is doing what, per API key. Only people who sign in through your identity provider **and** hold the admin role get in.

![Overview](docs/img/admin-overview.png)

| View | Shows |
|---|---|
| Overview | Requests and tokens over time, top keys and models, security events (blocked, denied, rate limited, failed keys), errors. 24 hours, 7 days or 30 days. |
| Keys | Every key with owner, status, limits, last use and usage. Create, edit, disable, rotate and delete keys ([screenshot](docs/img/admin-keys.png), [edit form](docs/img/admin-edit-key.png)). |
| Key detail | One key's usage by model and by end user (with `AUDIT_USER_HEADER`), and its recent requests ([screenshot](docs/img/admin-key-detail.png)). |
| End users | With `AUDIT_USER_HEADER`: everyone using the gateway through a shared application key, and a dashboard per end user across keys ([list](docs/img/admin-end-users.png), [one end user](docs/img/admin-end-user.png)). |
| Activity | Recent requests and admin actions, filtered by key, event, model or end user ([screenshot](docs/img/admin-activity.png)). Where recording is on, the prompt and response text of a request ([screenshot](docs/img/admin-request-content.png)). |

How to use each view is in the [admin guide](docs/admin.md).

**Data.** With `REDIS_URL` set, usage is shared by all replicas: hourly totals kept for `USAGE_RETENTION_DAYS`, plus the last `UI_EVENTS_MAX` events. Each replica batches its writes every 5 seconds, so Redis load does not grow with traffic (a replica that dies loses up to 5 seconds of statistics). Totals and the request list never hold prompt or response text, even with `AUDIT_LOG_CONTENT=true`; text is stored only where [recording](#recording-prompts-and-responses) is switched on. Without Redis the dashboard shows only the replica that served the page, since its last restart, and keys cannot be managed.

**End users.** A chat front end holds one key for all its users, so the key alone does not say who asked. If the application forwards the user in a header (Open WebUI and LibreChat can; see the [client guide](docs/clients.md)), set `AUDIT_USER_HEADER` to that header's name. The **End users** view then lists each name with requests, tokens, spend and refusals, and each has its own page with usage over time, by model and by application key, and its recent requests. The name is whatever the application sends, so it identifies people but does not authenticate them, and limits still apply to the application's key. Each distinct name adds a little to the stored totals, so only point this at a header your own applications set.

#### Recording prompts and responses

Off by default, and in two steps so that neither a deployment setting nor a click in the UI is enough on its own:

1. `ACTIVITY_CONTENT=true` on the gateway allows it.
2. An admin switches **Record prompts and responses** on for a key, a person or a tier, in the same place and with the same inheritance as the [inspection controls](#content-inspection) (`controls: {record: true}` in `security.yaml`).

For requests made with those keys, Activity shows **View text** with the prompt and the response.

- **What is kept**: text only, and the same part of the request that is inspected (by default the new turn, not the whole history; `INSPECT_SCOPE=all` for everything). Images, documents and tool-call arguments are not kept. Each side is cut off at `AUDIT_CONTENT_MAX_BYTES`, and with DLP on, everything a detector matches is masked first.
- **Where and how long**: in Redis, apart from the request list, deleted after `ACTIVITY_CONTENT_DAYS`. Without Redis it is held in the memory of the replica that served the request.
- **Who can read it**: admins only. Every time one opens a recorded request, an `admin_action` / `view_content` event with their name and the request ID goes to the audit log and to Activity.
- **What people are told**: the key portal shows a notice to anyone whose keys are being recorded. End users of a shared application see nothing from the gateway; telling them is up to you.

This stores conversations, so treat that Redis as holding sensitive data, and check what your organisation and local law require before turning it on. It is separate from `AUDIT_LOG_CONTENT`, which writes text for every request to the audit log and nothing to the UI.

**Keys.** Keys created in the UI live in Redis as SHA-256 hashes; the key itself is shown once. They take the same policy fields as `security.yaml`, plus an owner, a note and an expiry date, so an admin can raise one key's limits or budget, or switch DLP, the guardrail or output inspection on or off for it, at any time. Changes reach other replicas within `KEY_REFRESH_SECONDS`. Keys from `security.yaml` and `API_KEY` are listed read-only. Managed keys are loaded whenever `REDIS_URL` is set, even if the UI is later turned off; delete them first if you want them gone.

**Sign-in.** OpenID Connect authorization-code flow with PKCE. The ID token's signature, issuer, audience, expiry and nonce are checked against the provider's keys. The user is an admin when the claim at `OIDC_ADMIN_CLAIM` (a dotted path) contains `OIDC_ADMIN_VALUE`; the claim is looked for in the ID token, then the access token, then userinfo. The session is a signed, `HttpOnly` cookie limited to `/admin` and lasting `ADMIN_SESSION_HOURS`; it cannot be revoked earlier except by changing `ADMIN_SESSION_SECRET`, which signs everyone out. API keys never open `/admin`, and an admin session never opens `/v1`. Sign-ins, refusals and every key change are written to the audit log (`admin_login`, `admin_denied`, `admin_action`; and `portal_login`, `portal_denied`, `portal_action` for the key portal).

Keycloak setup:

1. Create a client (for example `mantle-admin-ui`): OpenID Connect, *Client authentication* on, *Standard flow* only.
2. Valid redirect URI: `<ADMIN_BASE_URL>/admin/callback`. Valid post-logout redirect URI: `<ADMIN_BASE_URL>/admin`.
3. Create a realm role `mantle-admin` and assign it to the admins (or to a group they are in).
4. Configure the gateway:

```bash
ADMIN_UI_ENABLED=true
ADMIN_BASE_URL=https://gateway-admin.example.com      # the URL admins use; https makes the cookies Secure
OIDC_ISSUER=https://keycloak.example.com/realms/<realm>
OIDC_CLIENT_ID=mantle-admin-ui
OIDC_CLIENT_SECRET=<client secret>
ADMIN_SESSION_SECRET=<openssl rand -hex 32>           # the same on every replica
REDIS_URL=redis://redis:6379/0
```

The gateway refuses to start if the UI is enabled with any of these (other than `REDIS_URL`) missing. For other providers set the claim to match: for example `OIDC_ADMIN_CLAIM=groups` with a group name or ID (Entra ID, Okta), or `resource_access.<client>.roles` for a Keycloak client role.

`/admin` is served on the same port as the API. Route it only on an internal or VPN-only ingress host, and keep it off the public one.

| Variable | Default | Purpose |
|---|---|---|
| `ADMIN_UI_ENABLED` | `false` | Serve `/admin`. |
| `ADMIN_BASE_URL` | – | External URL of the gateway as admins reach it. |
| `OIDC_ISSUER` / `OIDC_CLIENT_ID` / `OIDC_CLIENT_SECRET` | – | Identity provider and client. |
| `OIDC_SCOPES` | `openid profile email` | Scopes requested at sign-in. |
| `OIDC_ADMIN_CLAIM` / `OIDC_ADMIN_VALUE` | `realm_access.roles` / `mantle-admin` | Claim that must contain the value. |
| `ADMIN_SESSION_SECRET` / `ADMIN_SESSION_HOURS` | – / `8` | Cookie signing secret and session length. |
| `USAGE_RETENTION_DAYS` / `UI_EVENTS_MAX` | `30` / `10000` | History kept in Redis. |
| `KEY_REFRESH_SECONDS` | `15` | How often replicas pick up key changes. |

### Self-service keys

`SELF_SERVICE_ENABLED=true` serves a portal at `/portal` where people sign in with the same identity provider and issue their own API keys, so admins do not have to hand keys out. It needs `REDIS_URL` and the OIDC settings above.

![Key portal](docs/img/portal.png)

- **Who may use it**: anyone whose `OIDC_USER_CLAIM` contains `OIDC_USER_VALUE` (default: Keycloak realm role `mantle-user`), and admins. `OIDC_USER_VALUE=*` allows everyone who can sign in.
- **Keys**: up to `SELF_SERVICE_MAX_KEYS` per person, named `<email>-<name>` (the subject ID stands in for an address the provider marks `email_verified: false`), shown once and stored as a hash. People can rotate, renew and delete their own keys and see their own usage and their last 100 requests (model, result, tokens, time taken, request ID; never prompt or response text), and nothing of anyone else's. If an admin has switched on [recording](#recording-prompts-and-responses) for their keys, the portal says so ([new key](docs/img/portal-new-key.png)).
- **Expiry**: a key stops working `SELF_SERVICE_KEY_DAYS` after it was created, rotated or renewed. Renewing needs a sign-in, so someone who has left the identity provider loses access when their keys run out.
- **Limits per person**: all of one person's keys draw on a single allowance, so a second key does not double it.
- **Tiers**: the allowance comes from `tiers` in `security.yaml`. A person gets the first tier whose `groups` include one of their roles or groups; a tier without `groups` is open to everyone. Group changes take effect at the person's next sign-in to the portal. Someone who matches no tier (or when there are no tiers) gets the file's `defaults`, so end the list with a tier that has no `groups`.

```yaml
tiers:
  - name: power-user
    groups: [mantle-power]          # values of OIDC_USER_CLAIM
    limits: {requests_per_minute: 300, tokens_per_day: 20000000}
  - name: standard                  # everyone else
    max_tokens: 8000
    limits: {requests_per_minute: 60, tokens_per_minute: 200000, tokens_per_day: 2000000, concurrent: 4}
```

A tier takes the same fields as a key (`models`, `endpoints`, `max_tokens`, `limits`, `controls`). Admin-made keys can use one too (`tier: standard`, or the Tier field in the admin UI); those keep a separate allowance per key.

In the admin UI, self-service keys appear in **Keys** like any other, and **People** lists each person with their tier, keys and usage ([screenshot](docs/img/admin-people.png)). **Block** refuses all of a person's keys within `KEY_REFRESH_SECONDS` and stops them creating more, until unblocked. Use it for leavers and misuse: removing someone from the identity provider does not by itself revoke keys they already hold (they simply cannot renew them).

**Edit** on a person ([screenshot](docs/img/admin-edit-person.png)) gives them their own limits, monthly budget, output-token cap and [content controls](#content-inspection), without touching the tier or a restart. The settings apply across all of that person's keys, win over their tier, and stay until cleared, including through key rotation and changes of group. A setting on a single key (in **Keys**) wins over the person's. Each change is recorded as an `admin_action` audit event.

Setup, on top of the admin UI's:

1. In Keycloak add the redirect URI `<PORTAL_BASE_URL>/portal/callback` and post-logout URI `<PORTAL_BASE_URL>/portal` to the same client.
2. Create a realm role `mantle-user` (and one per tier, such as `mantle-power`) and assign them, typically through groups.
3. Set `SELF_SERVICE_ENABLED=true`, and `PORTAL_BASE_URL` if users reach the gateway on a different address from admins.

The portal can run without the admin UI, and unlike `/admin` it has to be reachable by your users.

| Variable | Default | Purpose |
|---|---|---|
| `SELF_SERVICE_ENABLED` | `false` | Serve `/portal`. |
| `PORTAL_BASE_URL` | `ADMIN_BASE_URL` | External URL users reach the portal on. |
| `OIDC_USER_CLAIM` / `OIDC_USER_VALUE` | `OIDC_ADMIN_CLAIM` / `mantle-user` | Who may self-serve, and the claim tiers match on. `*` = anyone signed in. |
| `SELF_SERVICE_MAX_KEYS` | `3` | Keys per person. |
| `SELF_SERVICE_KEY_DAYS` | `90` | Key lifetime after issue or renewal (`0` = no expiry). |

Upstream errors come back with their HTTP status in OpenAI's error shape (`{"error": {"message", "type", "code"}}`).

## Kubernetes

```bash
kubectl create namespace mantle-gateway
kubectl -n mantle-gateway create secret generic mantle-gateway \
  --from-literal=API_KEY="$(openssl rand -hex 32)" \
  --from-literal=AWS_BEARER_TOKEN_BEDROCK="<bedrock api key>"     # omit when using IRSA / Pod Identity
kubectl apply -k deploy/k8s
```

- [`deploy/k8s`](deploy/k8s) is a kustomization containing:
  - Namespace and ServiceAccount (IRSA / Pod Identity notes inside).
  - Deployment: 2 replicas, non-root, read-only root filesystem, probes on `/health`.
  - ClusterIP Service on port 8080.
  - ConfigMaps generated from `deploy/k8s/models.yaml` and a few env vars.
- Set `AWS_REGION` and the image tag in `kustomization.yaml`.
- For the admin UI, add `OIDC_CLIENT_SECRET` and `ADMIN_SESSION_SECRET` to the Secret and the other settings to `kustomization.yaml`. Redis is not included; point `REDIS_URL` at one you run.
- [`deploy/k8s/monitoring`](deploy/k8s/monitoring) has a `ServiceMonitor` and `PrometheusRule` for the Prometheus Operator (applied separately).
- Point an in-cluster Open WebUI at `http://mantle-gateway.mantle-gateway.svc:8080/v1` with the same `API_KEY`.

The gateway is stateless, so scale replicas freely (with rate limits, set `REDIS_URL` if they must be exact across replicas). Streams are long-lived HTTP responses. If you put an Ingress in front, raise its read timeout and disable response buffering.

Images are built by CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) and pushed to `ghcr.io/geoffo-dev/bedrock-mantle` (amd64 + arm64) on every push to `main` and on `v*` tags.

## Other clients

Full setup for each client is in [docs/clients.md](docs/clients.md).

- **Claude Code**: `ANTHROPIC_BASE_URL=http://localhost:8080 ANTHROPIC_AUTH_TOKEN=$API_KEY ANTHROPIC_MODEL=claude-opus-5-5 claude` (any gateway key works, including a self-service one). Requests go through `/v1/messages` unchanged, so any `anthropic-beta` flags the client sends must be supported by Mantle.
- **Codex CLI / Responses clients**: base URL `http://localhost:8080/v1`, API key `$API_KEY`, wire API `responses`.
- **OpenAI SDKs / LangChain / LibreChat …**: base URL `http://localhost:8080/v1`.

## Development

```bash
uv sync
uv run pytest -q          # unit + end-to-end tests against the mock Mantle
uv run ruff check . && uv run ruff format --check .
uv run uvicorn --factory mantle_gateway.main:create_app --reload --port 8080
```

Layout: `src/mantle_gateway/`
- `routes/`: HTTP endpoints.
- `translate/`: the protocol translators.
- `catalog.py`: model discovery and routing rules.
- `auth.py`: inbound auth dependency and Bedrock tokens.
- `security/`: optional controls (identity and policy, limits, inspection, audit log, metrics).
- `upstream.py`: HTTP client, retries, error mapping.

### Releases

Releases are cut automatically by [python-semantic-release](https://python-semantic-release.readthedocs.io) in CI. On every push to `main`, once the tests pass, the commits since the last tag decide the next version:

| Commit message starts with | Release |
|---|---|
| `fix:` or `perf:` | Patch (0.4.0 → 0.4.1) |
| `feat:` | Minor (0.4.0 → 0.5.0) |
| `feat!:`, `fix!:`, or a `BREAKING CHANGE:` footer | Minor while the version is 0.x; major from 1.0.0 |
| `docs:`, `chore:`, `ci:`, `test:`, `refactor:`, `style:`, `build:` | None |

When there is something to release, the job updates the version (`pyproject.toml`, `__init__.py`, `uv.lock`) and `CHANGELOG.md`, commits that as `chore(release): x.y.z`, tags `vX.Y.Z`, creates the GitHub release, and the image is pushed as `X.Y.Z` and `X.Y` as well as `latest`.

- Write commits as [Conventional Commits](https://www.conventionalcommits.org). A commit that does not follow the format is ignored: it triggers no release and is left out of the changelog. With squash merges it is the pull request title that counts.
- Do not edit the version or `CHANGELOG.md` by hand, and do not push `v*` tags for normal releases.
- Going to 1.0.0 is a deliberate step: set `major_on_zero = true` in `pyproject.toml` (or run `semantic-release version --major` once).
- To preview the next version locally: `uvx python-semantic-release==10.7.0 --noop version --print` on `main`.

## Limitations

- Model IDs and per-model quirks change often. Defaults are pattern-based. Override per model in `models.yaml` (`api`, `base`, `thinking`, `allow_sampling`, `forced_tool_choice`, `max_tokens`).
- Only Bearer-token auth is used upstream. IAM credentials are turned into Bearer tokens; direct SigV4 request signing isn't implemented.
- `n > 1`, `logprobs`, and audio input/output aren't supported on the Claude and Responses routes.
- Embeddings support Titan and Cohere models. Open WebUI can't say whether text is a query or a document, so Cohere `input_type` defaults to `search_document`. Override it per model, or send `input_type` in the request.
