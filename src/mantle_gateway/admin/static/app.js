// Mantle Gateway admin UI views. Helpers and charts are in common.js.
"use strict";

const EVENTS = {
  request_completed: ["Completed", ""],
  inspection_flagged: ["Flagged", "warning"],
  rate_limited: ["Rate limited", "warning"],
  policy_denied: ["Policy denied", "serious"],
  auth_failure: ["Auth failure", "critical"],
  inspection_blocked: ["Blocked", "critical"],
  admin_action: ["Admin change", ""],
  admin_login: ["Admin sign-in", ""],
  admin_denied: ["Admin refused", "critical"],
  portal_action: ["User key change", ""],
  portal_login: ["Portal sign-in", ""],
  portal_denied: ["Portal refused", "serious"],
};
const ENDPOINTS = ["chat", "embeddings", "messages", "responses", "models"];

function pill(event) {
  const [label, kind] = EVENTS[event] || [event, ""];
  return h("span", { class: "pill " + kind }, label);
}

// ---------------------------------------------------------------- views
async function overview() {
  const data = await api(`/overview?range=${state.range}`);
  const events = data.security_events.map((name) => ({
    label: (EVENTS[name] || [name])[0], value: data.totals[name], tip: [["Requests", full.format(data.totals[name])]],
  }));
  return [
    h("div", { class: "head" }, h("h1", null, "Overview"), rangeControl(route)),
    h("p", { class: "sub" }, `All API keys, ${RANGE_TEXT[state.range]}.`),
    tiles(data.totals),
    h("div", { class: "grid" }, usageCharts(data)),
    h("div", { class: "grid" },
      card("Top keys by tokens", "input + output", barList(data.keys.map((k) => ({
        label: k.principal === "-" ? "(unauthenticated)" : k.principal, value: k.input_tokens + k.output_tokens,
        href: k.principal === "-" ? null : `#/keys/${encodeURIComponent(k.principal)}`, tip: usageTip(k),
      })), "No token usage in this period."), () => keyUsageTable(data.keys)),
      card("Security events", "requests ended or flagged by a control", barList(events, "No security events in this period."),
        () => table([{ title: "Event", cell: (r) => r.label }, { title: "Requests", cls: "num", cell: (r) => full.format(r.value) }], events))),
    h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "Models")), modelTable(data.models)),
  ];
}

function keyUsageTable(rows) {
  return table([
    { title: "Key", cell: (r) => (r.principal === "-" ? "(unauthenticated)" : h("a", { href: `#/keys/${encodeURIComponent(r.principal)}` }, r.principal)) },
    { title: "Requests", cls: "num", cell: (r) => full.format(r.requests) },
    { title: "Input tokens", cls: "num", cell: (r) => full.format(r.input_tokens) },
    { title: "Output tokens", cls: "num", cell: (r) => full.format(r.output_tokens) },
    spendColumn(),
    { title: "Errors", cls: "num", cell: (r) => full.format(r.errors) },
    { title: "Security events", cls: "num", cell: (r) => full.format(securityTotal(r)) },
  ], rows);
}

function modelTable(rows) {
  return table([
    { title: "Model", cell: (r) => (r.model === "-" ? "(none)" : r.model) },
    { title: "Requests", cls: "num", cell: (r) => full.format(r.requests) },
    { title: "Input tokens", cls: "num", cell: (r) => full.format(r.input_tokens) },
    { title: "Output tokens", cls: "num", cell: (r) => full.format(r.output_tokens) },
    spendColumn(),
    { title: "Errors", cls: "num", cell: (r) => full.format(r.errors) },
    { title: "Security events", cls: "num", cell: (r) => full.format(securityTotal(r)) },
  ], rows, "No requests in this period.");
}

