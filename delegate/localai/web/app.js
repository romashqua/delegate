"use strict";

const LIVE_REFRESH_MS = 5000;
const STATS_REFRESH_MS = 30000;
const RUNS_SHOWN = 100;
const DAY_MS = 86400000;
const SVG_NS = "http://www.w3.org/2000/svg";
const STORE_PREFIX = "delegate-ui.";

const GROUPS = [
  { key: "ok", label: "Готово", color: "var(--good)", statuses: ["ok"] },
  { key: "unverified", label: "Без проверки", color: "var(--warning)", statuses: ["unverified"] },
  { key: "attention", label: "Нужен разбор", color: "var(--serious)",
    statuses: ["tests_failed", "review_concerns", "unreviewed", "needs_human", "stalled", "timed_out"] },
  { key: "failed", label: "Без результата", color: "var(--critical)",
    statuses: ["error", "scope_violation", "cluster_down", "no_changes"] },
  { key: "active", label: "В работе", color: "var(--neutral)", statuses: ["running", "question"] },
  { key: "other", label: "Прочее", color: "var(--other)", statuses: [] },
];

const STATUS_LABELS = {
  ok: "готово", unverified: "без проверки тестами", unreviewed: "без ревью", review_concerns: "замечания ревью",
  tests_failed: "тесты красные", needs_human: "нужен человек", scope_violation: "вне scope", error: "ошибка",
  no_changes: "без изменений", timed_out: "не уложился во время", cluster_down: "кластер недоступен", running: "в работе", stalled: "завис", question: "ждёт ответа",
  done: "завершён", cleaned: "очищен",
};

const ACTIVE_LABELS = {
  worker: "пишет код", review: "ревью", scout: "разведка", ask: "ask", queued: "в очереди",
  waiting_answer: "ждёт ответа", running: "работает", stalled: "завис",
};

const view = { since: "30", repo: "", stats: null, runs: null, live: null };

// ---------- helpers ----------

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (value === null || value === undefined || value === false) continue;
    if (name === "text") node.textContent = value;
    else if (name === "style") node.style.cssText = value;
    else node.setAttribute(name, value === true ? "" : value);
  }
  for (const child of children.flat()) {
    if (child !== null && child !== undefined) node.append(child);
  }
  return node;
}

function svg(tag, attrs) {
  const node = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attrs || {})) {
    if (name === "text") node.textContent = value;
    else node.setAttribute(name, value);
  }
  return node;
}

function groupOf(status) {
  return GROUPS.find((g) => g.statuses.includes(status)) || GROUPS[GROUPS.length - 1];
}

function statusLabel(status) {
  return STATUS_LABELS[status] || status || "—";
}

function fmtDuration(seconds) {
  if (seconds === null || seconds === undefined) return "—";
  const s = Math.round(seconds);
  if (s < 60) return `${s} с`;
  if (s < 3600) return `${Math.floor(s / 60)} мин ${String(s % 60).padStart(2, "0")} с`;
  return `${Math.floor(s / 3600)} ч ${String(Math.floor((s % 3600) / 60)).padStart(2, "0")} мин`;
}

function fmtPct(ratio) {
  return ratio === null || ratio === undefined || Number.isNaN(ratio) ? "—" : `${Math.round(ratio * 100)}%`;
}

function fmtWhen(ts) {
  const date = new Date(ts * 1000);
  const time = date.toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit" });
  const today = new Date().toDateString() === date.toDateString();
  return today ? time : `${date.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" })} ${time}`;
}

function repoName(path) {
  return path ? path.split("/").filter(Boolean).pop() || path : "—";
}

