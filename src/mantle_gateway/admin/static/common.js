// Shared by the admin UI and the key portal. No dependencies and no build step. Every value that comes
// from the gateway is placed with textContent / attributes (never innerHTML), because key names, models
// and end users are supplied by clients. Each page defines route() to redraw itself.
"use strict";

const BASE = document.body.dataset.base;
const SVG = "http://www.w3.org/2000/svg";
const view = document.getElementById("view");
const tooltip = document.getElementById("tooltip");
const dialog = document.getElementById("dialog");
const state = { me: null, range: "24h", renderId: 0 };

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
  const resp = await fetch(BASE + "/api" + path, {
    method: options.method || "GET",
    headers,
    body: options.body !== undefined ? JSON.stringify(options.body) : undefined,
    credentials: "same-origin",
  });
  if (resp.status === 401) {
    location.href = BASE + "/login";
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

// Spend is an estimate from the prices in models.yaml, held in millionths of the configured currency.
const priced = () => !!(state.me && state.me.priced);
function money(amount) {
  amount = Number(amount) || 0;
  const digits = amount !== 0 && Math.abs(amount) < 0.01 ? 4 : 2; // show something for a single small request
  const currency = (state.me && state.me.currency) || "USD";
  try {
    return new Intl.NumberFormat("en-US", { style: "currency", currency, minimumFractionDigits: 2, maximumFractionDigits: digits }).format(amount);
  } catch (err) { // not an ISO currency code: show it as a plain label
    return `${amount.toFixed(digits)} ${currency}`;
  }
}
const spend = (row) => money(((row && row.cost_micros) || 0) / 1e6);
const spendColumn = () => (priced() ? { title: "Est. spend", cls: "num", cell: spend } : null);
const budgetText = (b) => `${money(b.spent)} of ${money(b.limit)} used this month`;
const budgetCell = (b) => h("span", { title: budgetText(b) }, `${money(b.spent)} / ${money(b.limit)}`);

function spendTile(totals) {
  if (!priced()) return null;
  return h("div", { class: "tile" }, h("div", { class: "label" }, "Estimated spend"),
    h("div", { class: "value" }, spend(totals)), h("div", { class: "note" }, "from the prices in models.yaml"));
}

function table(columns, rows, emptyText) {
  if (!rows.length) return h("div", { class: "empty" }, emptyText || "Nothing to show yet.");
  columns = columns.filter(Boolean);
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
  ["Output tokens", full.format(row.output_tokens)], priced() ? ["Est. spend", spend(row)] : null,
  ["Errors", full.format(row.errors)], ["Security events", full.format(securityTotal(row))],
].filter(Boolean);

function usageCharts(data) {
  const points = data.series.map((p) => p.t);
  const seriesTable = () => table([
    { title: data.bucket === "day" ? "Day (UTC)" : "Hour", cell: (p) => bucketLabel(p.t, data.bucket, true), cls: "nowrap" },
    { title: "Requests", cls: "num", cell: (p) => full.format(p.requests) },
    { title: "Input tokens", cls: "num", cell: (p) => full.format(p.input_tokens) },
    { title: "Output tokens", cls: "num", cell: (p) => full.format(p.output_tokens) },
    spendColumn(),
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
    spendTile(totals),
    tile("Refused by a control", blocked, "blocked, denied or failed auth"),
    tile("Rate limited", totals.rate_limited),
    tile("Errors", totals.errors, "other 4xx / 5xx"));
}

function limitsText(limits) {
  const parts = LIMITS.filter(([key]) => limits && limits[key] != null)
    .map(([key, label]) => `${compact(limits[key])} ${label.toLowerCase()}`);
  if (limits && limits.budget_per_month != null) parts.push(`${money(limits.budget_per_month)} / month`);
  return parts.length ? parts.join(", ") : "Defaults";
}

// Content controls: each can be left to inherit, or switched on or off for a key, a person or a tier.
const CONTROLS = [
  ["dlp", "Secret and card scanning (DLP)"],
  ["guardrail", "Bedrock guardrail"],
  ["output", "Inspect model output"],
  ["record", "Record prompts and responses"],
];
function controlsText(policy) {
  if (policy && policy.inspect === false) return "all inspection off";
  const set = (policy && policy.controls) || {};
  return CONTROLS.filter(([key]) => set[key] != null)
    .map(([key, label]) => `${label.replace(/ \(.*/, "").toLowerCase()} ${set[key] ? "on" : "off"}`).join(", ");
}

function keyStatus(key) {
  if (key.disabled) return h("span", { class: "pill serious" }, "Disabled");
  if (key.expired) return h("span", { class: "pill warning" }, "Expired");
  return h("span", { class: "pill good" }, "Active");
}

function showSecret(id, secret, extra) {
  const input = h("input", { class: "mono", readOnly: true, value: secret, "aria-label": "API key" });
  const copy = h("button", { type: "button", onclick: async () => {
    try { await navigator.clipboard.writeText(secret); } catch { input.select(); document.execCommand("copy"); }
    copy.textContent = "Copied";
  } }, "Copy");
  dialog.replaceChildren(h("form", { method: "dialog" },
    h("h2", null, `API key for ${id}`),
    h("p", { class: "muted" }, "Copy it now. Only a hash is stored, so it cannot be shown again."),
    h("div", { class: "secret" }, input, copy), extra || null,
    h("div", { class: "buttons" }, h("button", { class: "primary", type: "submit" }, "Done"))));
  dialog.onclose = route;
  dialog.showModal();
  input.select();
}
