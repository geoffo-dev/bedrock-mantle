// Mantle Gateway admin UI. No dependencies and no build step. Every value that comes from the gateway is
// placed with textContent / attributes (never innerHTML), because key names, models and end users are
// supplied by clients.
"use strict";

const SVG = "http://www.w3.org/2000/svg";
const view = document.getElementById("view");
const tooltip = document.getElementById("tooltip");
const dialog = document.getElementById("dialog");
const state = { me: null, range: "24h", renderId: 0 };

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
};
const ENDPOINTS = ["chat", "embeddings", "messages", "responses", "models"];
const LIMITS = [
  ["requests_per_minute", "Requests / minute"],
  ["tokens_per_minute", "Tokens / minute"],
  ["tokens_per_day", "Tokens / day"],
  ["concurrent", "Concurrent requests"],
];

// ---------------------------------------------------------------- helpers
function h(tag, attrs, ...children) {
  const el = document.createElement(tag);
  for (const [key, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (key === "class") el.className = value;
    else if (key.startsWith("on")) el.addEventListener(key.slice(2), value);
    else if (key in el && key !== "list" && key !== "form") el[key] = value;
    else el.setAttribute(key, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child === null || child === undefined || child === false) continue;
    el.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return el;
}

function s(tag, attrs) {
  const el = document.createElementNS(SVG, tag);
  for (const [key, value] of Object.entries(attrs || {})) el.setAttribute(key, value);
  return el;
}

async function api(path, options = {}) {
  const headers = { accept: "application/json" };
  if (options.body !== undefined) headers["content-type"] = "application/json";
  if (options.method && options.method !== "GET" && state.me) headers["x-csrf-token"] = state.me.csrf;
  const resp = await fetch("/admin/api" + path, {
    method: options.method || "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    credentials: "same-origin",
  });
  if (resp.status === 401) {
    location.href = "/admin/login";
    return new Promise(() => {});
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error((data.error && data.error.message) || `Request failed (${resp.status})`);
  return data;
}

const full = new Intl.NumberFormat("en-US");
function compact(n) {
  n = Number(n) || 0;
  if (Math.abs(n) < 10000) return full.format(n);
  const units = [[1e9, "B"], [1e6, "M"], [1e3, "K"]];
  for (const [size, suffix] of units) {
    if (Math.abs(n) >= size) {
      const v = n / size;
      return (v >= 100 ? v.toFixed(0) : v.toFixed(1).replace(/\.0$/, "")) + suffix;
    }
  }
  return full.format(n);
}

function when(iso) {
  if (!iso) return "–";
  const d = new Date(iso);
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
}

function ago(iso) {
  if (!iso) return "Never";
  const secs = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (secs < 90) return "Just now";
  if (secs < 5400) return `${Math.round(secs / 60)} min ago`;
  if (secs < 129600) return `${Math.round(secs / 3600)} h ago`;
  return `${Math.round(secs / 86400)} d ago`;
}

const RANGE_TEXT = { "24h": "last 24 hours", "7d": "last 7 days", "30d": "last 30 days" };
const securityTotal = (row) => ["auth_failure", "policy_denied", "rate_limited", "inspection_blocked", "inspection_flagged"]
  .reduce((sum, key) => sum + (row[key] || 0), 0);

function showTip(x, y, title, rows) {
  tooltip.replaceChildren(h("b", null, title), ...rows.map(([label, value, cls]) =>
    h("div", { class: "kv" }, h("span", { class: cls || "" }, cls ? h("i") : null, label), h("span", null, value))));
  tooltip.hidden = false;
  const box = tooltip.getBoundingClientRect();
  const left = x + 14 + box.width > innerWidth ? x - box.width - 14 : x + 14;
  tooltip.style.left = `${Math.max(4, left)}px`;
  tooltip.style.top = `${Math.max(4, Math.min(y + 14, innerHeight - box.height - 4))}px`;
}
const hideTip = () => { tooltip.hidden = true; };

function pill(event) {
  const [label, kind] = EVENTS[event] || [event, ""];
  return h("span", { class: "pill " + kind }, label);
}

function rangeControl(onChange) {
  return h("div", { class: "segmented", role: "group", "aria-label": "Time range" },
    Object.keys(RANGE_TEXT).map((key) => h("button", {
      type: "button", "aria-pressed": String(state.range === key),
      onclick: () => { state.range = key; onChange(); },
    }, key === "24h" ? "24 hours" : key === "7d" ? "7 days" : "30 days")));
}

function tile(label, value, note) {
  return h("div", { class: "tile" }, h("div", { class: "label" }, label),
    h("div", { class: "value", title: full.format(value) }, compact(value)), note ? h("div", { class: "note" }, note) : null);
}

function table(columns, rows, emptyText) {
  if (!rows.length) return h("div", { class: "empty" }, emptyText || "Nothing to show yet.");
  return h("div", { class: "scroll" }, h("table", null,
    h("thead", null, h("tr", null, columns.map((c) => h("th", { class: c.cls || "" }, c.title)))),
    h("tbody", null, rows.map((row) => h("tr", null, columns.map((c) => h("td", { class: c.cls || "" }, c.cell(row))))))));
}

// A chart card with a "Show data" switch, so every chart also has a table view.
function card(title, hint, chart, dataTable) {
  const body = h("div", null, chart);
  let showing = false;
  const toggle = dataTable && h("button", { class: "ghost small", type: "button", onclick: () => {
    showing = !showing;
    toggle.textContent = showing ? "Show chart" : "Show data";
    body.replaceChildren(showing ? dataTable() : chart);
  } }, "Show data");
  return h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, title),
    hint ? h("span", { class: "hint" }, hint) : null, toggle), body);
}