function dayKey(date) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())}`;
}

function niceStep(max, ticks) {
  const raw = Math.max(1, max) / ticks;
  const power = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw);
  return Math.max(1, step);
}

function swatch(color, round) {
  return el("span", { class: round ? "dot" : "swatch", style: `background:${color}`, "aria-hidden": "true" });
}

function legend(target, groups) {
  target.replaceChildren(...groups.map((g) => el("span", {}, swatch(g.color), g.label)));
}

function table(headers, rows) {
  const head = el("tr", {}, headers.map((h) => el("th", { class: h.num ? "num" : null, text: h.label, scope: "col" })));
  return el("div", { class: "table-wrap" }, el("table", {}, el("thead", {}, head), el("tbody", {}, rows)));
}

function empty(text) {
  return el("div", { class: "empty", text });
}

function store(key, value) {
  try {
    if (value === undefined) return localStorage.getItem(STORE_PREFIX + key);
    localStorage.setItem(STORE_PREFIX + key, value);
  } catch (err) {
    return null; // storage blocked: filters simply reset on reload
  }
  return null;
}

// ---------- tooltip ----------

const tooltip = document.getElementById("tooltip");

function showTip(anchor, title, rows) {
  tooltip.replaceChildren(
    el("div", { class: "tt-title", text: title }),
    ...rows.map((r) => el("div", { class: "tt-row" }, el("span", {}, r.color ? swatch(r.color) : null, r.label),
      el("strong", { text: String(r.value) }))),
  );
  tooltip.hidden = false;
  const box = anchor.getBoundingClientRect();
  const tip = tooltip.getBoundingClientRect();
  const left = Math.min(window.innerWidth - tip.width - 8, Math.max(8, box.left + box.width / 2 - tip.width / 2));
  const top = box.top - tip.height - 8 < 8 ? box.bottom + 8 : box.top - tip.height - 8;
  tooltip.style.left = `${left}px`;
  tooltip.style.top = `${top}px`;
}

function hideTip() {
  tooltip.hidden = true;
}

function bindTip(node, title, rows) {
  node.setAttribute("tabindex", "0");
  node.setAttribute("aria-label", `${title}: ${rows.map((r) => `${r.label} ${r.value}`).join(", ")}`);
  node.addEventListener("mouseenter", () => showTip(node, title, rows));
  node.addEventListener("focus", () => showTip(node, title, rows));
  node.addEventListener("mouseleave", hideTip);
  node.addEventListener("blur", hideTip);
}

// ---------- data ----------

const TOKEN_KEY = "delegate-ui.token";
const NO_TOKEN = "открой ссылку с #token=…, которую напечатал delegate ui в терминале";

function readToken() {
  const fromUrl = new URLSearchParams(location.hash.slice(1)).get("token");
  if (fromUrl) {
    history.replaceState(null, "", location.pathname + location.search); // keep it out of the address bar
    try { sessionStorage.setItem(TOKEN_KEY, fromUrl); } catch (err) { /* blocked: works until reload */ }
    return fromUrl;
  }
  try { return sessionStorage.getItem(TOKEN_KEY) || ""; } catch (err) { return ""; }
}

const token = readToken();

async function fetchJson(path) {
  if (!token) throw new Error(NO_TOKEN);
  const response = await fetch(path, { cache: "no-store", headers: { "X-Delegate-Token": token } });
  const body = await response.json().catch(() => ({}));
  if (response.status === 401) throw new Error(`панель перезапущена: ${NO_TOKEN}`);
  if (!response.ok) throw new Error(body.error || `HTTP ${response.status}`);
  return body;
}

function query() {
  const params = new URLSearchParams({ since: view.since });
  if (view.repo) params.set("repo", view.repo);
  return params.toString();
}

const errors = {};

function reportError(source, err) {
  if (err) errors[source] = err.message || String(err);
  else delete errors[source];
  const banner = document.getElementById("banner");
  const text = [...new Set(Object.values(errors))].join(" · ");
  banner.hidden = !text;
  banner.textContent = text ? `Не удалось обновить: ${text}` : "";
}

function stamp() {
  const now = new Date().toLocaleTimeString("ru-RU", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  document.getElementById("updated").textContent = `обновлено ${now}`;
}

function acceptLive(payload) {
  view.live = payload;
  recordSpeeds(payload.nodes);
  renderLive();
  reportError("live", null);
  stamp();
}

async function refreshLive() {
  try {
    acceptLive(await fetchJson("/api/live"));
  } catch (err) {
    reportError("live", err);
  }
}

let statsRequest = 0;

async function refreshStats() {
  const request = ++statsRequest; // a slow older answer must not overwrite a newer filter
  try {
    const [stats, runs] = await Promise.all([fetchJson(`/api/stats?${query()}`), fetchJson(`/api/runs?${query()}`)]);
    if (request !== statsRequest) return;
    view.stats = stats;
    view.runs = runs;
    renderPeriod();
    reportError("stats", null);
    stamp();
  } catch (err) {
    if (request === statsRequest) reportError("stats", err);
  }
}

// ---------- now: nodes and active runs ----------

function meterRow(label, slot) {
  const share = slot.total ? slot.busy / slot.total : 0;
  return el("div", { class: "meter-row" },
    el("span", { text: label }),
    el("div", { class: "meter", role: "meter", "aria-valuemin": "0", "aria-valuemax": String(slot.total),
      "aria-valuenow": String(slot.busy), "aria-label": `${label}: занято ${slot.busy} из ${slot.total}` },
    el("span", { style: `width:${Math.round(share * 100)}%` })),
    el("span", { class: "num", text: `${slot.busy}/${slot.total}` }));
}

function nodeCard(node) {
  const health = node.healthy
    ? el("span", { class: "badge" }, swatch("var(--good)", true), "работает")
    : el("span", { class: "badge" }, swatch("var(--critical)", true), "недоступен");
  return el("article", { class: "node" },
    el("div", { class: "node-head" },
      el("span", { class: "node-name", text: node.cloud ? `${node.name} · облако` : node.name }), health),
    el("div", { class: "node-model", text: node.model }),
    node.cloud ? null : nodeSpeed(node.name),
    meterRow("код", node.slots.worker),
    meterRow("ревью", node.slots.review),
    node.healthy ? null : el("div", { class: "node-detail", text: node.detail }));
}

function activeRow(run) {
  const where = run.backend ? `${run.backend}${run.slot ? ` · ${run.slot}` : ""}` : (run.candidates || []).join(" / ");
  return el("tr", {},
    el("td", { class: "mono", text: run.run_id }),
    el("td", { text: repoName(run.repo), title: run.repo }),
    el("td", { text: where || "—" }),
    el("td", {}, ACTIVE_LABELS[run.state] || run.state,
      run.question ? el("div", { class: "sub", text: run.question }) : null),
    el("td", { class: "num", text: fmtDuration(run.elapsed_s) }));
}

function renderLive() {
  const live = view.live;
  document.getElementById("nodes").replaceChildren(...live.backends.map(nodeCard));
  const target = document.getElementById("active");
  if (!live.runs.length) {
    target.replaceChildren(empty("Сейчас ничего не выполняется."));
    return;
  }
  const headers = [{ label: "Запуск" }, { label: "Репозиторий" }, { label: "Где" }, { label: "Что делает" },
    { label: "Идёт", num: true }];
  target.replaceChildren(el("div", { class: "card" }, el("h3", { text: `Активные: ${live.runs.length}` }),
    table(headers, live.runs.map(activeRow))));
}

// ---------- period: KPIs ----------

function sumStatuses(workers) {
  const total = {};
  for (const worker of Object.values(workers)) {
    for (const [status, count] of Object.entries(worker.statuses)) total[status] = (total[status] || 0) + count;
  }
  return total;
}

function kpi(label, value, note) {
  return el("div", { class: "kpi" }, el("div", { class: "kpi-label", text: label }),
    el("div", { class: "kpi-value", text: value }), note ? el("div", { class: "kpi-note", text: note }) : null);
}

function renderKpis(stats) {
  const statuses = sumStatuses(stats.workers);
  const count = (keys) => keys.reduce((n, s) => n + (statuses[s] || 0), 0);
  const good = count(["ok", "unverified"]);
  const attention = count(GROUPS[2].statuses) + count(GROUPS[3].statuses);
  const asks = Object.values(stats.ask);
  const askCount = asks.reduce((n, a) => n + a.count, 0);
  const askOk = asks.reduce((n, a) => n + a.ok, 0);
  document.getElementById("kpis").replaceChildren(
    kpi("Запусков", String(stats.runs), stats.auto.runs ? `и ${stats.auto.runs} auto` : null),
    kpi("Успешно", stats.runs ? fmtPct(good / stats.runs) : "—",
      `готово ${statuses.ok || 0} · без проверки ${statuses.unverified || 0}`),
    kpi("Требуют внимания", String(attention), attention ? "разбор или без результата" : "всё чисто"),
    kpi("Медиана времени", fmtDuration(stats.median_s), "завершённых запусков"),
    kpi("delegate ask", String(askCount), askCount ? `успешно ${askOk}` : null),
  );
}

// ---------- period: tokens and economy ----------

function fmtTokens(n) {
  if (n === null || n === undefined) return "—";
  if (n >= 1e6) return `${(n / 1e6).toFixed(1)} млн`;
  if (n >= 1e3) return `${(n / 1e3).toFixed(1)} тыс`;
  return String(n);
}

function fmtUsd(value) {
  return value === null || value === undefined ? "—" : `$${value.toFixed(2)}`;
}

function tokenRow(name, t) {
  return el("tr", {},
    el("td", { text: name === "claude" ? "Claude (подписка)" : name }),
    el("td", { class: "num", text: String(t.calls) }),
    el("td", { class: "num", text: fmtTokens(t.input + t.cache_creation) }),
    el("td", { class: "num", text: fmtTokens(t.cache_read) }),
    el("td", { class: "num", text: fmtTokens(t.output) }),
    el("td", { class: "num", text: fmtDuration(t.api_s) }),
    el("td", { class: "num", text: t.tok_s === null ? "—" : String(t.tok_s) }));
}

function renderEconomy(stats) {
  const target = document.getElementById("economy");
  const entries = Object.entries(stats.tokens || {});
  const eco = stats.economy;
  if (!eco || !entries.length) {
    target.replaceChildren(empty("Учёта токенов нет: он появляется, когда вызов исполнителя завершился с отчётом."));
    return;
  }
  const kpis = el("div", { class: "kpis" },
    kpi("Кластер сгенерировал", fmtTokens(eco.local_output_tokens), "токенов вывода на своих машинах"),
    kpi("Работа кластера в ценах Opus", fmtUsd(eco.local_opus_usd), "столько стоила бы она по API Opus 5.5"),
    kpi("Работа Claude в ценах Opus", fmtUsd(eco.claude_opus_usd), "на подписке — расход лимитов"),
    kpi("Доля кластера", fmtPct(eco.local_share), "от всей работы в ценах Opus"));
  const headers = [{ label: "Кто" }, { label: "Вызовов", num: true }, { label: "Ввод", num: true },
    { label: "Из кеша", num: true }, { label: "Вывод", num: true }, { label: "Время API", num: true },
    { label: "вывод/с с чтением", num: true }];
  target.replaceChildren(kpis, table(headers, entries.map(([name, t]) => tokenRow(name, t))));
}

// ---------- period: daily chart ----------

function periodDays(since) {
  const days = [];
  const start = new Date(Date.now() - since * DAY_MS);
  start.setHours(0, 0, 0, 0);
  for (let day = start; day <= new Date(); day = new Date(day.getFullYear(), day.getMonth(), day.getDate() + 1)) {
    days.push(day);
  }
  return days;
}

function groupCounts(statuses) {
  const counts = Object.fromEntries(GROUPS.map((g) => [g.key, 0]));
  for (const [status, n] of Object.entries(statuses || {})) counts[groupOf(status).key] += n;
  return counts;
}

function topRoundedPath(x, y, w, h, r) {
  const rr = Math.min(r, h, w / 2);
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`;
}

