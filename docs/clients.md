# Connecting clients

How to point common tools at the gateway. Every client needs two things: the gateway address and a key.

- **Address.** OpenAI-style clients use `https://<gateway>/v1`. Anthropic-style clients (Claude Code) use `https://<gateway>` with no `/v1`.
- **Key.** Whichever kind your deployment issues: the shared `API_KEY`, a named key from an admin, or a key you created yourself at `https://<gateway>/portal`. All are sent the same way, as `Authorization: Bearer <key>` or `x-api-key: <key>`.
- **Models.** `GET /v1/models` lists what your key may use. Names are the aliases from `models.yaml` (for example `claude-opus-5-5`) or the Bedrock model IDs (`anthropic.claude-opus-5-5`).

| Client | Speaks | Base URL | Key policy needs these endpoints |
|---|---|---|---|
| Open WebUI | OpenAI Chat Completions | `https://<gateway>/v1` | `chat`, `models`, `embeddings` (for RAG) |
| LibreChat | OpenAI Chat Completions | `https://<gateway>/v1` | `chat`, `models` |
| Claude Code | Anthropic Messages | `https://<gateway>` | `messages` |
| OpenCode | OpenAI Chat Completions | `https://<gateway>/v1` | `chat`, `models` |
| Strands Agents | OpenAI Chat Completions or Anthropic Messages | `https://<gateway>/v1` or `https://<gateway>` | `chat` or `messages` |
| kagent | OpenAI Chat Completions | `http://mantle-gateway.<namespace>.svc:8080/v1` | `chat` |

If a named key restricts `endpoints`, include the ones in the last column or the client gets `403`.

Quick check that an address and key work:

```bash
curl -s https://<gateway>/v1/models -H "Authorization: Bearer $KEY"
```

How far each example has been checked: the Open WebUI and Claude Code settings were run against this gateway or checked against the tool's current documentation. Strands Agents 1.70 was run against this gateway with a mock Bedrock behind it (chat on both providers, a tool call, and a refused key). The LibreChat, OpenCode and kagent examples follow those projects' config formats but were not run or checked against their documentation; check them against the version you use.

## Getting your own key from the portal

If your organisation has turned on self-service keys, you do not need to ask anyone for a key.

1. Open `https://<gateway>/portal` and sign in with your work account.
2. Choose **New key**, give it a name that says where it will live (`laptop`, `ci`), and create it.
3. Copy the key straight away. It is shown once; only a hash is kept. If you lose it, rotate the key to get a new one.
4. Put it in your tool as shown in the sections below.

![Key portal](img/portal.png)

What else the portal shows:

- **Your allowance**: requests per minute, tokens per day, monthly budget and so on. It is shared by all your keys, so a second key does not give you more. It comes from your group, and an admin can change it for you.
- **Your usage** and estimated spend, and your **last 100 requests** with model, result, tokens, time taken and request ID. Prompt and response text is never shown here. It is not stored either, unless an admin has switched on recording for your keys, in which case the portal shows a notice at the top.
- **Rotate** (new secret, same key), **Renew** (push the expiry date out) and **Delete** for each key.

Keys expire after a set period (90 days unless your admins chose otherwise). Sign in and renew before then; an expired key gets `401`. Use a separate key per machine or job, so one can be rotated without disturbing the others.

## Shared key or a key per person?

Chat front ends (Open WebUI, LibreChat) are servers with their own user accounts, so they normally hold **one key for the whole application**, and the gateway learns who the end user is from a header the application forwards. Command-line tools (Claude Code, OpenCode) run on a person's machine, so each person uses **their own key**, ideally one they created in the portal.

| | One application key | A key per person |
|---|---|---|
| Fits | Open WebUI, LibreChat, kagent, deployed agents | Claude Code, OpenCode, scripts, agents in development; LibreChat optionally |
| Who the gateway sees | The application; the end user only if forwarded | The person |
| Limits apply to | The whole application | Each person |
| Set up by | An admin, once | Each user in the portal |

## Open WebUI

**One application key (usual).** Set these on the Open WebUI container, or enter the same values under **Admin Settings → Connections → OpenAI API**:

```yaml
environment:
  ENABLE_OLLAMA_API: "false"
  OPENAI_API_BASE_URL: https://<gateway>/v1
  OPENAI_API_KEY: <gateway key>
  # RAG embeddings through the gateway
  RAG_EMBEDDING_ENGINE: openai
  RAG_OPENAI_API_BASE_URL: https://<gateway>/v1
  RAG_OPENAI_API_KEY: <gateway key>
  RAG_EMBEDDING_MODEL: titan-embed-v2
  # Tell the gateway which user each request is for
  ENABLE_FORWARD_USER_INFO_HEADERS: "true"
```

On the gateway, set `AUDIT_USER_HEADER=x-openwebui-user-email`. The audit log and the admin UI then show each Open WebUI user under the application's key. This is attribution only: the header is supplied by Open WebUI, and limits still apply to the application key as a whole.