// ---------------------------------------------------------------- charts
function niceMax(value) {
  if (value <= 0) return 4;
  const step = Math.pow(10, Math.floor(Math.log10(value / 4)));
  for (const m of [1, 2, 2.5, 5, 10]) if (step * m * 4 >= value) return step * m * 4;
  return step * 40;
}

function bucketLabel(iso, bucket, long) {
  const d = new Date(iso);
  if (bucket === "day") return d.toLocaleDateString(undefined, { month: "short", day: "numeric", timeZone: "UTC" });
  if (long) return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" });
  return d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

// series: [{name, cls, values}] sharing one y-axis; points: ISO bucket starts.
function lineChart(points, series, bucket) {
  const wrap = h("div");
  if (series.length > 1) wrap.append(h("div", { class: "legend" }, series.map((sr) => h("span", { class: sr.cls }, sr.name))));
  const svg = s("svg", { class: "chart", role: "img", "aria-label": series.map((sr) => sr.name).join(" and ") + " over time" });
  wrap.append(svg);
  const draw = () => {
    const width = Math.max(320, svg.clientWidth || 600), height = 220;
    const pad = { l: 44, r: 12, t: 8, b: 24 };
    const innerW = width - pad.l - pad.r, innerH = height - pad.t - pad.b;
    svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
    svg.replaceChildren();
    const top = niceMax(Math.max(0, ...series.flatMap((sr) => sr.values)));
    const x = (i) => pad.l + (points.length > 1 ? (i / (points.length - 1)) * innerW : innerW / 2);
    const y = (v) => pad.t + innerH - (v / top) * innerH;
    for (let i = 0; i <= 4; i++) {
      const value = (top / 4) * i;
      svg.append(s("line", { class: i ? "gridline" : "baseline", x1: pad.l, x2: width - pad.r, y1: y(value), y2: y(value) }));
      const label = s("text", { x: pad.l - 8, y: y(value) + 4, "text-anchor": "end" });
      label.textContent = compact(value);
      svg.append(label);
    }
    const every = Math.max(1, Math.ceil(points.length / Math.max(2, Math.floor(innerW / 90))));
    points.forEach((p, i) => {
      if (i % every) return;
      const anchor = i === 0 ? "start" : i >= points.length - every / 2 ? "end" : "middle";
      const label = s("text", { x: x(i), y: height - 6, "text-anchor": anchor });
      label.textContent = bucket === "hour" && points.length > 48 ? bucketLabel(p, "day") : bucketLabel(p, bucket);
      svg.append(label);
    });
    for (const sr of series) {
      const path = sr.values.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join("");
      if (series.length === 1 && points.length > 1) {
        svg.append(s("path", { class: `area ${sr.cls}`, d: `${path}L${x(points.length - 1)},${y(0)}L${x(0)},${y(0)}Z` }));
      }
      svg.append(s("path", { class: `line ${sr.cls}`, d: path }));
    }
    const cross = s("line", { class: "cross", y1: pad.t, y2: pad.t + innerH, visibility: "hidden" });
    const dots = series.map((sr) => s("circle", { class: `dot ${sr.cls}`, r: 5, visibility: "hidden" }));
    const hit = s("rect", { x: pad.l, y: pad.t, width: innerW, height: innerH, fill: "transparent" });
    svg.append(cross, ...dots, hit);
    const move = (ev) => {
      const box = svg.getBoundingClientRect();
      const px = ((ev.clientX - box.left) / box.width) * width;
      const i = Math.max(0, Math.min(points.length - 1, Math.round(((px - pad.l) / innerW) * (points.length - 1))));
      cross.setAttribute("x1", x(i)); cross.setAttribute("x2", x(i)); cross.setAttribute("visibility", "visible");
      dots.forEach((dot, k) => {
        dot.setAttribute("cx", x(i)); dot.setAttribute("cy", y(series[k].values[i])); dot.setAttribute("visibility", "visible");
      });
      showTip(ev.clientX, ev.clientY, bucketLabel(points[i], bucket, true),
        series.map((sr) => [sr.name, full.format(sr.values[i]), sr.cls]));
    };
    const leave = () => { cross.setAttribute("visibility", "hidden"); dots.forEach((d) => d.setAttribute("visibility", "hidden")); hideTip(); };
    hit.addEventListener("pointermove", move);
    hit.addEventListener("pointerleave", leave);
  };
  requestAnimationFrame(draw);
  new ResizeObserver(draw).observe(wrap);
  return wrap;
}

// rows: [{label, value, href, tip: [[label, value]]}], one measure, one hue.
function barList(rows, emptyText) {
  rows = rows.filter((r) => r.value > 0).slice(0, 8);
  if (!rows.length) return h("div", { class: "empty" }, emptyText);
  const max = Math.max(...rows.map((r) => r.value));
  return h("div", { class: "bars" }, rows.map((row) => {
    const bar = h("div", { class: "bar" });
    bar.style.width = `${Math.max(0.5, (row.value / max) * 100)}%`;
    const track = h("div", { class: "track" }, bar, h("span", { class: "num" }, compact(row.value)));
    const show = (ev) => showTip(ev.clientX, ev.clientY, row.label, row.tip);
    track.addEventListener("pointermove", show);
    track.addEventListener("pointerleave", hideTip);
    const name = row.href ? h("a", { class: "name", href: row.href, title: row.label }, row.label)
      : h("span", { class: "name", title: row.label }, row.label);
    return h("div", { class: "row" }, name, track);
  }));
}

const usageTip = (row) => [
  ["Requests", full.format(row.requests)], ["Input tokens", full.format(row.input_tokens)],
  ["Output tokens", full.format(row.output_tokens)], ["Errors", full.format(row.errors)],
  ["Security events", full.format(securityTotal(row))],
];

function usageCharts(data) {
  const points = data.series.map((p) => p.t);
  const seriesTable = () => table([
    { title: data.bucket === "day" ? "Day (UTC)" : "Hour", cell: (p) => bucketLabel(p.t, data.bucket, true), cls: "nowrap" },
    { title: "Requests", cls: "num", cell: (p) => full.format(p.requests) },
    { title: "Input tokens", cls: "num", cell: (p) => full.format(p.input_tokens) },
    { title: "Output tokens", cls: "num", cell: (p) => full.format(p.output_tokens) },
    { title: "Errors", cls: "num", cell: (p) => full.format(p.errors) },
    { title: "Security events", cls: "num", cell: (p) => full.format(securityTotal(p)) },
  ], data.series.slice().reverse());
  const per = data.bucket === "day" ? "per day (UTC); today is still filling" : "per hour; the latest hour is still filling";
  return [
    card("Requests", per, lineChart(points, [{ name: "Requests", cls: "s1", values: data.series.map((p) => p.requests) }], data.bucket), seriesTable),
    card("Tokens", per, lineChart(points, [
      { name: "Input tokens", cls: "s1", values: data.series.map((p) => p.input_tokens) },
      { name: "Output tokens", cls: "s2", values: data.series.map((p) => p.output_tokens) },
    ], data.bucket), seriesTable),
  ];
}

function tiles(totals) {
  const blocked = totals.inspection_blocked + totals.policy_denied + totals.auth_failure;
  return h("div", { class: "tiles" },
    tile("Requests", totals.requests),
    tile("Input tokens", totals.input_tokens),
    tile("Output tokens", totals.output_tokens),
    tile("Refused by a control", blocked, "blocked, denied or failed auth"),
    tile("Rate limited", totals.rate_limited),
    tile("Errors", totals.errors, "other 4xx / 5xx"));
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
    { title: "Errors", cls: "num", cell: (r) => full.format(r.errors) },
    { title: "Security events", cls: "num", cell: (r) => full.format(securityTotal(r)) },
  ], rows, "No requests in this period.");
}