function yAxis(root, max, plot) {
  const step = niceStep(max, 4);
  const top = Math.ceil(Math.max(1, max) / step) * step;
  for (let v = 0; v <= top; v += step) {
    const y = plot.bottom - (v / top) * (plot.bottom - plot.top);
    root.append(svg("line", { class: v ? "grid-line" : "base-line", x1: plot.left, x2: plot.right, y1: y, y2: y }));
    root.append(svg("text", { x: plot.left - 6, y: y + 4, "text-anchor": "end", text: String(v) }));
  }
  return top;
}

function dayColumn(root, day, counts, x, band, scale, plot) {
  const width = Math.min(28, band * 0.7);
  const left = x + (band - width) / 2;
  const present = GROUPS.filter((g) => counts[g.key]);
  let y = plot.bottom;
  present.forEach((g, i) => {
    const h = Math.max(1, counts[g.key] * scale - (i ? 2 : 0));
    y -= h + (i ? 2 : 0);
    const isTop = i === present.length - 1;
    root.append(isTop ? svg("path", { d: topRoundedPath(left, y, width, h, 4), fill: g.color })
      : svg("rect", { x: left, y, width, height: h, fill: g.color }));
  });
  const hit = svg("rect", { class: "hit", x, y: plot.top, width: band, height: plot.bottom - plot.top });
  const title = day.toLocaleDateString("ru-RU", { weekday: "short", day: "numeric", month: "long" });
  const rows = present.map((g) => ({ label: g.label, value: counts[g.key], color: g.color }));
  bindTip(hit, title, rows.length ? rows : [{ label: "запусков", value: 0 }]);
  root.append(hit);
}

