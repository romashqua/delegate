"""`delegate bench`: one fixed code prompt to a local llama-server, the `timings` of its replies and their medians."""
from __future__ import annotations

import json
import os
import statistics
from pathlib import Path

from .backends import NETWORK_ERRORS, http_json
from .config import Backend
from .errors import DelegateError
from .paths import bench_log
from .procs import append_private

BENCH_TIMEOUT_S = 900  # one request: the full prefill plus up to 2048 generated tokens on a slow node
MAX_VALUE = 10**12  # above any real count or speed; bigger JSON numbers are junk and would overflow float math
# Qwen's chat markers, split in source: a local Qwen worker that reads or writes them literally emits the real
# special token and its turn ends on the spot (autopilot run auto-20261004-015936-e94d4a lost two rounds to it).
IM_START, IM_END = "<|im_" + "start|>", "<|im_" + "end|>"
HISTORY_LIMIT = 50  # bench records the panel and bench_history return
MAX_HISTORY_BYTES = 1_000_000  # a huge bench.jsonl is read only from its tail


def bench_prompt() -> str:
    """Qwen chat prompt asking for pytest tests of turns.py, its source in a code block. The same text on every
    call; thinking is closed in advance, so all of n_predict goes to the answer."""
    source = Path(__file__).with_name("turns.py").read_text(encoding="utf-8")
    return (
        f"{IM_START}user\n"
        "Write pytest tests for this Python module, localai/turns.py: cover every function and its edge cases.\n\n"
        f"```python\n{source.rstrip()}\n```"
        f"{IM_END}\n{IM_START}assistant\n<think>\n\n</think>\n\n"
    )


def _number(timings: dict, name: str) -> int | float:
    """A JSON number in 0..MAX_VALUE: NaN fails the comparison and inf exceeds the bound; bool is an int
    to Python, but not a number here."""
    value = timings.get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0 <= value <= MAX_VALUE:
        raise DelegateError(f"timings.{name}: нужно конечное число >= 0, получено {value!r}")
    return value


def _draft_count(timings: dict, name: str) -> int | None:
    """llama-server reports draft counters only when the node drafts (MTP); a present one must be valid."""
    return int(_number(timings, name)) if name in timings else None


def parse_timings(reply: object) -> dict:
    """Counts and speeds from the `timings` of a /completion reply, as a new dict; DelegateError if malformed."""
    timings = reply.get("timings") if isinstance(reply, dict) else None
    if not isinstance(timings, dict):
        raise DelegateError("в ответе /completion нет объекта timings")
    drafted, accepted = _draft_count(timings, "draft_n"), _draft_count(timings, "draft_n_accepted")
    return {
        "prompt_n": int(_number(timings, "prompt_n")),
        "prefill_tps": round(_number(timings, "prompt_per_second"), 2),
        "gen_n": int(_number(timings, "predicted_n")),
        "gen_tps": round(_number(timings, "predicted_per_second"), 2),
        "draft_n": drafted,
        "draft_accepted": accepted,
        "draft_rate": round(accepted / drafted, 3) if drafted and accepted is not None else None,
    }


def summarize_runs(runs: list[dict]) -> dict:
    """Medians over the runs of one node, so one outlier does not move the result; ValueError on an empty list."""
    if not runs:
        raise ValueError("нет ни одного замера")
    rates = [run["draft_rate"] for run in runs if run["draft_rate"] is not None]
    return {
        "runs": len(runs),
        "gen_tps": round(statistics.median([run["gen_tps"] for run in runs]), 2),
        "prefill_tps": round(statistics.median([run["prefill_tps"] for run in runs]), 2),
        "draft_rate": round(statistics.median(rates), 3) if rates else None,
    }


def bench_node(backend: Backend, key: str, gen: int, runs: int, timeout: float) -> dict:
    """`runs` identical greedy /completion requests in a row, without the prompt cache so every run pays the
    full prefill; a network, HTTP, JSON or timings error is returned as {"error": ...}, never raised."""
    node = {"node": backend.name, "model": backend.model}
    url, headers = f"{backend.base_url}/completion", {"Authorization": f"Bearer {key}"}
    payload = {"prompt": bench_prompt(), "n_predict": gen, "temperature": 0, "cache_prompt": False}
    try:
        results = [
            parse_timings(http_json(url, headers=headers, timeout=timeout, payload=payload)) for _ in range(runs)
        ]
    except (*NETWORK_ERRORS, ValueError, DelegateError) as exc:
        text = str(exc) or type(exc).__name__  # urllib never puts the key into a message; scrub it anyway
        return {**node, "error": text.replace(key, "***") if key else text}
    return {**node, "results": results, **summarize_runs(results)}


def _history_node(node: dict) -> dict:
    """One node of a report as a new dict, stripped to what the history keeps: no per-run results."""
    if "error" in node:
        keys = ("node", "model", "error")
    elif "skipped" in node:
        keys = ("node", "model", "skipped")
    else:
        keys = ("node", "model", "gen_tps", "prefill_tps", "draft_rate")
    return {key: node[key] for key in keys}


def record_bench(report: dict, now: float) -> None:
    """Append one owner-only JSON line to bench.jsonl: when the bench ran and what each node showed."""
    entry = {
        "at": now,
        "gen": report["gen"],
        "runs": report["runs"],
        "nodes": [_history_node(node) for node in report["nodes"]],
    }
    append_private(bench_log(), json.dumps(entry, ensure_ascii=False))


def bench_history(limit: int | None = None) -> list[dict]:
    """Bench records from bench.jsonl, newest first, at most `limit` (HISTORY_LIMIT when None, read at call
    time); no file is an empty history, corrupt and non-object lines are skipped silently."""
    path = bench_log()
    take = HISTORY_LIMIT if limit is None else limit
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            start = max(0, handle.tell() - MAX_HISTORY_BYTES)
            handle.seek(start)
            text = handle.read().decode("utf-8", errors="replace")
    except FileNotFoundError:
        return []
    except OSError as exc:
        raise DelegateError(f"не удалось прочитать историю бенчмарка {path}: {exc}") from exc
    lines = text.splitlines()
    if start:
        lines = lines[1:]  # the window begins mid-line: its first line may be cut, drop it
    records = []
    for line in lines:
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            records.append(record)
    records.reverse()
    return records[:take]