// Three selects (Inherit / On / Off), shared by the key form and the per-person form.
function controlInputs(policy) {
  const current = (policy && policy.controls) || {};
  const exempt = !!policy && policy.inspect === false;
  const available = state.me.controls || {};
  const selects = Object.fromEntries(CONTROLS.map(([name]) => {
    const value = exempt ? false : current[name];
    return [name, h("select", { name: `control_${name}` },
      h("option", { value: "", selected: value == null }, "Inherit"),
      h("option", { value: "on", selected: value === true }, "On"),
      h("option", { value: "off", selected: value === false }, "Off"))];
  }));
  const hint = (name) => (name === "output"
    ? (available.dlp || available.guardrail ? `Gateway default: ${available.output ? "on" : "off"}` : "Needs DLP or a guardrail on this gateway")
    : name === "record"
      ? (available.record ? `Off unless switched on. Text is kept ${state.me.content_days} days for admins to read under Activity.` : "Not enabled on this gateway (ACTIVITY_CONTENT): has no effect")
      : available[name] ? "Enabled on this gateway" : "Not enabled on this gateway: has no effect");
  return {
    value: () => Object.fromEntries(CONTROLS.map(([name]) => [name, selects[name].value === "" ? null : selects[name].value === "on"])),
    node: (text) => h("fieldset", { class: "controls" }, h("legend", null, "Content controls"),
      h("div", { class: "cols" }, CONTROLS.map(([name, label]) => h("label", { class: "field" }, h("span", null, label), selects[name], h("small", null, hint(name))))),
      text ? h("small", null, text) : null),
  };
}

function editPerson(person) {
  const own = person.policy || {};
  const base = person.effective || {};
  const error = h("div", { class: "error", role: "alert", hidden: true });
  const field = (label, control, hint) => h("label", { class: "field" }, h("span", null, label), control, hint ? h("small", null, hint) : null);
  const number = (input) => (input.value === "" ? null : Number(input.value));
  const inherited = (value) => (value != null ? `Now: ${full.format(value)}` : "Now: no limit");
  const limits = Object.fromEntries(LIMITS.map(([name]) => [name, h("input", {
    type: "number", min: 1, placeholder: "Inherit", value: own.limits && own.limits[name] != null ? own.limits[name] : "",
  })]));
  const budget = h("input", { type: "number", min: 0, step: "any", placeholder: "Inherit",
    value: own.limits && own.limits.budget_per_month != null ? own.limits.budget_per_month : "" });
  const maxTokens = h("input", { type: "number", min: 1, placeholder: "Inherit", value: own.max_tokens != null ? own.max_tokens : "" });
  const controls = controlInputs(own);
  const save = async (policy) => {
    try {
      await api("/users/policy", { method: "PUT", body: { user: person.user, policy } });
      dialog.close();
      route();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    }
  };
  const submit = (ev) => {
    ev.preventDefault();
    save({
      limits: { ...Object.fromEntries(LIMITS.map(([name]) => [name, number(limits[name])])), budget_per_month: number(budget) },
      max_tokens: number(maxTokens),
      controls: controls.value(),
    });
  };
  dialog.onclose = null;
  dialog.replaceChildren(h("form", { onsubmit: submit },
    h("h2", null, `Limits and controls for ${person.owner || person.user}`), error,
    h("p", { class: "muted" }, `Applies to all of this person's keys, over their tier${person.tier ? ` (${person.tier})` : ""} and the defaults. Leave a field empty to inherit.`),
    h("div", { class: "cols" }, LIMITS.map(([name, label]) => field(label, limits[name], inherited((base.limits || {})[name])))),
    h("div", { class: "cols" },
      field(`Budget / month (${state.me.currency})`, budget, (base.limits || {}).budget_per_month != null ? `Now: ${money(base.limits.budget_per_month)}` : "Now: no budget"),
      field("Max output tokens per request", maxTokens, inherited(base.max_tokens))),
    controls.node(),
    h("div", { class: "buttons" },
      person.policy ? h("button", { type: "button", class: "ghost", onclick: () => confirm("Remove this person's overrides? Their tier and the defaults apply again.") && save(null) }, "Clear overrides") : null,
      h("button", { type: "button", onclick: () => dialog.close() }, "Cancel"),
      h("button", { class: "primary", type: "submit" }, "Save"))));
  dialog.showModal();
}

