"use strict";

// History of `delegate bench` (/api/bench, newest first): generation speed per node over time and the last
// records as a table. Uses the helpers of app.js (el, svg, table, empty, bindTip, fetchJson, reportError).

const BENCH_REFRESH_MS = 60000;
const BENCH_ROWS = 12;
const BENCH_COLORS = ["var(--series-1)", "var(--series-2)", "var(--neutral)"];
const BENCH_PLOT = { top: 10, bottom: 24, left: 36, right: 12, height: 180 };

function fmtTps(value) {
  return typeof value === "number" && Number.isFinite(value) ? value.toFixed(1) : "—";
}

function benchSeries(history) {
  const oldestFirst = [...history].reverse();
  const names = [...new Set(oldestFirst.flatMap((r) => (r.nodes || []).map((n) => n.node)))];
  return names.map((name, i) => ({
    name,
    color: BENCH_COLORS[Math.min(i, BENCH_COLORS.length - 1)],
    points: oldestFirst.flatMap((record, x) => (record.nodes || [])
      .filter((n) => n.node === name && typeof n.gen_tps === "number")
      .map((n) => ({ x, at: record.at, node: n }))),
  }));
}

function benchAxis(root, max, width) {
  const step = niceStep(max, 4);
  const plotH = BENCH_PLOT.height - BENCH_PLOT.top - BENCH_PLOT.bottom;
  for (let v = 0; v <= max; v += step) {
    const y = BENCH_PLOT.top + plotH - (v / max) * plotH;
    root.append(svg("line", { class: v ? "grid-line" : "base-line", x1: BENCH_PLOT.left, x2: width - BENCH_PLOT.right, y1: y, y2: y }));
    root.append(svg("text", { x: BENCH_PLOT.left - 6, y: y + 4, "text-anchor": "end", text: String(v) }));
  }
}

function benchPoint(root, series, point, place) {
  const [cx, cy] = place(point);
  const dot = svg("circle", { cx, cy, r: 4, fill: series.color, class: "hit" });
  dot.style.fill = series.color;
  root.append(dot);
  bindTip(dot, `${series.name} · ${fmtWhen(point.at)}`, [
    { label: "генерация, ток/с", value: fmtTps(point.node.gen_tps) },
    { label: "prefill, ток/с", value: fmtTps(point.node.prefill_tps) },
    { label: "черновики приняты", value: fmtPct(point.node.draft_rate) },
  ]);
}

function renderBenchChart(history) {
  const target = document.getElementById("bench-chart");
  const series = benchSeries(history).filter((s) => s.points.length);
  if (!series.length) {
    target.replaceChildren(empty("Замеров ещё нет: запусти delegate bench."));
    return;
  }
  const width = Math.max(280, target.clientWidth);
  const count = history.length;
  const max = Math.max(1, ...series.flatMap((s) => s.points.map((p) => p.node.gen_tps))) * 1.1;
  const plotH = BENCH_PLOT.height - BENCH_PLOT.top - BENCH_PLOT.bottom;
  const span = width - BENCH_PLOT.left - BENCH_PLOT.right - 12;
  const place = (p) => [BENCH_PLOT.left + 6 + (count > 1 ? (p.x / (count - 1)) * span : span / 2),
    BENCH_PLOT.top + plotH - (p.node.gen_tps / max) * plotH];
  const root = svg("svg", { width, height: BENCH_PLOT.height, viewBox: `0 0 ${width} ${BENCH_PLOT.height}`,
    role: "img", "aria-label": "Скорость генерации узлов по замерам delegate bench" });
  benchAxis(root, max, width);
  for (const s of series) {
    const line = svg("polyline", { class: "series", points: s.points.map((p) => place(p).join(",")).join(" ") });
    line.style.stroke = s.color;
    root.append(line);
    s.points.forEach((p) => benchPoint(root, s, p, place));
  }
  const oldest = history[history.length - 1].at;
  const newest = history[0].at;
  root.append(svg("text", { x: BENCH_PLOT.left + 6, y: BENCH_PLOT.height - 6, text: fmtWhen(oldest) }));
  if (count > 1) {
    root.append(svg("text", { x: width - BENCH_PLOT.right, y: BENCH_PLOT.height - 6, "text-anchor": "end", text: fmtWhen(newest) }));
  }
  target.replaceChildren(root);
  legend(document.getElementById("legend-bench"), series.map((s) => ({ color: s.color, label: `${s.name}, ток/с` })));
}

function benchRow(record, node) {
  const note = node.error || node.skipped || "";
  return el("tr", {},
    el("td", { text: fmtWhen(record.at) }),
    el("td", {}, node.node, el("div", { class: "sub", text: node.model || "" })),
    el("td", { class: "num", text: fmtTps(node.gen_tps) }),
    el("td", { class: "num", text: fmtTps(node.prefill_tps) }),
    el("td", { class: "num", text: fmtPct(node.draft_rate) }),
    el("td", { class: note && node.error ? "bad-ink" : "muted", text: note || `${record.gen} ток. × ${record.runs}` }));
}

function renderBenchTable(history) {
  const target = document.getElementById("bench-table");
  const rows = history.flatMap((record) => (record.nodes || []).map((node) => benchRow(record, node))).slice(0, BENCH_ROWS);
  if (!rows.length) {
    target.replaceChildren();
    return;
  }
  const headers = [{ label: "Когда" }, { label: "Узел" }, { label: "Генерация", num: true },
    { label: "Prefill", num: true }, { label: "Черновики", num: true }, { label: "Запрос" }];
  target.replaceChildren(table(headers, rows));
}

let benchHistory = null;

function renderBench() {
  if (benchHistory === null) return;
  renderBenchChart(benchHistory);
  renderBenchTable(benchHistory);
}

async function refreshBench() {
  try {
    const body = await fetchJson("/api/bench");
    benchHistory = Array.isArray(body.history) ? body.history : [];
    renderBench();
    reportError("bench", null);
  } catch (err) {
    reportError("bench", err);
  }
}

refreshBench();
setInterval(() => { if (!document.hidden) refreshBench(); }, BENCH_REFRESH_MS);
window.addEventListener("resize", () => { clearTimeout(renderBench.timer); renderBench.timer = setTimeout(renderBench, 150); });
