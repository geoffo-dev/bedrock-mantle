# Admin guide

For the people who look after the gateway day to day: seeing who is using what, issuing and changing keys, adjusting someone's limits or content controls, and following up on a refused request. It covers the admin UI at `https://<gateway-admin>/admin`.

Setting the UI up (identity provider, Redis, settings) is in the [deployment guide](deployment.md), levels 4 and 5. What users do on their side is in the [client guide](clients.md).

| I want to… | Go to |
|---|---|
| See overall traffic, spend and refusals | [Overview](#overview) |
| Give an application or team a key | [Keys → New key](#create-a-key) |
| Raise a limit or budget for one key | [Keys → Edit](#change-a-keys-limits-budget-or-controls) |
| Raise a limit or budget for one person | [People → Edit](#give-one-person-different-limits-or-controls) |
| Turn DLP or the guardrail off (or on) for a key or a person | [Content controls](#content-controls) |
| Cut off a leaked key | [Rotate, disable or delete](#rotate-disable-or-delete-a-key) |
| Cut off a person | [People → Block](#block-a-person) |
| See what one person behind a shared app (LibreChat, Open WebUI) is doing | [End users](#end-users) |
| Read the prompt and response of a request | [Recording prompts and responses](#recording-prompts-and-responses) |
| Find out why a request was refused | [Activity](#find-out-why-a-request-was-refused) |
| Change tiers, defaults, DLP patterns or prices | [What needs a config change](#what-needs-a-config-change) |

## Signing in

Open `/admin` and sign in through your identity provider. You need the admin role (by default the Keycloak realm role `mantle-admin`); anyone else is refused, and the attempt is logged. A session lasts 8 hours unless your deployment sets `ADMIN_SESSION_HOURS` differently. An API key never opens the admin UI, and an admin session cannot be used to call models.

Most views have a **24 hours / 7 days / 30 days** switch. Usage figures are totals for the period chosen.

## Overview

![Overview](img/admin-overview.png)

The landing page answers "is anything unusual happening?":

- **Tiles**: requests, tokens in and out, estimated spend (only when models have prices), requests refused by a control, rate-limited requests and errors.
- **Charts and tables**: traffic over time, the busiest keys and models, and security events.

Click a key anywhere to open its detail page.

## Keys

![Keys](img/admin-keys.png)

Every key the gateway accepts, with who it was issued to, its status, limits, last use and usage for the period. There are three kinds:

| Kind | Where it comes from | Editable here |
|---|---|---|
| Managed | Created in this UI | Yes |
| Self-service | Created by a person in the portal (marked *self-service*) | Yes |
| File and `API_KEY` keys | `security.yaml` or the `API_KEY` setting | No, read-only |

### Create a key

1. **Keys → New key.**
2. Give it a name. The name appears in logs, metrics and reports and cannot be changed later, so name it after the application or team (`open-webui`, `ci-agents`).
3. Optionally fill in who it is issued to, a note, and an expiry date.
4. Restrict it if needed: allowed models (patterns such as `claude-*`), allowed endpoints, a tier, limits, a monthly budget, a cap on output tokens, and content controls. Anything left empty follows the tier, then the gateway defaults.
5. **Create key.** The key is shown **once**. Copy it and pass it to its owner over a secure channel; only a hash is stored, so it cannot be shown again. If it is lost, rotate the key.

The [client guide](clients.md) lists which endpoints each tool needs. A key restricted to the wrong endpoints gets `403`.

### Change a key's limits, budget or controls

**Keys → Edit** on the key's row.

![Edit a key](img/admin-edit-key.png)

- **Limits**: requests per minute, tokens per minute, tokens per day, concurrent requests. Empty means "use the tier or the default".
- **Budget / month**: estimated spend allowed per calendar month (UTC). Needs model prices in `models.yaml`. Raising it lets a key that has hit its budget work again straight away.
- **Content controls**: see [below](#content-controls).

Changes apply on the replica you are connected to immediately and reach the others within `KEY_REFRESH_SECONDS` (15 seconds by default). Nothing restarts and clients do not notice.

For a self-service key, think about whether you mean the key or the person. Editing the key changes that one key. To change what a person gets across all their keys, use [People → Edit](#give-one-person-different-limits-or-controls).

### Rotate, disable or delete a key

| Action | Effect | Use it when |
|---|---|---|
| **Rotate** | The current key stops working and a new one is shown once. Name, settings and usage history are kept. | A key leaked or was lost |
| **Disable** / **Enable** | The key is refused with `401` until enabled again. | You need to pause a client while you investigate |
| **Delete** | The key is removed for good. Its usage history stays until it ages out. | The application or team has gone |

### One key's detail

Click a key's name for its usage by model and by end user, its budget, and its recent requests.

![Key detail](img/admin-key-detail.png)

The end-user breakdown appears when a chat front end forwards the user's identity and the gateway has `AUDIT_USER_HEADER` set. It is how you see individuals behind a shared application key.

## People

Shown when self-service keys are on. One row per person who has created keys in the portal, with their tier, their keys, usage, and spend against their budget.

![People](img/admin-people.png)

A person's limits and budget are counted across all their keys together, so a second key does not double their allowance.

### Give one person different limits or controls

**People → Edit.**

![Edit a person](img/admin-edit-person.png)

Set only what should differ from their tier; the hint under each field shows what applies now. These settings:

- apply to all of the person's keys, current and future;
- win over their tier, and stay when their groups change or they rotate keys;
- are shown in the **Tier and own settings** column, so exceptions stay visible;
- are removed with **Clear overrides**, which puts the person back on their tier.

A setting made on one of their keys under **Keys** still wins over the person's setting for that key.

Typical uses: a temporary higher budget for a project, a higher rate limit for someone running a batch job, or switching DLP off for someone whose work legitimately involves the kind of text it blocks.

### Block a person

**People → Block** refuses all of that person's keys within seconds and stops them creating, rotating or renewing keys. **Unblock** reverses it.

Do this for leavers and for misuse. Removing someone from the identity provider stops them signing in to the portal, but keys they already hold keep working until they expire.

## End users

Shown when the gateway has `AUDIT_USER_HEADER` set. A chat front end such as LibreChat or Open WebUI uses one key for everybody, and forwards the signed-in user's name in a header. This view is how you see the individuals behind that key.

![End users](img/admin-end-users.png)

One row per name, across all application keys: requests, tokens, estimated spend, blocked or denied requests, rate-limited requests and errors. Click a name for that person's page:

![One end user](img/admin-end-user.png)

It has the same layout as a key's page: totals, requests and tokens over time, tokens by model, which application keys the requests came through, and their recent requests. **See all** opens Activity filtered to that person. End-user names in Activity and on a key's page link here too.

Things to keep in mind:

- The name is whatever the application sends. It is reliable only as far as you trust the application and its key; it is not a login.
- You cannot set limits or controls on an end user. Limits belong to the application's key. To limit individuals, give them their own keys through the portal ([People](#people)).
- **People** and **End users** are different lists: People have their own keys from the portal; end users share an application's key.
- A request refused before its model was looked up (for example blocked by DLP) is counted under "(none)" in the model chart.

## Content controls

Four controls can be set per key and per person:

| Control | What it does | Needs |
|---|---|---|
| Secret and card scanning (DLP) | Blocks or masks credentials, card numbers and your custom patterns in prompts | `DLP_ENABLED=true` |
| Bedrock guardrail | Sends prompts to your Bedrock guardrail | `GUARDRAIL_ID` |
| Inspect model output | Applies the same checks to responses | One of the two above |
| Record prompts and responses | Keeps the text so admins can read it under Activity | `ACTIVITY_CONTENT=true` |

Each is **Inherit**, **On** or **Off**. The gateway uses the first setting it finds, in this order:

1. the key
2. the person (self-service keys only)
3. the tier
4. `defaults` in `security.yaml`
5. the gateway settings (`DLP_ENABLED`, `GUARDRAIL_ID`, `INSPECT_OUTPUT`)

Two things to keep in mind:

- **On cannot start an engine.** If the gateway has no guardrail configured, setting the guardrail to On for a key does nothing. The form says so under each control.
- **Off is an exemption from a security control.** It takes effect immediately and is recorded in the audit log with your name. Prefer the narrowest scope that solves the problem (one key rather than one person, one person rather than a tier), and note the reason in the key's Note field.

## Recording prompts and responses

By default the gateway keeps no prompt or response text. If your deployment allows it (`ACTIVITY_CONTENT=true`), you can switch recording on where you need it:

1. **Keys → Edit** (or **People → Edit**), set **Record prompts and responses** to **On**, and save. The key shows a red *recording* tag in the Keys list.
2. Requests made with that key from then on have a **View text** button in Activity, on the key's page and on the end user's page.
3. **View text** shows the prompt and the response.

![A recorded request](img/admin-request-content.png)

Switch it **Off** (or back to Inherit) when you are done. Text already recorded stays readable until it expires.

- **It is text only**, and only the part of the request the gateway inspects: by default the newest turn, not the earlier conversation. Long text is cut off, and anything the DLP patterns match (card numbers, credentials) is masked before it is stored.
- **It expires.** Text is deleted after 7 days unless your deployment sets `ACTIVITY_CONTENT_DAYS` differently. The request's row stays; the button then reports that nothing is recorded.
- **Opening it is logged.** Each time you use View text, an *Admin change* event `view_content` with your name, the request ID and the key is written to the audit log and shown in Activity.
- **Portal users are told.** Someone whose keys are being recorded sees a notice in the key portal. End users of a shared application are not told by the gateway.
- **Use the narrowest scope**: one key for the time you need it, rather than a tier. You are storing people's conversations; make sure that is allowed where you work.

To record everyone behind a chat front end, switch it on for that application's key. Recording cannot be switched on for a single end user.

## Activity

![Activity](img/admin-activity.png)

The most recent requests and admin actions across all keys: time, result, key, end user, model, status, tokens and estimated cost, detail, time taken and client address. Prompt and response text appears only for keys with [recording](#recording-prompts-and-responses) switched on, behind **View text**; it is never in the list itself.

Filter by key or by event, or search by model, end user, client address or request ID. Clicking an end user's name opens [their page](#end-users).

### Find out why a request was refused

Ask the user for the `x-request-id` from the response (portal users can see it in their own request list), paste it into the search box, and read the **Detail** column.

| Result | Status | Usual cause | What you can do |
|---|---|---|---|
| Auth failure | `401` | Wrong, expired, disabled or deleted key, or a blocked person | Check the key's status under Keys; rotate or enable it, or unblock the person |
| Policy denied | `403` | The model or endpoint is outside the key's policy | Edit the key's allowed models or endpoints |
| Rate limited | `429` | A per-minute, daily or concurrency limit; the detail names which | Raise that limit on the key or the person, or ask them to slow down |
| Rate limited, "Monthly budget reached" | `429` | The month's estimated spend reached the budget | Raise the budget on the key or the person |
| Blocked | `400` | DLP or the guardrail matched; the detail names the detector | Usually correct: the user removes the content. For a false positive, switch that control off for the key or person, or change the detector in `security.yaml` |
| Flagged | `200` | A detector set to `log` matched, or output inspection matched on a stream | Nothing was refused; review if it recurs |
| Completed | `4xx` / `5xx` | The model or Bedrock returned an error | Check the gateway logs with the request ID |

## Your own actions are logged

Sign-ins, refused sign-ins and every change (creating, editing, rotating, disabling or deleting a key, blocking a person, changing a person's settings) are written to the audit log as `admin_login`, `admin_denied` and `admin_action`, with your identity, and appear under Activity as *Admin sign-in*, *Admin refused* and *Admin change*. Changes people make to their own keys in the portal show as *User key change*. The full, permanent record is the audit log in your log system; the UI keeps only the most recent events.

## What needs a config change

The UI changes keys and people. These live in files and need a redeploy:

| Change | Where |
|---|---|
| Tiers: their groups, limits, budgets and controls | `tiers` in `security.yaml` |
| Defaults for every key | `defaults` in `security.yaml` |
| DLP detectors, their actions and custom patterns | `dlp` in `security.yaml` |
| Keys defined in the file, and the shared `API_KEY` | `security.yaml`, environment |
| Model list, aliases and prices | `models.yaml` |
| Who counts as an admin or a user | `OIDC_ADMIN_*`, `OIDC_USER_*` |
| Switching an engine on or off for the whole gateway | `DLP_ENABLED`, `GUARDRAIL_ID`, `INSPECT_OUTPUT` |
| Allowing recording at all, and how long text is kept | `ACTIVITY_CONTENT`, `ACTIVITY_CONTENT_DAYS` |
| Which header names the end user | `AUDIT_USER_HEADER` |

## Things to know

- **History is limited.** The UI keeps hourly totals for `USAGE_RETENTION_DAYS` (30 by default) and the last `UI_EVENTS_MAX` events (10,000). Use Grafana for longer trends and your log system for audit.
- **Spend is an estimate** from the prices in `models.yaml`, for tokens only. The AWS bill is the authority.
- **Limits can be passed slightly.** Token limits and budgets are charged when a request finishes, so requests already in flight can take a key a little over.
- **Concurrency is per replica.** A limit of 4 concurrent requests allows 4 on each replica.
- **A group change takes effect at the person's next portal sign-in**, not immediately.
- **Sessions cannot be revoked one at a time.** An admin removed from the admin role keeps access until their session ends (8 hours by default). Changing `ADMIN_SESSION_SECRET` signs everyone out.
- **Without Redis** the UI shows only the replica that served the page since its last restart, and keys and people cannot be managed.