async function keys() {
  const [list, usage] = await Promise.all([api("/keys"), api(`/overview?range=${state.range}`)]);
  const used = Object.fromEntries(usage.keys.map((k) => [k.principal, k]));
  state.tiers = list.tiers || [];
  const columns = [
    { title: "Key", cell: (k) => h("a", { href: `#/keys/${encodeURIComponent(k.id)}` }, k.id) },
    { title: "Issued to", cell: (k) => [k.owner || h("span", { class: "muted" }, k.note || "–"),
      k.user ? h("span", { class: "tag", title: "Created by this person in the key portal" }, "self-service") : null] },
    { title: "Status", cell: (k) => [keyStatus(k), k.recording ? recordingTag() : null] },
    { title: "Limits", cls: "detail", cell: (k) => (k.source === "env" ? "Defaults" : k.tier ? `Tier: ${k.tier}` : limitsText(k.limits)) },
    { title: "Last used", cls: "nowrap", cell: (k) => ago(k.last_used) },
    { title: "Requests", cls: "num", cell: (k) => full.format((used[k.id] || {}).requests || 0) },
    { title: "Tokens", cls: "num", cell: (k) => compact(((used[k.id] || {}).input_tokens || 0) + ((used[k.id] || {}).output_tokens || 0)) },
    priced() ? { title: "Est. spend", cls: "num", cell: (k) => spend(used[k.id]) } : null,
    { title: "", cell: (k) => (k.source !== "managed"
      ? h("span", { class: "tag", title: "Defined in the gateway's configuration; change it there." }, k.source === "env" ? "API_KEY" : "security.yaml")
      : h("div", { class: "actions" },
        h("button", { class: "small", type: "button", onclick: () => keyForm(k) }, "Edit"),
        h("button", { class: "small", type: "button", onclick: () => setDisabled(k, !k.disabled) }, k.disabled ? "Enable" : "Disable"),
        h("button", { class: "small", type: "button", onclick: () => rotate(k) }, "Rotate"),
        h("button", { class: "small", type: "button", onclick: () => remove(k) }, "Delete"))) },
  ];
  return [
    h("div", { class: "head" }, h("h1", null, "API keys"), rangeControl(route),
      list.manageable ? h("button", { class: "primary", type: "button", onclick: () => keyForm(null) }, "New key") : null),
    h("p", { class: "sub" }, list.manageable
      ? `Usage shown for the ${RANGE_TEXT[state.range]}. Changes reach every gateway replica within a few seconds.`
      : "Read-only: creating and changing keys here needs REDIS_URL to be configured on the gateway."),
    h("section", { class: "card" }, table(columns, list.keys, "No API keys yet.")),
  ];
}

async function mutate(action) {
  try {
    await action();
    route();
  } catch (err) {
    alert(err.message);
  }
}
const setDisabled = (key, disabled) => mutate(() => api(`/keys/${encodeURIComponent(key.id)}`, { method: "PATCH", body: { disabled } }));
const remove = (key) => confirm(`Delete key "${key.id}"? Clients using it will be refused. This cannot be undone.`)
  && mutate(() => api(`/keys/${encodeURIComponent(key.id)}`, { method: "DELETE" }));
async function rotate(key) {
  if (!confirm(`Rotate "${key.id}"? The current secret stops working and a new one is issued.`)) return;
  try {
    const result = await api(`/keys/${encodeURIComponent(key.id)}/rotate`, { method: "POST" });
    showSecret(result.key.id, result.secret);
  } catch (err) {
    alert(err.message);
  }
}

