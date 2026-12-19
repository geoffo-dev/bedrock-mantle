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

If a named key restricts `endpoints`, include the ones in the last column or the client gets `403`.

Quick check that an address and key work:

```bash
curl -s https://<gateway>/v1/models -H "Authorization: Bearer $KEY"
```

The Open WebUI and Claude Code settings below were run against this gateway or checked against the tool's current documentation. The LibreChat and OpenCode examples follow those projects' documented config formats but were not run against this gateway; check them against the version you use.

## Shared key or a key per person?

Chat front ends (Open WebUI, LibreChat) are servers with their own user accounts, so they normally hold **one key for the whole application**, and the gateway learns who the end user is from a header the application forwards. Command-line tools (Claude Code, OpenCode) run on a person's machine, so each person uses **their own key**, ideally one they created in the portal.

| | One application key | A key per person |
|---|---|---|
| Fits | Open WebUI, LibreChat | Claude Code, OpenCode, scripts; LibreChat optionally |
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

**A key per person** is not a good fit for Open WebUI. Its per-user *Direct Connections* feature calls the API from the user's browser, and the gateway does not send the cross-origin (CORS) headers a browser requires, so those calls are refused unless your ingress adds the headers. Use the application key with user forwarding above, and keep personal keys for command-line tools and scripts.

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

- With the `headers` entry, set `AUDIT_USER_HEADER=x-user-email` on the gateway to record each LibreChat user. One gateway can only read one such header, so if Open WebUI and LibreChat share a gateway, make both send the same header name.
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

## Other clients

- **OpenAI SDKs, LangChain and similar:** base URL `https://<gateway>/v1`, your key as the API key.
- **Anthropic SDKs:** base URL `https://<gateway>`, your key as the API key.
- **Codex CLI and other Responses API clients:** base URL `https://<gateway>/v1`, wire API `responses`. The key needs the `responses` endpoint.

## When something is refused

| Status | Meaning | What to do |
|---|---|---|
| `401` | Key missing, wrong, expired, disabled or blocked | Check the key; renew or recreate it in the portal; ask an admin if blocked |
| `403` | The key may not use that model or endpoint | Use a model from `/v1/models`, or ask for the key's policy to be changed |
| `429` | A rate limit or quota was reached | Wait for the `retry-after` seconds; your allowance is shown in the portal |
| `400` with "blocked by content policy" | The prompt matched a content rule, such as a pasted credential | Remove the flagged content |
| `413` | Request body too large | Send smaller attachments |

Every response carries an `x-request-id` header. Quote it to an admin, who can find the request in the audit log or the admin UI's Activity view. Portal users can see the same ID in their own request list.
