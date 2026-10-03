"use strict";

// Live layer of delegate ui: the /api/stream event stream (polling in app.js is the fallback) and the
// per-node generation speed history behind the sparklines. Loaded before app.js; uses its helpers at call time.

const STREAM_PATH = "/api/stream";
const STREAM_RETRY_MS = 5000;
const SPEED_HISTORY = 90; // points: three minutes at the server's 2 s interval
const STREAM_STALL_MS = 15000; // no event for this long: the stream is dead, fall back to polling
const CHANGED_DEBOUNCE_MS = 5000; // run states change often during a run; /api/stats re-reads every log
const SPARK_WIDTH = 220;
const SPARK_HEIGHT = 36;

const live = { streaming: false, speeds: new Map(), abort: null, changedTimer: null, stopped: false };

function recordSpeeds(nodes) {
  const now = Date.now();
  const next = new Map(live.speeds);
  for (const node of nodes || []) {
    const point = { t: now, v: node.ok && node.busy ? node.tok_s : node.ok ? 0 : null };
    next.set(node.backend, [...(next.get(node.backend) || []), point].slice(-SPEED_HISTORY));
  }
  live.speeds = next;
}

function sparkline(name) {
  const points = live.speeds.get(name) || [];
  const root = svg("svg", { class: "spark", width: SPARK_WIDTH, height: SPARK_HEIGHT,
    viewBox: `0 0 ${SPARK_WIDTH} ${SPARK_HEIGHT}`, preserveAspectRatio: "none", role: "img",
    "aria-label": `скорость генерации ${name} за последние ${points.length} замеров` });
  const values = points.map((p) => p.v).filter((v) => v !== null);
  if (values.length < 2) return root;
  const top = Math.max(1, ...values);
  const step = SPARK_WIDTH / (SPEED_HISTORY - 1);
  const offset = SPARK_WIDTH - (points.length - 1) * step;
  let path = "";
  let pen = false;
  points.forEach((p, i) => {
    if (p.v === null) {
      pen = false; // the node did not answer: a gap, not a drop to zero
      return;
    }
    const x = offset + i * step;
    const y = SPARK_HEIGHT - 2 - (p.v / top) * (SPARK_HEIGHT - 4);
    path += `${pen ? "L" : "M"}${x.toFixed(1)},${y.toFixed(1)}`;
    pen = true;
  });
  root.append(svg("path", { d: path, class: "spark-line", "vector-effect": "non-scaling-stroke" }));
  return root;
}

function peakSpeed(name) {
  const values = (live.speeds.get(name) || []).map((p) => p.v).filter((v) => v);
  return values.length ? Math.max(...values) : null;
}

function slotLine(slot) {
  if (!slot.processing) return null;
  let what = `${slot.tok_s} ток/с`;
  if (slot.tok_s === null) what = "начинает ответ";
  else if (slot.tok_s === 0) what = "читает контекст";
  return el("div", { class: "slot-line" }, `слот ${slot.id}: ${what}`,
    el("span", { class: "muted", text: ` · ${slot.decoded} ток. в ответе` }));
}

function speedText(node) {
  if (!node.busy) return "—";
  const measured = node.slots.some((s) => s.processing && s.tok_s !== null);
  return measured ? String(node.tok_s) : "—"; // a busy slot without a second sample has no speed yet
}

function nodeSpeed(name) {
  const node = ((view.live && view.live.nodes) || []).find((n) => n.backend === name);
  if (!node) return null;
  if (!node.ok) return el("div", { class: "node-detail", text: `слоты: ${node.error || "нет ответа"}` });
  return el("div", { class: "node-speed" },
    el("div", { class: "speed-head" },
      el("span", { class: "speed-value", text: speedText(node) }),
      el("span", { class: "speed-unit", text: node.busy ? "ток/с сейчас" : "простаивает" }),
      peakSpeed(name) ? el("span", { class: "speed-peak", text: `пик ${peakSpeed(name)}` }) : null),
    sparkline(name),
    ...node.slots.map(slotLine));
}

function setStreaming(on) {
  live.streaming = on;
  const mode = document.getElementById("mode");
  mode.textContent = on ? "в реальном времени" : "опрос раз в 5 с";
  mode.classList.toggle("on", on);
}

function handleEvent(block) {
  let event = "message";
  const data = [];
  for (const line of block.split("\n")) {
    if (line.startsWith("event:")) event = line.slice(6).trim();
    else if (line.startsWith("data:")) data.push(line.slice(5).trimStart());
  }
  if (!data.length) return;
  let payload;
  try {
    payload = JSON.parse(data.join("\n"));
  } catch (err) {
    reportError("stream", new Error("поток прислал не JSON"));
    return;
  }
  reportError("stream", null);
  if (event === "live") acceptLive(payload);
  else if (event === "changed") scheduleStats();
  else if (event === "error") reportError("live", new Error(payload.error || "ошибка потока"));
}

function scheduleStats() {
  if (document.hidden || live.changedTimer) return; // a hidden tab refreshes when it is shown again
  live.changedTimer = setTimeout(() => { live.changedTimer = null; refreshStats(); }, CHANGED_DEBOUNCE_MS);
}

async function readStream(response, controller) {
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  let watchdog = null;
  const arm = () => { clearTimeout(watchdog); watchdog = setTimeout(() => controller.abort(), STREAM_STALL_MS); };
  arm();
  for (;;) {
    const { value, done } = await reader.read();
    arm();
    if (done) return;
    buffer += value;
    let cut = buffer.indexOf("\n\n");
    while (cut >= 0) {
      handleEvent(buffer.slice(0, cut));
      buffer = buffer.slice(cut + 2);
      cut = buffer.indexOf("\n\n");
    }
  }
}

function closeStream() {
  if (live.abort) live.abort.abort();
  live.abort = null;
}

// EventSource cannot send the token header, so the stream is read through fetch.
async function openStream() {
  if (!token || live.abort || document.hidden || live.stopped) return;
  const controller = new AbortController();
  live.abort = controller;
  try {
    const response = await fetch(STREAM_PATH, { cache: "no-store", signal: controller.signal,
      headers: { "X-Delegate-Token": token } });
    if (response.status === 401) live.stopped = true; // a restarted panel: only a new link helps
    if (!response.ok || !response.body) throw new Error(`HTTP ${response.status}`);
    setStreaming(true);
    await readStream(response, controller);
  } catch (err) {
    // The polling fallback reports what is wrong (a restarted panel, a stopped server).
  }
  if (live.abort === controller) live.abort = null;
  controller.abort();
  setStreaming(false);
  if (!document.hidden) refreshLive();
  setTimeout(openStream, STREAM_RETRY_MS);
}

// A hidden tab holds no stream: four forgotten tabs would take every server slot.
document.addEventListener("visibilitychange", () => {
  if (document.hidden) {
    closeStream();
    return;
  }
  refreshStats();
  openStream();
});