function renderDaily(stats, since) {
  const target = document.getElementById("daily");
  if (!stats.runs) {
    target.replaceChildren(empty("За период запусков нет."));
    return;
  }
  const byDay = Object.fromEntries(stats.daily.map((d) => [d.day, groupCounts(d.statuses)]));
  const days = periodDays(since);
  const width = Math.max(280, target.clientWidth);
  const plot = { left: 32, right: width - 4, top: 8, bottom: 190 };
  const root = svg("svg", { width, height: 214, viewBox: `0 0 ${width} 214`, role: "img",
    "aria-label": "Запуски по дням, по исходам" });
  const totals = days.map((d) => Object.values(byDay[dayKey(d)] || {}).reduce((a, b) => a + b, 0));
  const top = yAxis(root, Math.max(...totals), plot);
  const band = (plot.right - plot.left) / days.length;
  const labelEvery = Math.ceil(days.length / Math.max(1, Math.floor(width / 70)));
  days.forEach((day, i) => {
    const x = plot.left + i * band;
    const counts = byDay[dayKey(day)];
    if (counts) dayColumn(root, day, counts, x, band, (plot.bottom - plot.top) / top, plot);
    if ((days.length - 1 - i) % labelEvery === 0) {
      const text = day.toLocaleDateString("ru-RU", { day: "2-digit", month: "2-digit" });
      root.append(svg("text", { x: x + band / 2, y: plot.bottom + 16, "text-anchor": "middle", text }));
    }
  });
  target.replaceChildren(root);
}

