# Deployment guide

The gateway runs in anything from one container with one shared key to several replicas with Redis, Keycloak sign-in and self-service keys. Each level below adds to the one before it, and nothing changes until you turn it on. Pick the lowest level that covers what you need.

| | 1. Simple gateway | 2. Security controls | 3. Scaled out | 4. Admin UI | 5. Self-service |
|---|---|---|---|---|---|
| What you get | One OpenAI-compatible endpoint for Bedrock Mantle | Named keys, limits, content inspection, audit log, metrics | Several replicas with exact shared limits | Dashboard of who uses what; keys managed in a browser | People issue their own keys; limits per person by group |
| Keys | One shared `API_KEY` | Named keys in `security.yaml` | Same | Created in the admin UI | Created by each user in the portal |
| Who is identified | Nobody (one shared key) | Each key; end users if the client forwards them | Same | Same, with charts | Each person |
| Extra components | None | None (Prometheus optional) | Redis | Redis, an OIDC provider (Keycloak) | Same as 4 |
| Config change needs a restart | Yes | Yes (keys, limits) | Yes | No for keys, their limits and controls | No for keys or one person's limits and controls; yes for tiers |
| State | None | None | Rate-limit counters in Redis | Usage history and keys in Redis | Same |

The examples use Docker Compose first and Kubernetes second. The settings are the same environment variables either way; the [README](../README.md) lists every one. Once it is running, the [admin guide](admin.md) covers day-to-day use of the admin UI and the [client guide](clients.md) covers connecting tools.

## Before you start: AWS access

Every level needs the gateway to reach Bedrock. Choose one:

- **Bedrock API key**: set `AWS_BEARER_TOKEN_BEDROCK`.
- **IAM role or credentials**: leave that variable unset and give the container credentials the usual AWS way (IRSA or Pod Identity on EKS, a task role on ECS, a mounted profile locally). The gateway mints short-lived Bedrock tokens itself.