- Thinking is shown in Open WebUI's "Thinking" panel with the gateway default `REASONING_FORMAT=reasoning_content`.
- The repository's `docker-compose.yml` starts Open WebUI already wired this way.

**A key per person.** Open WebUI's per-user *Direct Connections* feature (an admin enables it; each user then adds a connection under **Settings → Connections** with URL `https://<gateway>/v1` and their own portal key) calls the API from the user's browser. For that the gateway must be reachable from users' machines and must allow Open WebUI's address as a browser origin:

```bash
CORS_ALLOW_ORIGINS=https://chat.example.com     # on the gateway; comma-separate several
```

Without this setting the gateway sends no cross-origin headers and browsers refuse the calls. See [Browser apps](#browser-apps-cors).

## LibreChat

Add the gateway as a custom endpoint in `librechat.yaml`:

```yaml
version: 1.2.1
endpoints:
  custom:
    - name: "Mantle Gateway"
      apiKey: "${MANTLE_GATEWAY_KEY}"          # set in LibreChat's .env
      baseURL: "https://<gateway>/v1"
      models:
        default: ["claude-opus-5-5", "claude-sonnet-5-5"]
        fetch: true                            # list models from the gateway
      titleConvo: true
      titleModel: "current_model"
      modelDisplayLabel: "Mantle"
      headers:
        x-user-email: "{{LIBRECHAT_USER_EMAIL}}"   # forward the signed-in user
```

- With the `headers` entry, set `AUDIT_USER_HEADER=x-user-email` on the gateway to record each LibreChat user. Admins then see each person under **End users** in the admin UI, with their own usage dashboard and request list. One gateway can only read one such header, so if Open WebUI and LibreChat share a gateway, make both send the same header name.
- **A key per person:** set `apiKey: "user_provided"`. LibreChat then asks each user for a key, and they paste the one from the portal.
- If a model rejects a parameter LibreChat sends by default, list it under `dropParams` for the endpoint.

## Claude Code

Claude Code speaks the Anthropic Messages API, which the gateway passes through to Bedrock at `/v1/messages`. Give it the gateway address **without** `/v1`:

```bash
export ANTHROPIC_BASE_URL=https://<gateway>
export ANTHROPIC_AUTH_TOKEN=<your gateway key>          # sent as Authorization: Bearer
export ANTHROPIC_MODEL=claude-opus-5-5
export ANTHROPIC_DEFAULT_HAIKU_MODEL=claude-haiku-5-5   # small model used for background tasks
claude
```

To make it permanent, put the same values in `~/.claude/settings.json`:

```json
{
  "env": {
    "ANTHROPIC_BASE_URL": "https://<gateway>",
    "ANTHROPIC_AUTH_TOKEN": "<your gateway key>",
    "ANTHROPIC_MODEL": "claude-opus-5-5",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL": "claude-haiku-5-5"
  }
}
```

- Use model names your gateway lists. Both the main model and the small background model must be ones your key may use.
- Do not put the key in a project's `.claude/settings.json`, which is committed. Use the user file above, or `.claude/settings.local.json` for one project.
- `ANTHROPIC_API_KEY` also works; it is sent as `x-api-key` and Claude Code asks once to approve it.
- To avoid storing the key in a file, set `apiKeyHelper` in settings to a command that prints it (for example one that reads your password manager).
- Requests reach Bedrock unchanged, including any `anthropic-beta` flags Claude Code adds. If you see an error such as `Unexpected value(s)` for `anthropic-beta`, set `CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1`.
- If you were signed in to a Claude subscription before, the settings above take priority; run `/logout` if Claude Code warns about conflicting sign-ins.
- A named key for Claude Code only needs the `messages` endpoint.

## OpenCode

Add the gateway as an OpenAI-compatible provider in `opencode.json` (project) or `~/.config/opencode/opencode.json` (user):

```json
{
  "$schema": "https://opencode.ai/config.json",
  "provider": {
    "mantle": {
      "npm": "@ai-sdk/openai-compatible",
      "name": "Mantle Gateway",
      "options": {
        "baseURL": "https://<gateway>/v1",
        "apiKey": "{env:MANTLE_GATEWAY_KEY}"
      },
      "models": {
        "claude-opus-5-5": { "name": "Claude Opus 5.5" },
        "claude-sonnet-5-5": { "name": "Claude Sonnet 5.5" }
      }
    }
  },
  "model": "mantle/claude-opus-5-5"
}
```

```bash
export MANTLE_GATEWAY_KEY=<your gateway key>
opencode
```

- List each model you want under `models`, using names from the gateway's `/v1/models`.
- This route goes through the gateway's Chat Completions translation, which covers streaming, tool calls, images and thinking.

## Strands Agents

[Strands](https://strandsagents.com) agents normally call Bedrock directly with AWS credentials. Pointing them at the gateway instead means the agent needs only a gateway key, and its use is limited, inspected and recorded like any other client.

**OpenAI-compatible provider** (any model the gateway serves):

```bash
pip install 'strands-agents[openai]'
```

```python
import os
from strands import Agent
from strands.models.openai import OpenAIModel

model = OpenAIModel(
    client_args={"api_key": os.environ["MANTLE_GATEWAY_KEY"], "base_url": "https://<gateway>/v1"},
    model_id="claude-opus-5-5",
    params={"max_tokens": 4096},
)
agent = Agent(model=model, tools=[...])
agent("Summarise yesterday's incidents")
```

**Anthropic provider** (Claude only; requests pass through to Bedrock untranslated, so Anthropic-specific features behave as they do natively):

```bash
pip install 'strands-agents[anthropic]'
```

```python
from strands.models.anthropic import AnthropicModel

model = AnthropicModel(
    client_args={"api_key": os.environ["MANTLE_GATEWAY_KEY"], "base_url": "https://<gateway>"},  # no /v1
    model_id="claude-opus-5-5",
    max_tokens=4096,
)
```

- A deployed agent is an application: give it its own named key, with limits sized for it. While developing, use your personal portal key.
- A refused key surfaces in Strands as an authentication error carrying the gateway's message; a rate limit as a `429`, which the underlying client retries.
- For embeddings, use the OpenAI client against `https://<gateway>/v1/embeddings` with a model such as `titan-embed-v2`.

## kagent

[kagent](https://kagent.dev) runs agents inside Kubernetes and reads model settings from a `ModelConfig` resource. Use its OpenAI provider with the gateway's in-cluster address:

```bash
kubectl -n kagent create secret generic mantle-gateway-key --from-literal=API_KEY=<gateway key>
```

```yaml
apiVersion: kagent.dev/v1alpha2
kind: ModelConfig
metadata:
  name: mantle-claude
  namespace: kagent
spec:
  provider: OpenAI
  model: claude-opus-5-5
  apiKeySecret: mantle-gateway-key
  apiKeySecretKey: API_KEY
  openAI:
    baseUrl: http://mantle-gateway.mantle-gateway.svc:8080/v1
---
apiVersion: kagent.dev/v1alpha2
kind: Agent
metadata:
  name: cluster-helper
  namespace: kagent
spec:
  type: Declarative
  declarative:
    modelConfig: mantle-claude
    systemMessage: You help operate this cluster.
```

- Field names differ between kagent API versions (older releases use `v1alpha1` with `apiKeySecretRef`); `kubectl explain modelconfig.spec` shows what your install expects.
- Create a named gateway key for kagent (or one per agent, to see each agent separately in the admin UI) and allow it the `chat` endpoint.
- If a NetworkPolicy restricts the gateway's namespace, allow traffic from the `kagent` namespace to port 8080.
- Agents can make many calls in a loop. Give the key a `tokens_per_day` limit and a `concurrent` limit.

## Browser apps (CORS)

A web page can call `/v1` directly only if the gateway allows its origin:

```bash
CORS_ALLOW_ORIGINS=https://chat.example.com,https://tools.example.com
```

- Off by default: with the variable unset the gateway sends no cross-origin headers.
- It applies to `/v1` only. The admin UI and the portal never accept cross-origin calls.
- `*` allows any website to call the API with a key the page already holds. Cookies are never accepted cross-origin, so this does not expose the admin UI, but prefer listing origins.
- A key used from a browser is visible to that browser's user. Use personal keys there, never an application's shared key.

## Other clients

- **OpenAI SDKs, LangChain and similar:** base URL `https://<gateway>/v1`, your key as the API key.
- **Anthropic SDKs:** base URL `https://<gateway>`, your key as the API key.
- **Codex CLI and other Responses API clients:** base URL `https://<gateway>/v1`, wire API `responses`. The key needs the `responses` endpoint.

## When something is refused

| Status | Meaning | What to do |
|---|---|---|
| `401` | Key missing, wrong, expired, disabled or blocked | Check the key; renew or recreate it in the portal; ask an admin if blocked |
| `403` | The key may not use that model or endpoint | Use a model from `/v1/models`, or ask for the key's policy to be changed |
| `429` | A rate limit or quota was reached | Wait for the `retry-after` seconds; your allowance is shown in the portal, and an admin can raise it for you or for one key |
| `429` "Monthly budget reached" | Your estimated spend for the month has reached your budget | It frees up at the start of the next month (UTC); ask an admin if you need more before then |
| `400` with "blocked by content policy" | The prompt matched a content rule, such as a pasted credential | Remove the flagged content. If your work needs that kind of text, an admin can change the checks for your key |
| `413` | Request body too large | Send smaller attachments |

Every response carries an `x-request-id` header. Quote it to an admin, who can find the request in the audit log or the admin UI's Activity view. Portal users can see the same ID in their own request list.