function keyForm(key) {
  const error = h("div", { class: "error", hidden: true, role: "alert" });
  const field = (label, control, hint) => h("label", { class: "field" }, h("span", null, label), control, hint ? h("small", null, hint) : null);
  const id = h("input", { name: "id", required: true, pattern: "[A-Za-z0-9][A-Za-z0-9._@\\-]{0,63}", value: key ? key.id : "", disabled: !!key, autocomplete: "off" });
  const owner = h("input", { name: "owner", value: (key && key.owner) || "", autocomplete: "off" });
  const note = h("input", { name: "note", value: (key && key.note) || "", autocomplete: "off" });
  const models = h("input", { name: "models", value: key && key.models ? key.models.join(", ") : "", autocomplete: "off" });
  const maxTokens = h("input", { name: "max_tokens", type: "number", min: 1, value: key && key.max_tokens != null ? key.max_tokens : "" });
  const expires = h("input", { name: "expires_at", type: "date", value: key && key.expires_at ? key.expires_at.slice(0, 10) : "" });
  const controls = controlInputs(key);
  const restrict = key && key.endpoints;
  const endpoints = ENDPOINTS.map((name) => h("input", { type: "checkbox", value: name, checked: !restrict || restrict.includes(name) }));
  const limits = Object.fromEntries(LIMITS.map(([name]) => [name, h("input", {
    type: "number", min: 1, placeholder: "Default", value: key && key.limits && key.limits[name] != null ? key.limits[name] : "",
  })]));
  const budget = h("input", {
    name: "budget_per_month", type: "number", min: 0, step: "any", placeholder: "Default",
    value: key && key.limits && key.limits.budget_per_month != null ? key.limits.budget_per_month : "",
  });
  const tier = h("select", { name: "tier" }, h("option", { value: "" }, "None"),
    (state.tiers || []).map((t) => h("option", { value: t.name, selected: !!key && key.tier === t.name }, t.name)));
  const number = (input) => (input.value === "" ? null : Number(input.value));
  const submit = async (ev) => {
    ev.preventDefault();
    const chosen = endpoints.filter((c) => c.checked).map((c) => c.value);
    const patterns = models.value.split(",").map((m) => m.trim()).filter(Boolean);
    const body = {
      owner: owner.value.trim() || null,
      note: note.value.trim() || null,
      models: patterns.length ? patterns : null,
      endpoints: chosen.length === ENDPOINTS.length ? null : chosen,
      max_tokens: number(maxTokens),
      expires_at: expires.value ? `${expires.value}T23:59:59Z` : null,
      inspect: null, // the older all-or-nothing switch is folded into the three controls
      controls: controls.value(),
      tier: tier.value || null,
      limits: { ...Object.fromEntries(LIMITS.map(([name]) => [name, number(limits[name])])), budget_per_month: number(budget) },
    };
    try {
      if (key) {
        await api(`/keys/${encodeURIComponent(key.id)}`, { method: "PATCH", body });
        dialog.onclose = null;
        dialog.close();
        route();
      } else {
        const result = await api("/keys", { method: "POST", body: { ...body, id: id.value.trim() } });
        dialog.close();
        showSecret(result.key.id, result.secret);
      }
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    }
  };
  dialog.onclose = null;
  dialog.replaceChildren(h("form", { onsubmit: submit },
    h("h2", null, key ? `Edit ${key.id}` : "New API key"), error,
    h("div", { class: "cols" },
      field("Key name", id, key ? null : "Shown in logs and reports. Cannot be changed later."),
      field("Issued to", owner, "Person or team")),
    field("Note", note),
    field("Allowed models", models, "Comma-separated patterns such as claude-*. Empty allows every model the gateway serves."),
    h("div", { class: "field" }, h("span", null, "Allowed endpoints"),
      h("div", { class: "checks" }, endpoints.map((c) => h("label", null, c, c.value)))),
    (state.tiers || []).length ? field("Tier", tier, "Limits and policy come from the tier; anything set below overrides it for this key.") : null,
    h("div", { class: "cols" }, LIMITS.map(([name, label]) => field(label, limits[name]))),
    field(`Budget / month (${state.me.currency})`, budget, state.me.priced
      ? "Estimated spend allowed per calendar month (UTC). Requests are refused with 429 once it is reached."
      : "Has no effect until models.yaml gives the models a price."),
    h("div", { class: "cols" },
      field("Max output tokens per request", maxTokens),
      field("Expires", expires, "End of this day, UTC. Empty means never.")),
    controls.node("Leave a control on Inherit to follow the key's tier and the gateway defaults."),
    h("div", { class: "buttons" },
      h("button", { type: "button", onclick: () => dialog.close() }, "Cancel"),
      h("button", { class: "primary", type: "submit" }, key ? "Save" : "Create key"))));
  dialog.showModal();
}

function eventDetail(e) {
  const parts = [];
  if (e.action) parts.push(`${e.action}${e.key_id ? ` ${e.key_id}` : ""}`);
  const findings = (e.findings || []).map((f) => `${f.engine}: ${f.detector} (${f.action}, ${f.where})`);
  if (findings.length) parts.push(...findings);
  else if (e.detail) parts.push(e.detail);
  if (e.error) parts.push(e.error);
  return parts.join(" · ");
}