function limitsText(limits) {
  const parts = LIMITS.filter(([key]) => limits && limits[key] != null)
    .map(([key, label]) => `${compact(limits[key])} ${label.toLowerCase()}`);
  return parts.length ? parts.join(", ") : "Defaults";
}

function keyStatus(key) {
  if (key.disabled) return h("span", { class: "pill serious" }, "Disabled");
  if (key.expired) return h("span", { class: "pill warning" }, "Expired");
  return h("span", { class: "pill good" }, "Active");
}

async function keys() {
  const [list, usage] = await Promise.all([api("/keys"), api(`/overview?range=${state.range}`)]);
  const used = Object.fromEntries(usage.keys.map((k) => [k.principal, k]));
  const columns = [
    { title: "Key", cell: (k) => h("a", { href: `#/keys/${encodeURIComponent(k.id)}` }, k.id) },
    { title: "Issued to", cell: (k) => k.owner || h("span", { class: "muted" }, k.note || "–") },
    { title: "Status", cell: keyStatus },
    { title: "Limits", cls: "detail", cell: (k) => (k.source === "env" ? "Defaults" : limitsText(k.limits)) },
    { title: "Last used", cls: "nowrap", cell: (k) => ago(k.last_used) },
    { title: "Requests", cls: "num", cell: (k) => full.format((used[k.id] || {}).requests || 0) },
    { title: "Tokens", cls: "num", cell: (k) => compact(((used[k.id] || {}).input_tokens || 0) + ((used[k.id] || {}).output_tokens || 0)) },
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

function showSecret(id, secret) {
  const input = h("input", { class: "mono", readOnly: true, value: secret, "aria-label": "API key" });
  const copy = h("button", { type: "button", onclick: async () => {
    try { await navigator.clipboard.writeText(secret); } catch { input.select(); document.execCommand("copy"); }
    copy.textContent = "Copied";
  } }, "Copy");
  dialog.replaceChildren(h("form", { method: "dialog" },
    h("h2", null, `API key for ${id}`),
    h("p", { class: "muted" }, "Copy it now. Only a hash is stored, so it cannot be shown again."),
    h("div", { class: "secret" }, input, copy),
    h("div", { class: "buttons" }, h("button", { class: "primary", type: "submit" }, "Done"))));
  dialog.onclose = route;
  dialog.showModal();
  input.select();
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
  const inspect = h("input", { type: "checkbox", checked: !(key && key.inspect === false) });
  const restrict = key && key.endpoints;
  const endpoints = ENDPOINTS.map((name) => h("input", { type: "checkbox", value: name, checked: !restrict || restrict.includes(name) }));
  const limits = Object.fromEntries(LIMITS.map(([name]) => [name, h("input", {
    type: "number", min: 1, placeholder: "Default", value: key && key.limits && key.limits[name] != null ? key.limits[name] : "",
  })]));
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
      inspect: inspect.checked,
      limits: Object.fromEntries(LIMITS.map(([name]) => [name, number(limits[name])])),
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
    h("div", { class: "cols" }, LIMITS.map(([name, label]) => field(label, limits[name]))),
    h("div", { class: "cols" },
      field("Max output tokens per request", maxTokens),
      field("Expires", expires, "End of this day, UTC. Empty means never.")),
    h("label", { class: "checks" }, h("label", null, inspect, "Apply content inspection to this key")),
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

function eventTable(rows, withKey) {
  return table([
    { title: "Time", cls: "nowrap", cell: (e) => when(e.ts) },
    { title: "Event", cell: (e) => pill(e.event) },
    withKey && { title: "Key", cell: (e) => (e.principal ? h("a", { href: `#/keys/${encodeURIComponent(e.principal)}` }, e.principal)
      : e.admin ? h("span", { title: "Signed-in admin" }, e.admin) : h("span", { class: "muted" }, "–")) },
    { title: "End user", cell: (e) => e.end_user || h("span", { class: "muted" }, "–") },
    { title: "Model", cls: "nowrap", cell: (e) => e.model || h("span", { class: "muted" }, "–") },
    { title: "Status", cls: "num", cell: (e) => e.status || "" },
    { title: "Tokens in / out", cls: "num", cell: (e) => (e.status ? `${compact(e.input_tokens)} / ${compact(e.output_tokens)}` : "") },
    { title: "Time taken", cls: "num", cell: (e) => (e.duration_ms != null ? `${full.format(e.duration_ms)} ms` : "") },
    { title: "Client", cls: "nowrap", cell: (e) => e.client_ip || "" },
    { title: "Detail", cls: "detail", cell: eventDetail },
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
    key.source !== "env" ? `Limits: ${limitsText(key.limits)}` : null,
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
          { title: "End user", cell: (u) => u.end_user },
          { title: "Requests", cls: "num", cell: (u) => full.format(u.requests) },
          { title: "Input tokens", cls: "num", cell: (u) => full.format(u.input_tokens) },
          { title: "Output tokens", cls: "num", cell: (u) => full.format(u.output_tokens) },
        ], data.users, "No end users recorded for this key."))),
    h("section", { class: "card" }, h("div", { class: "card-head" }, h("h2", null, "Recent activity"),
      h("a", { class: "hint", href: `#/activity?principal=${encodeURIComponent(id)}` }, "See all")), eventTable(recent.events, false)),
  ];
}

