// Mantle Gateway key portal: a signed-in user's own API keys and usage. Helpers and charts are in common.js.
"use strict";

const DAY_MS = 86400000;

function expiryCell(key) {
  if (!key.expires_at) return "Never";
  const days = Math.ceil((new Date(key.expires_at).getTime() - Date.now()) / DAY_MS);
  const date = new Date(key.expires_at).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" });
  if (days <= 0) return date;
  return [date, " ", h("span", { class: days <= 14 ? "pill warning" : "muted" }, days === 1 ? "1 day left" : `${days} days left`)];
}

const OUTCOMES = {
  request_completed: ["Completed", ""],
  inspection_flagged: ["Flagged", "warning"],
  rate_limited: ["Rate limited", "warning"],
  policy_denied: ["Not allowed", "serious"],
  inspection_blocked: ["Blocked", "critical"],
};

function requestTable(rows) {
  const detail = (e) => {
    const findings = (e.findings || []).map((f) => `${f.detector} (${f.action})`);
    return findings.length ? findings.join(", ") : e.event === "request_completed" && e.status < 400 ? "" : e.detail || "";
  };
  return table([
    { title: "Time", cls: "nowrap", cell: (e) => when(e.ts) },
    { title: "Result", cell: (e) => { const [label, kind] = OUTCOMES[e.event] || [e.event, ""]; return h("span", { class: "pill " + kind }, label); } },
    { title: "Key", cell: (e) => e.principal },
    { title: "Model", cls: "nowrap", cell: (e) => e.model || h("span", { class: "muted" }, "–") },
    { title: "Status", cls: "num", cell: (e) => e.status || "" },
    { title: "Tokens in / out", cls: "num", cell: (e) => `${compact(e.input_tokens)} / ${compact(e.output_tokens)}` },
    priced() ? { title: "Est. cost", cls: "num", cell: (e) => (e.cost != null ? money(e.cost) : "") } : null,
    { title: "Time taken", cls: "num", cell: (e) => (e.duration_ms != null ? `${full.format(e.duration_ms)} ms` : "") },
    { title: "Detail", cls: "detail", cell: detail },
    { title: "Request ID", cls: "nowrap", cell: (e) => h("span", { class: "mono muted", title: e.request_id }, (e.request_id || "").slice(0, 8)) },
  ], rows, "No recent requests.");
}

async function act(action) {
  try {
    await action();
    route();
  } catch (err) {
    alert(err.message);
  }
}

function howTo() {
  return h("p", { class: "muted" }, "Use it as the API key (Bearer token) with the gateway's OpenAI-compatible address, ",
    h("span", { class: "mono" }, `${location.origin}/v1`), ".");
}

async function issue(path, label) {
  try {
    const result = await api(path, { method: "POST" });
    showSecret(label, result.secret, howTo());
  } catch (err) {
    alert(err.message);
  }
}

function newKey() {
  const error = h("div", { class: "error", hidden: true, role: "alert" });
  const name = h("input", { name: "name", required: true, pattern: "[A-Za-z0-9][A-Za-z0-9._\\-]{0,31}", autocomplete: "off", placeholder: "laptop" });
  const submit = async (ev) => {
    ev.preventDefault();
    try {
      const result = await api("/keys", { method: "POST", body: { name: name.value.trim() } });
      dialog.close();
      showSecret(result.key.id, result.secret, howTo());
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
    }
  };
  dialog.onclose = null;
  dialog.replaceChildren(h("form", { onsubmit: submit },
    h("h2", null, "New API key"), error,
    h("label", { class: "field" }, h("span", null, "Name"), name,
      h("small", null, "What it is for, such as laptop or ci. Letters, digits and . _ - only.")),
    h("div", { class: "buttons" },
      h("button", { type: "button", onclick: () => dialog.close() }, "Cancel"),
      h("button", { class: "primary", type: "submit" }, "Create key"))));
  dialog.showModal();
}

function allowance(me) {
  const items = LIMITS.filter(([key]) => me.limits[key] != null).map(([key, label]) => [label, full.format(me.limits[key])]);
  if (me.budget) items.push([`Budget per month (${me.currency})`, budgetText(me.budget)]);
  if (me.max_tokens != null) items.push(["Max output tokens per request", full.format(me.max_tokens)]);
  if (me.models) items.push(["Models", me.models.join(", ")]);
  return h("section", { class: "card" },
    h("div", { class: "card-head" }, h("h2", null, "Your allowance"),
      h("span", { class: "hint" }, me.tier ? `Tier: ${me.tier}` : null)),
    items.length
      ? [h("div", { class: "facts" }, items.map(([label, value]) => h("div", null, h("span", null, label), value))),
        h("p", { class: "muted" }, "Shared by all of your keys: a second key does not raise the limits.")]
      : h("p", { class: "muted" }, "No limits are set for your account."));
}