const recordingTag = () => h("span", { class: "tag rec", title: "Prompts and responses sent with this key are being recorded" }, "recording");
const endUserLink = (name) => h("a", { href: `#/end-users/${encodeURIComponent(name)}`, title: "Show this end user" }, name);

async function showContent(e) {
  const body = h("div", { class: "content" }, h("p", { class: "muted" }, "Loading…"));
  dialog.onclose = null;
  dialog.replaceChildren(h("form", { method: "dialog" },
    h("h2", null, "Recorded request"),
    h("p", { class: "muted" }, [when(e.ts), e.principal, e.end_user, e.model, e.request_id].filter(Boolean).join(" · ")),
    body,
    h("div", { class: "buttons" }, h("button", { class: "primary", type: "submit" }, "Close"))));
  dialog.showModal();
  try {
    const data = await api(`/events/${encodeURIComponent(e.request_id)}/content`);
    const block = (title, text) => h("section", null, h("h3", null, title),
      text != null ? h("pre", { tabindex: 0 }, text) : h("p", { class: "muted" }, "Nothing recorded."));
    body.replaceChildren(block("Prompt", data.request), block("Response", data.response),
      h("small", { class: "muted" }, `Text only: the part of the request the gateway inspects, with secrets it detects masked, cut off after a size limit. Kept ${data.days} days. Opening this was written to the audit log.`));
  } catch (err) {
    body.replaceChildren(h("div", { class: "error", role: "alert" }, err.message));
  }
}

function eventTable(rows, withKey) {
  return table([
    { title: "Time", cls: "nowrap", cell: (e) => when(e.ts) },
    { title: "Event", cell: (e) => pill(e.event) },
    withKey && { title: "Key", cell: (e) => (e.principal ? h("a", { href: `#/keys/${encodeURIComponent(e.principal)}` }, e.principal)
      : e.admin ? h("span", { title: "Signed-in admin" }, e.admin)
        : e.user ? h("span", { title: "Signed-in user" }, e.user) : h("span", { class: "muted" }, "–")) },
    { title: "End user", cell: (e) => (e.end_user ? endUserLink(e.end_user) : h("span", { class: "muted" }, "–")) },
    { title: "Model", cls: "nowrap", cell: (e) => e.model || h("span", { class: "muted" }, "–") },
    { title: "Status", cls: "num", cell: (e) => e.status || "" },
    // Cost shares the tokens column: a column of its own pushes Detail off the screen.
    { title: priced() ? "Tokens in / out · est. cost" : "Tokens in / out", cls: "num nowrap", cell: (e) => (e.status
      ? `${compact(e.input_tokens)} / ${compact(e.output_tokens)}${e.cost != null ? ` · ${money(e.cost)}` : ""}` : "") },
    // Detail comes before the two least-used columns, which are the ones a narrow window scrolls away.
    { title: "Detail", cls: "detail", cell: (e) => [eventDetail(e), e.has_content
      ? h("button", { class: "small view", type: "button", title: "Read the recorded prompt and response", onclick: () => showContent(e) }, "View text") : null] },
    { title: "Time taken", cls: "num nowrap", cell: (e) => (e.duration_ms != null ? `${full.format(e.duration_ms)} ms` : "") },
    { title: "Client", cls: "nowrap", cell: (e) => e.client_ip || "" },
  ].filter(Boolean), rows, "No matching events.");
}