Set `AWS_REGION` to a region that has Bedrock Mantle. See [AWS credentials](../README.md#aws-credentials) for the IAM permissions.

## Level 1: simple gateway

One container, one shared key. This is the original way of running it: every client sends the same `API_KEY`, and the gateway translates and forwards.

**Docker Compose**

```bash
cp .env.example .env       # set API_KEY, AWS_REGION and AWS credentials
docker compose up -d --build
curl -s localhost:8080/v1/models -H "Authorization: Bearer $API_KEY"
```

The bundled `docker-compose.yml` also starts Open WebUI on port 3000, already pointed at the gateway.

**Kubernetes**

```bash
kubectl create namespace mantle-gateway
kubectl -n mantle-gateway create secret generic mantle-gateway \
  --from-literal=API_KEY="$(openssl rand -hex 32)" \
  --from-literal=AWS_BEARER_TOKEN_BEDROCK="<bedrock api key>"   # omit when using IRSA / Pod Identity
kubectl apply -k deploy/k8s
```

Set `AWS_REGION` and the image tag in `deploy/k8s/kustomization.yaml`. The manifest runs two replicas, which is fine at this level because nothing is shared between them. For a single pod, set `replicas: 1` in `deploy/k8s/deployment.yaml`.

**What you do not have at this level:** any record of who made which request, any limit on use, or a way to revoke one client without changing the key for all of them.

## Level 2: security controls

Still one container and no extra services. You add a `security.yaml` file and a few environment variables. Each control is separate; turn on only what you want.

**1. Named keys with their own policy.** Create a key and its config entry:

```bash
python -m mantle_gateway.security new-key open-webui
```

Put the printed entry in a copy of [`config/security.example.yaml`](../config/security.example.yaml):

```yaml
defaults:
  limits: {requests_per_minute: 120, tokens_per_minute: 400000}
keys:
  - id: open-webui
    key_sha256: "<printed hash>"
    endpoints: [chat, embeddings, models]
  - id: ci-agents
    key_sha256: "<printed hash>"
    endpoints: [messages]
    limits: {tokens_per_day: 5000000}
```

Only the hash of each key is stored. Give the key itself to the client.

**2. Turn the controls on.**

```bash
SECURITY_CONFIG=/app/config/security.yaml   # named keys, policy, limits
AUDIT_LOG=true                              # one JSON line per request on stdout
LOG_FORMAT=json
METRICS_ENABLED=true                        # Prometheus /metrics
DLP_ENABLED=true                            # block or mask secrets and card numbers in prompts
# GUARDRAIL_ID=<id>                         # optional: a Bedrock guardrail as well (billed by AWS)
AUDIT_USER_HEADER=x-openwebui-user-email    # record the end user a chat UI forwards
```

In Compose, mount the file next to `models.yaml`. In Kubernetes, add `security.yaml` to the `mantle-gateway-models` ConfigMap in `kustomization.yaml` and uncomment the matching lines there.

**Optional: different controls for different keys.** With DLP or a guardrail on, every key is inspected. `controls` in `defaults` or on a key switches each one (`dlp`, `guardrail`, `output`) on or off, for example `controls: {dlp: false}` on a key for a trusted batch job. See [Content inspection](../README.md#content-inspection).

**Optional: browser clients.** A web app that calls the gateway from the browser needs `CORS_ALLOW_ORIGINS` set to its address. See [Browser apps](clients.md#browser-apps-cors).

**Optional: cost estimates and budgets.** Give the models a `price` in `models.yaml` (per million tokens, from the Bedrock pricing page for your region) and the audit log, metrics and UIs show estimated spend. Add `budget_per_month` to a key's `limits`, or to `defaults`, to refuse requests with `429` once that much has been spent in a calendar month. See [Cost and budgets](../README.md#cost-and-budgets).

**3. Collect the output.** Ship the container's stdout to your log system; audit events are the lines with an `event` field. To try Prometheus and Grafana locally:

```bash
docker compose -f docker-compose.yml -f docker-compose.monitoring.yml up -d
```

That gives Prometheus on port 9090 and Grafana on port 3001 with a ready-made dashboard and alert rules. On Kubernetes with the Prometheus Operator, `kubectl apply -n mantle-gateway -f deploy/k8s/monitoring/`.

**Limits of this level:** keys and limits live in a file, so changing them means a redeploy. With more than one replica, each replica counts limits on its own, so a limit of 100 a minute allows up to 100 per replica.

## Level 3: scaled out with Redis

Add Redis when you run several replicas and need limits to be exact across them. It is also the prerequisite for levels 4 and 5.

```bash
REDIS_URL=redis://redis:6379/0
# RATE_LIMIT_FAIL_OPEN=false   # refuse requests if Redis is down, instead of per-replica counting
```

- Use any Redis 6 or later: a managed one (ElastiCache, MemoryDB) or one you run. The repository does not deploy Redis on Kubernetes; `docker-compose.monitoring.yml` includes one for local use.
- Rate limiting costs one Redis round trip per request. If Redis is unreachable, the gateway keeps serving and falls back to per-replica counting unless you set `RATE_LIMIT_FAIL_OPEN=false`.
- Concurrency limits are always counted per replica.
- Set `FORWARDED_ALLOW_IPS` to your ingress or load balancer range so client addresses in the audit log are trustworthy.
- Streams are long-lived responses: raise the ingress read timeout and turn off response buffering.

Nothing else changes for clients or for `security.yaml`.

## Level 4: admin UI with Keycloak

Adds a dashboard at `/admin` showing usage per key, model and end user, security events and recent requests, and lets admins create, edit, disable, rotate and delete keys without a redeploy. Sign-in goes through your identity provider; only people with the admin role get in.

**In Keycloak**

1. Create a client, for example `mantle-admin-ui`: OpenID Connect, *Client authentication* on, *Standard flow* only.
2. Valid redirect URI `<ADMIN_BASE_URL>/admin/callback`; valid post-logout redirect URI `<ADMIN_BASE_URL>/admin`.
3. Create a realm role `mantle-admin` and assign it to your admins.

**On the gateway**

```bash
ADMIN_UI_ENABLED=true
ADMIN_BASE_URL=https://gateway-admin.example.com      # the address admins use
OIDC_ISSUER=https://keycloak.example.com/realms/<realm>
OIDC_CLIENT_ID=mantle-admin-ui
OIDC_CLIENT_SECRET=<client secret>                    # in a Secret
ADMIN_SESSION_SECRET=<openssl rand -hex 32>           # in a Secret; the same on every replica
REDIS_URL=redis://redis:6379/0
```

On Kubernetes, add `OIDC_CLIENT_SECRET` and `ADMIN_SESSION_SECRET` to the `mantle-gateway` Secret and the rest to `kustomization.yaml`.

**Network.** `/admin` is served on the same port as the API. Route it on an internal or VPN-only ingress host and leave it off the public one. For example, with two Ingress resources pointing at the same Service: the public host routes only the `/v1` path, the internal host routes `/admin`.

**Other providers.** Entra ID, Okta and others work the same way; set `OIDC_ADMIN_CLAIM` and `OIDC_ADMIN_VALUE` to a claim and value your provider issues, for example `groups` and a group ID.

**Optional: end users and recorded text.** With `AUDIT_USER_HEADER` set, the UI has an **End users** view with a dashboard per person behind a shared application key. `ACTIVITY_CONTENT=true` additionally lets admins switch on recording of prompt and response text for chosen keys, kept `ACTIVITY_CONTENT_DAYS` (7) in Redis. Leave it unset if nobody should be able to read conversations. See [Recording prompts and responses](../README.md#recording-prompts-and-responses).

Keys from `security.yaml` and `API_KEY` keep working and show as read-only in the UI. For keys made in the UI, admins can change limits, the monthly budget and content controls at any time. How to use the UI is in the [admin guide](admin.md); settings are in the README under [Admin UI](../README.md#admin-ui).

## Level 5: self-service keys

Adds a portal at `/portal` where each person signs in and issues their own keys, so admins do not distribute keys at all. Limits are set per group and counted per person.

**In Keycloak**

1. On the same client, add redirect URI `<PORTAL_BASE_URL>/portal/callback` and post-logout URI `<PORTAL_BASE_URL>/portal`.
2. Create a realm role `mantle-user` for everyone who may have keys, and one per higher tier, such as `mantle-power`. Assign them through groups.

**Tiers in `security.yaml`**

```yaml
tiers:
  - name: power-user
    groups: [mantle-power]
    limits: {requests_per_minute: 300, tokens_per_day: 20000000}
  - name: standard                 # no groups: everyone else
    max_tokens: 8000
    limits: {requests_per_minute: 60, tokens_per_minute: 200000, tokens_per_day: 2000000, concurrent: 4}
```

End the list with a tier that has no `groups`; someone who matches no tier gets the file's `defaults`.

A tier can also switch content controls on or off for its people (`controls: {guardrail: false}`), and an admin can give one person or one key different limits or controls from the UI without a restart. See [Content inspection](../README.md#content-inspection) and [Self-service keys](../README.md#self-service-keys).

**On the gateway**

```bash
SELF_SERVICE_ENABLED=true
PORTAL_BASE_URL=https://gateway.example.com   # the address users reach; defaults to ADMIN_BASE_URL
SECURITY_CONFIG=/app/config/security.yaml
# SELF_SERVICE_MAX_KEYS=3
# SELF_SERVICE_KEY_DAYS=90
```

**Network.** Unlike `/admin`, the portal has to be reachable by your users: route `/portal` on the same host as `/v1`.

**Day to day**

- A person signs in at `/portal`, creates a key, and uses it in their tools. See the [client guide](clients.md).
- Keys expire after `SELF_SERVICE_KEY_DAYS` unless renewed, and renewing needs a sign-in.
- Admins see everyone under **People** in the admin UI and can block a person, which refuses all of their keys within seconds. Do this for leavers: removing someone from Keycloak stops them renewing, but does not cancel keys they already hold.
- Admins can also give one person their own limits, budget or content controls there. See the [admin guide](admin.md#people).

Details are in the README under [Self-service keys](../README.md#self-service-keys).

## Side by side: the smallest and the fullest setup

**Smallest (level 1)**

```bash
API_KEY=<one shared key>
AWS_REGION=eu-west-1
AWS_BEARER_TOKEN_BEDROCK=<bedrock api key>
```

One container. No state, no other services.

**Fullest (level 5 with monitoring)**

```bash
# AWS
AWS_REGION=eu-west-1                     # credentials from IRSA / Pod Identity
# Controls
SECURITY_CONFIG=/app/config/security.yaml
AUDIT_LOG=true
LOG_FORMAT=json
METRICS_ENABLED=true
DLP_ENABLED=true
AUDIT_USER_HEADER=x-openwebui-user-email
FORWARDED_ALLOW_IPS=<ingress range>
# Shared state
REDIS_URL=redis://redis:6379/0
# Sign-in
OIDC_ISSUER=https://keycloak.example.com/realms/main
OIDC_CLIENT_ID=mantle-admin-ui
OIDC_CLIENT_SECRET=<secret>
ADMIN_SESSION_SECRET=<secret>
# Admin UI and portal
ADMIN_UI_ENABLED=true
ADMIN_BASE_URL=https://gateway-admin.example.com
SELF_SERVICE_ENABLED=true
PORTAL_BASE_URL=https://gateway.example.com
```

Two or more gateway replicas, Redis, Keycloak, Prometheus and Grafana, a log pipeline, and two ingress hosts. `API_KEY` can be left unset once every client has a named or self-service key.

## Moving up a level without breaking clients

- Existing `API_KEY` keys keep working at every level, as the key named `default`. Remove them only when the clients using them have their own keys.
- Add controls in observe-only form first: turn on `AUDIT_LOG` and `METRICS_ENABLED`, and set DLP detectors to `log` rather than `block`, then tighten once you have seen real traffic.
- Rate limits return `429` with a `retry-after` header. Most clients retry on their own; check the ones you rely on.
- Turning on the audit log, metrics or token limits makes the gateway ask for usage on streamed chat responses, so clients receive one extra final chunk carrying token counts.