// ---------- period: workers ----------

function workerBar(root, name, entry, y, plot) {
  const counts = groupCounts(entry.statuses);
  const present = GROUPS.filter((g) => counts[g.key]);
  const scale = (plot.right - plot.left - 2 * (present.length - 1)) / entry.runs;
  let x = plot.left;
  present.forEach((g, i) => {
    const w = Math.max(1, counts[g.key] * scale);
    const isLast = i === present.length - 1;
    const d = isLast
      ? `M${x},${y}H${x + w - 4}Q${x + w},${y} ${x + w},${y + 4}V${y + 14}Q${x + w},${y + 18} ${x + w - 4},${y + 18}H${x}Z`
      : `M${x},${y}H${x + w}V${y + 18}H${x}Z`;
    root.append(svg("path", { d, fill: g.color }));
    x += w + 2;
  });
  root.append(svg("text", { class: "label", x: 0, y: y + 13, text: name }));
  const hit = svg("rect", { class: "hit", x: 0, y: y - 4, width: plot.right, height: 26 });
  bindTip(hit, `${name}: ${entry.runs} запусков`, present.map((g) => ({
    label: g.label, value: `${counts[g.key]} · ${fmtPct(counts[g.key] / entry.runs)}`, color: g.color })));
  root.append(hit);
}