async function keyDetail(id) {
  const [list, data, recent] = await Promise.all([
    api("/keys"), api(`/overview?range=${state.range}&principal=${encodeURIComponent(id)}`),
    api(`/events?limit=50&principal=${encodeURIComponent(id)}`),
  ]);
  const key = list.keys.find((k) => k.id === id);
  const facts = key ? [
    key.owner && `Issued to ${key.owner}`, key.source === "managed" ? "Managed here" : "Defined in configuration",
    key.models ? `Models: ${key.models.join(", ")}` : "All models",
    key.endpoints ? `Endpoints: ${key.endpoints.join(", ")}` : null,
    key.user ? "Self-service key" : null, key.tier ? `Tier: ${key.tier}` : null,
    key.recording ? "Prompts and responses are being recorded" : null,
    key.source !== "env" ? `Limits: ${limitsText(key.limits)}` : null,
    controlsText(key) ? `Controls: ${controlsText(key)}` : null,
    data.budget ? `Budget: ${budgetText(data.budget)}${data.budget.shared ? " (across all of this person's keys)" : ""}` : null,
    key.expires_at ? `Expires ${when(key.expires_at)}` : null, `Last used: ${ago(key.last_used).toLowerCase()}`,
  ].filter(Boolean).join(" · ") : "This key no longer exists; its history is kept until it ages out.";
  return [
    h("div", { class: "head" }, h("h1", null, h("a", { href: "#/keys", class: "muted" }, "API keys"), " / ", id, " ", key ? keyStatus(key) : null),
      rangeControl(route)),
    h("p", { class: "sub" }, facts),
    tiles(data.totals),
    h("div", { class: "grid" }, usageCharts(data)),
    h("div", { class: "grid" },
      card("Tokens by model", "input + output", barList(data.models.map((m) => ({
        label: m.model === "-" ? "(none)" : m.model, value: m.input_tokens + m.output_tokens, tip: usageTip(m),
      })), "No token usage in this period."), () => modelTable(data.models)),
      h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "End users"),
        h("span", { class: "hint" }, state.me.end_users ? "as reported by the client" : "set AUDIT_USER_HEADER to record them")),
        table([
          { title: "End user", cell: (u) => endUserLink(u.end_user) },
          { title: "Requests", cls: "num", cell: (u) => full.format(u.requests) },
          { title: "Input tokens", cls: "num", cell: (u) => full.format(u.input_tokens) },
          { title: "Output tokens", cls: "num", cell: (u) => full.format(u.output_tokens) },
          spendColumn(),
        ], data.users, "No end users recorded for this key."))),
    h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "Recent activity"),
      h("a", { class: "hint", href: `#/activity?principal=${encodeURIComponent(id)}` }, "See all")), eventTable(recent.events, false)),
  ];
}

async function endUsers() {
  const data = await api(`/end-users?range=${state.range}`);
  const refused = (u) => u.inspection_blocked + u.policy_denied;
  return [
    h("div", { class: "head" }, h("h1", null, "End users"), rangeControl(route)),
    h("p", { class: "sub" }, `People using the gateway through a shared application key, as named by the application, for the ${RANGE_TEXT[state.range]}. The name is whatever the application sends: it identifies, it does not authenticate.`),
    h("section", { class: "card" }, table([
      { title: "End user", cell: (u) => endUserLink(u.end_user) },
      { title: "Through", cls: "detail", cell: (u) => u.keys.flatMap((k, i) => [i ? ", " : null, h("a", { href: `#/keys/${encodeURIComponent(k)}` }, k)]) },
      { title: "Requests", cls: "num", cell: (u) => full.format(u.requests) },
      { title: "Input tokens", cls: "num", cell: (u) => full.format(u.input_tokens) },
      { title: "Output tokens", cls: "num", cell: (u) => full.format(u.output_tokens) },
      spendColumn(),
      { title: "Blocked or denied", cls: "num", cell: (u) => full.format(refused(u)) },
      { title: "Rate limited", cls: "num", cell: (u) => full.format(u.rate_limited) },
      { title: "Errors", cls: "num", cell: (u) => full.format(u.errors) },
    ], data.users, state.me.end_users ? "No end users seen in this period." : "Set AUDIT_USER_HEADER to the header your application sends, to record end users.")),
  ];
}