async function activity(params) {
  const filters = { principal: params.get("principal") || "", event: params.get("event") || "", q: params.get("q") || "" };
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
    h("p", { class: "sub" }, "Most recent requests and admin changes. Prompts and responses are never shown here."),
    h("div", { class: "filters" }, keySelect, eventSelect, search,
      h("button", { type: "button", onclick: () => { filters.q = search.value.trim(); apply(); } }, "Search"),
      h("button", { class: "ghost", type: "button", onclick: route }, "Refresh")),
    h("section", { class: "card" }, eventTable(data.events, true)),
  ];
}

// ---------------------------------------------------------------- routing
async function route() {
  const id = ++state.renderId;
  hideTip();
  const [path, query] = (location.hash.slice(1) || "/overview").split("?");
  const parts = path.split("/").filter(Boolean);
  const section = parts[0] || "overview";
  for (const link of document.querySelectorAll("#nav a")) {
    if (link.getAttribute("href") === `#/${section}`) link.setAttribute("aria-current", "page");
    else link.removeAttribute("aria-current");
  }
  try {
    let content;
    if (section === "keys" && parts[1]) content = await keyDetail(decodeURIComponent(parts[1]));
    else if (section === "keys") content = await keys();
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
  document.getElementById("signout").addEventListener("click", async () => {
    const result = await api("/logout", { method: "POST" });
    location.href = result.redirect;
  });
  if (!state.me.shared_store) {
    const banner = document.getElementById("banner");
    banner.textContent = "No REDIS_URL is configured: this shows only the traffic of the gateway replica that answered, since it last started.";
    banner.hidden = false;
  }
  addEventListener("hashchange", route);
  route();
}

start();