function workerRow(name, w) {
  return el("tr", {},
    el("td", { text: name }),
    el("td", { class: "num", text: String(w.runs) }),
    el("td", { class: "num", text: fmtPct(w.ok_rate) }),
    el("td", { class: "num", text: fmtDuration(w.median_s) }),
    el("td", { class: "num", text: fmtDuration(w.p90_s) }),
    el("td", { class: "num", text: String(w.mean_rounds) }),
    el("td", { class: "num", text: String(w.questions_per_run) }),
    el("td", { class: `num${w.scope_violations ? " bad-ink" : ""}`, text: String(w.scope_violations) }));
}

function renderWorkers(stats) {
  const chart = document.getElementById("workers-chart");
  const tableTarget = document.getElementById("workers-table");
  const entries = Object.entries(stats.workers);
  if (!entries.length) {
    chart.replaceChildren(empty("Исполнители в этом периоде не запускались."));
    tableTarget.replaceChildren();
    return;
  }
  const width = Math.max(280, chart.clientWidth);
  const height = entries.length * 30;
  const root = svg("svg", { width, height, viewBox: `0 0 ${width} ${height}`, role: "img",
    "aria-label": "Доля исходов по исполнителям" });
  const plot = { left: 90, right: width };
  entries.forEach(([name, entry], i) => workerBar(root, name, entry, i * 30 + 4, plot));
  chart.replaceChildren(root);
  const headers = [{ label: "Исполнитель" }, { label: "Запусков", num: true }, { label: "Успешно", num: true },
    { label: "Медиана", num: true }, { label: "p90", num: true }, { label: "Раундов", num: true },
    { label: "Вопросов", num: true }, { label: "Вне scope", num: true }];
  tableTarget.replaceChildren(table(headers, entries.map(([name, w]) => workerRow(name, w))));
}

// ---------- period: reviewers, ask, scouts ----------

function renderReviewers(stats) {
  const entries = Object.entries(stats.reviewers);
  const target = document.getElementById("reviewers");
  if (!entries.length) {
    target.replaceChildren(empty("Ревью не было."));
    return;
  }
  const headers = [{ label: "Ревьюер" }, { label: "Одобрил", num: true }, { label: "Просил правки", num: true },
    { label: "Без вердикта", num: true }];
  target.replaceChildren(table(headers, entries.map(([name, r]) => el("tr", {},
    el("td", { text: name }), el("td", { class: "num", text: String(r.ok) }),
    el("td", { class: "num", text: String(r.fix) }),
    el("td", { class: `num${r.unreviewed ? " bad-ink" : ""}`, text: String(r.unreviewed) })))));
}

function renderAsks(stats) {
  const rows = [
    ...Object.entries(stats.ask).map(([name, a]) => ["ask", name, a.count, a.ok, a.median_s]),
    ...Object.entries(stats.scouts).map(([name, s]) => ["разведка", name, s.runs, s.ok, s.median_s]),
  ];
  const target = document.getElementById("asks");
  if (!rows.length) {
    target.replaceChildren(empty("Вопросов и разведок не было."));
    return;
  }
  const headers = [{ label: "Тип" }, { label: "Бэкенд" }, { label: "Всего", num: true }, { label: "Успешно", num: true },
    { label: "Медиана", num: true }];
  target.replaceChildren(table(headers, rows.map(([kind, name, count, ok, med]) => el("tr", {},
    el("td", { text: kind }), el("td", { text: name }), el("td", { class: "num", text: String(count) }),
    el("td", { class: "num", text: `${ok} · ${fmtPct(count ? ok / count : null)}` }),
    el("td", { class: "num", text: fmtDuration(med) })))));
}