async function endUserDetail(name) {
  const [data, recent] = await Promise.all([
    api(`/overview?range=${state.range}&end_user=${encodeURIComponent(name)}`),
    api(`/events?limit=50&end_user=${encodeURIComponent(name)}`),
  ]);
  return [
    h("div", { class: "head" }, h("h1", null, h("a", { href: "#/end-users", class: "muted" }, "End users"), " / ", name), rangeControl(route)),
    h("p", { class: "sub" }, "Usage reported under this name, across every application key it came through."),
    tiles(data.totals),
    h("div", { class: "grid" }, usageCharts(data)),
    h("div", { class: "grid" },
      card("Tokens by model", "input + output", barList(data.models.map((m) => ({
        label: m.model === "-" ? "(none)" : m.model, value: m.input_tokens + m.output_tokens, tip: usageTip(m),
      })), "No token usage in this period."), () => modelTable(data.models)),
      h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "Application keys"), h("span", { class: "hint" }, "where the requests came from")),
        table([
          { title: "Key", cell: (k) => h("a", { href: `#/keys/${encodeURIComponent(k.principal)}` }, k.principal) },
          { title: "Requests", cls: "num", cell: (k) => full.format(k.requests) },
          { title: "Input tokens", cls: "num", cell: (k) => full.format(k.input_tokens) },
          { title: "Output tokens", cls: "num", cell: (k) => full.format(k.output_tokens) },
          spendColumn(),
        ], data.keys, "No requests in this period."))),
    h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "Recent activity"),
      h("a", { class: "hint", href: `#/activity?end_user=${encodeURIComponent(name)}` }, "See all")), eventTable(recent.events, true)),
  ];
}

async function activity(params) {
  const filters = { principal: params.get("principal") || "", event: params.get("event") || "", q: params.get("q") || "", end_user: params.get("end_user") || "" };
  const query = new URLSearchParams({ limit: "300" });
  for (const [key, value] of Object.entries(filters)) if (value) query.set(key, value);
  const [list, data] = await Promise.all([api("/keys"), api(`/events?${query}`)]);
  const apply = () => {
    const next = new URLSearchParams();
    for (const [key, value] of Object.entries(filters)) if (value) next.set(key, value);
    const target = `#/activity${next.size ? `?${next}` : ""}`;
    if (location.hash === target) route(); else location.hash = target;
  };
  const keySelect = h("select", { "aria-label": "Key", onchange: (ev) => { filters.principal = ev.target.value; apply(); } },
    h("option", { value: "" }, "All keys"),
    [...new Set([...list.keys.map((k) => k.id), filters.principal].filter(Boolean))].map((id) => h("option", { value: id, selected: id === filters.principal }, id)));
  const eventSelect = h("select", { "aria-label": "Event", onchange: (ev) => { filters.event = ev.target.value; apply(); } },
    h("option", { value: "" }, "All events"),
    Object.entries(EVENTS).map(([name, [label]]) => h("option", { value: name, selected: name === filters.event }, label)));
  const search = h("input", { type: "search", placeholder: "Search model, end user, client address, request ID…", value: filters.q, "aria-label": "Search",
    onkeydown: (ev) => { if (ev.key === "Enter") { filters.q = ev.target.value.trim(); apply(); } } });
  return [
    h("div", { class: "head" }, h("h1", null, "Activity")),
    h("p", { class: "sub" }, state.me.controls.record
      ? "Most recent requests and admin changes. Prompt and response text is kept only for keys with recording switched on; open it with View text."
      : "Most recent requests and admin changes. Prompt and response text is not recorded on this gateway."),
    filters.end_user ? h("p", { class: "sub" }, "End user: ", h("strong", null, filters.end_user), " ",
      h("button", { class: "small", type: "button", onclick: () => { filters.end_user = ""; apply(); } }, "Clear")) : null,
    h("div", { class: "filters" }, keySelect, eventSelect, search,
      h("button", { type: "button", onclick: () => { filters.q = search.value.trim(); apply(); } }, "Search"),
      h("button", { class: "ghost", type: "button", onclick: route }, "Refresh")),
    h("section", { class: "card" }, eventTable(data.events, true)),
  ];
}