async function route() {
  const id = ++state.renderId;
  hideTip();
  try {
    const me = state.me;
    const keyQuery = state.logKey ? `&key=${encodeURIComponent(state.logKey)}` : "";
    const [list, usage, recent] = await Promise.all([api("/keys"), api(`/usage?range=${state.range}`), api(`/events?limit=100${keyQuery}`)]);
    const used = Object.fromEntries(usage.keys.map((k) => [k.principal, k]));
    const canCreate = me.available && !me.blocked && list.keys.length < me.max_keys;
    const columns = [
      { title: "Key", cell: (k) => k.id },
      { title: "Status", cell: keyStatus },
      { title: "Created", cls: "nowrap", cell: (k) => (k.created_at ? new Date(k.created_at).toLocaleDateString(undefined, { year: "numeric", month: "short", day: "numeric" }) : "–") },
      { title: "Expires", cls: "nowrap", cell: expiryCell },
      { title: "Last used", cls: "nowrap", cell: (k) => ago(k.last_used) },
      { title: "Requests", cls: "num", cell: (k) => full.format((used[k.id] || {}).requests || 0) },
      { title: "Tokens", cls: "num", cell: (k) => compact(((used[k.id] || {}).input_tokens || 0) + ((used[k.id] || {}).output_tokens || 0)) },
      priced() ? { title: "Est. spend", cls: "num", cell: (k) => spend(used[k.id]) } : null,
      { title: "", cell: (k) => h("div", { class: "actions" },
        h("button", { class: "small", type: "button", title: "Issue a new secret; the current one stops working",
          onclick: () => confirm(`Rotate "${k.id}"? The current secret stops working and a new one is issued.`) && issue(`/keys/${encodeURIComponent(k.id)}/rotate`, k.id) }, "Rotate"),
        me.key_days > 0 ? h("button", { class: "small", type: "button", title: `Keep the same secret for another ${me.key_days} days`,
          onclick: () => act(() => api(`/keys/${encodeURIComponent(k.id)}/renew`, { method: "POST" })) }, "Renew") : null,
        h("button", { class: "small", type: "button",
          onclick: () => confirm(`Delete "${k.id}"? Anything using it will be refused. This cannot be undone.`)
            && act(() => api(`/keys/${encodeURIComponent(k.id)}`, { method: "DELETE" })) }, "Delete")) },
    ];
    const rules = [`You can have up to ${me.max_keys} keys.`,
      me.key_days > 0 ? `A key expires ${me.key_days} days after it is created, rotated or renewed.` : null,
      "Treat a key like a password: it is shown once and requests made with it are recorded against you."].filter(Boolean).join(" ");
    const content = [
      h("div", { class: "head" }, h("h1", null, "Your API keys"),
        h("button", { class: "primary", type: "button", disabled: !canCreate, onclick: newKey,
          title: canCreate ? null : list.keys.length >= me.max_keys ? "Delete a key first" : "Not available" }, "New key")),
      h("p", { class: "sub" }, rules),
      h("section", { class: "card" }, table(columns, list.keys, "You have no API keys yet. Create one to start using the gateway.")),
      allowance(me),
      h("div", { class: "head" }, h("h2", null, "Your usage"), rangeControl(route)),
      h("div", { class: "tiles" },
        tile("Requests", usage.totals.requests), tile("Input tokens", usage.totals.input_tokens),
        tile("Output tokens", usage.totals.output_tokens), spendTile(usage.totals), tile("Rate limited", usage.totals.rate_limited),
        tile("Blocked or denied", usage.totals.inspection_blocked + usage.totals.policy_denied),
        tile("Errors", usage.totals.errors, "other 4xx / 5xx")),
      h("div", { class: "grid" }, usageCharts(usage)),
      h("section", { class: "card" },
        h("div", { class: "card-head" }, h("h2", null, "Recent requests"),
          h("span", { class: "hint" }, "your last 100; prompts and responses are not recorded here"),
          h("select", { "aria-label": "Key", onchange: (ev) => { state.logKey = ev.target.value; route(); } },
            h("option", { value: "" }, "All keys"),
            list.keys.map((k) => h("option", { value: k.id, selected: k.id === state.logKey }, k.id))),
          h("button", { class: "ghost small", type: "button", onclick: route }, "Refresh")),
        requestTable(recent.events)),
    ];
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
  const banner = document.getElementById("banner");
  if (state.me.blocked) banner.textContent = "An administrator has blocked your access: your keys are refused and you cannot create new ones.";
  else if (!state.me.available) banner.textContent = "Key self-service is not available on this gateway (no key store is configured).";
  else if (state.me.recorded) banner.textContent = "Prompts and responses sent with your keys are being recorded and can be read by this gateway's administrators.";
  banner.hidden = !banner.textContent;
  route();
}

start();