// ---------- period: recent runs ----------

function runRow(run) {
  const group = groupOf(run.status);
  const who = run.kind === "auto" ? "auto" : [run.worker, run.reviewer].filter(Boolean).join(" → ") || "—";
  return el("tr", {},
    el("td", { class: "num", text: fmtWhen(run.started_at) }),
    el("td", { class: "title" }, run.title || "(без заголовка)",
      el("div", { class: "sub", text: `${run.run_id} · ${repoName(run.repo)}` })),
    el("td", { text: who }),
    el("td", {}, el("span", { class: "badge" }, swatch(group.color, true), statusLabel(run.status))),
    el("td", { class: "num", text: fmtDuration(run.seconds) }),
    el("td", { class: "num", text: String(run.rounds) }),
    el("td", { class: run.merged ? "ok-ink" : "muted", text: run.merged ? "влит" : "—" }));
}

function renderRuns(runs) {
  const target = document.getElementById("runs");
  const shown = runs.runs.slice(0, RUNS_SHOWN);
  document.getElementById("runs-total").textContent = runs.total > shown.length
    ? `показано ${shown.length} из ${runs.total}` : `${runs.total}`;
  if (!shown.length) {
    target.replaceChildren(empty("Запусков нет."));
    return;
  }
  const headers = [{ label: "Начат", num: true }, { label: "Задача" }, { label: "Кто" }, { label: "Исход" },
    { label: "Длилось", num: true }, { label: "Раундов", num: true }, { label: "Слит" }];
  target.replaceChildren(table(headers, shown.map(runRow)));
}

// ---------- wiring ----------

function renderRepoOptions(repos) {
  const select = document.getElementById("repo");
  const known = new Set(repos);
  if (view.repo && !known.has(view.repo)) repos = [...repos, view.repo];
  select.replaceChildren(el("option", { value: "", text: "все" }),
    ...repos.map((r) => el("option", { value: r, text: repoName(r), title: r })));
  select.value = view.repo;
}

function renderPeriod() {
  const { stats, runs } = view;
  if (!stats || !runs) return;
  renderRepoOptions(runs.repos);
  renderKpis(stats);
  renderEconomy(stats);
  renderDaily(stats, stats.since_days);
  renderWorkers(stats);
  renderReviewers(stats);
  renderAsks(stats);
  renderRuns(runs);
}

function setupFilters() {
  const since = document.getElementById("since");
  const repo = document.getElementById("repo");
  view.since = store("since") || view.since;
  view.repo = store("repo") || "";
  if ([...since.options].some((o) => o.value === view.since)) since.value = view.since;
  else view.since = since.value;
  since.addEventListener("change", () => { view.since = since.value; store("since", view.since); refreshStats(); });
  repo.addEventListener("change", () => { view.repo = repo.value; store("repo", view.repo); refreshStats(); });
}

function start() {
  legend(document.getElementById("legend-daily"), GROUPS.slice(0, 5));
  legend(document.getElementById("legend-workers"), GROUPS.slice(0, 5));
  setupFilters();
  setStreaming(false);
  refreshStats();
  openStream(); // its first event renders the nodes; on failure it falls back to refreshLive()
  setInterval(() => { if (!document.hidden && !live.streaming) refreshLive(); }, LIVE_REFRESH_MS);
  setInterval(() => { if (!document.hidden) refreshStats(); }, STATS_REFRESH_MS);
  let resizeTimer = null;
  window.addEventListener("resize", () => {
    clearTimeout(resizeTimer);
    resizeTimer = setTimeout(renderPeriod, 150);
  });
  window.addEventListener("scroll", hideTip, { passive: true });
}

start();