async function people() {
  const data = await api(`/users?range=${state.range}`);
  const block = (p, blocked) => {
    const name = p.owner || p.user;
    const ask = blocked ? `Block ${name}? All their keys stop working and they cannot create new ones.` : `Unblock ${name}?`;
    return confirm(ask) && mutate(() => api("/users/block", { method: "POST", body: { user: p.user, blocked } }));
  };
  const columns = [
    { title: "Person", cell: (p) => (p.owner ? h("a", { href: `#/activity?q=${encodeURIComponent(p.owner)}`, title: "Show their activity" }, p.owner) : p.user) },
    { title: "Status", cell: (p) => (p.blocked ? h("span", { class: "pill serious", title: `Blocked by ${p.blocked.by || "an admin"}` }, "Blocked") : h("span", { class: "pill good" }, "Active")) },
    { title: "Tier and own settings", cls: "own", cell: (p) => [
      h("div", null, p.tier || h("span", { class: "muted" }, "Defaults")),
      p.policy ? h("small", { class: "muted" }, "Own: ", [limitsText(p.policy.limits) === "Defaults" ? null : limitsText(p.policy.limits),
        p.policy.max_tokens != null ? `${compact(p.policy.max_tokens)} max output tokens` : null, controlsText(p.policy)].filter(Boolean).join(", ")) : null] },
    { title: "Keys", cls: "detail", cell: (p) => p.keys.flatMap((k, i) => [i ? ", " : null, h("a", { href: `#/keys/${encodeURIComponent(k.id)}` }, k.id), k.recording ? recordingTag() : null]) },
    { title: "Last used", cls: "nowrap", cell: (p) => ago(p.last_used) },
    { title: "Requests", cls: "num", cell: (p) => full.format(p.requests) },
    { title: "Tokens", cls: "num", cell: (p) => compact(p.input_tokens + p.output_tokens) },
    spendColumn(),
    priced() ? { title: "Budget this month", cls: "nowrap", cell: (p) => (p.budget ? budgetCell(p.budget) : h("span", { class: "muted" }, "None")) } : null,
    { title: "Rate limited", cls: "num", cell: (p) => full.format(p.rate_limited) },
    { title: "", cell: (p) => (data.manageable ? h("div", { class: "actions" },
      h("button", { class: "small", type: "button", title: "Give this person their own limits or content controls", onclick: () => editPerson(p) }, "Edit"),
      h("button", { class: "small", type: "button", onclick: () => block(p, !p.blocked) }, p.blocked ? "Unblock" : "Block")) : null) },
  ];
  return [
    h("div", { class: "head" }, h("h1", null, "People"), rangeControl(route)),
    h("p", { class: "sub" }, `Everyone who has created their own keys in the portal, with their usage across those keys for the ${RANGE_TEXT[state.range]}. Limits are counted per person.`),
    h("section", { class: "card" }, table(columns, data.users, "Nobody has created a self-service key yet.")),
  ];
}

// ---------------------------------------------------------------- routing
async function route() {
  const id = ++state.renderId;
  hideTip();
  const [path, query] = (location.hash.slice(1) || "/overview").split("?");
  const parts = path.split("/").filter(Boolean);
  const section = parts[0] || "overview";
  view.classList.toggle("wide", ["activity", "people", "end-users"].includes(section)); // the widest tables
  for (const link of document.querySelectorAll("#nav a")) {
    if (link.getAttribute("href") === `#/${section}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  try {
    let content;
    if (section === "keys" && parts[1]) content = await keyDetail(decodeURIComponent(parts[1]));
    else if (section === "keys") content = await keys();
    else if (section === "people") content = await people();
    else if (section === "end-users" && parts[1]) content = await endUserDetail(decodeURIComponent(parts[1]));
    else if (section === "end-users") content = await endUsers();
    else if (section === "activity") content = await activity(new URLSearchParams(query || ""));
    else content = await overview();
    if (id === state.renderId) view.replaceChildren(...content);
  } catch (err) {
    if (id === state.renderId) view.replaceChildren(h("div", { class: "error", role: "alert" }, err.message));
  }
}

async function start() {
  state.me = await api("/me");
  document.getElementById("who").textContent = state.me.email || state.me.name;
  document.getElementById("version").textContent = `v${state.me.version}`;
  document.getElementById("signout").addEventListener("click", async () => {
    const result = await api("/logout", { method: "POST" });
    location.href = result.redirect;
  });
  document.getElementById("nav-people").hidden = !state.me.self_service;
  document.getElementById("nav-end-users").hidden = !state.me.end_users;
  if (!state.me.shared_store) {
    const banner = document.getElementById("banner");
    banner.textContent = "No REDIS_URL is configured: this shows only the traffic of the gateway replica that answered, since it last started.";
    banner.hidden = false;
  }
  addEventListener("hashchange", route);
  route();
}

start();
