"""`delegate stats`: how each backend performs, from persisted run states, ask.jsonl and auto runs."""
from __future__ import annotations

import json
import math
import statistics
import time
from collections import Counter, defaultdict
from typing import Iterable

from .auto_state import iter_autos
from .outcome import OK_STATUSES
from .paths import ask_log
from .state import RunState, iter_states

QUESTION_SOURCE = {"claude": "claude", "architect": "session", None: "unanswered"}


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(0.9 * len(ordered)) - 1], 1)


def _worker_entry(runs: list[RunState]) -> dict:
    statuses = Counter(run.status or run.phase for run in runs)
    durations = [run.ended_at - run.started_at for run in runs if run.ended_at]
    rounds = [sum(1 for r in run.rounds if r.by == "worker") for run in runs]
    sources = Counter(QUESTION_SOURCE.get(qa.by, "unanswered") for run in runs for qa in run.questions)
    return {
        "runs": len(runs),
        "statuses": dict(statuses),
        "ok_rate": round(sum(statuses[s] for s in OK_STATUSES) / len(runs), 3),
        "median_s": _median(durations),
        "p90_s": _p90(durations),
        "mean_rounds": round(sum(rounds) / len(runs), 2),
        "questions_per_run": round(sum(len(run.questions) for run in runs) / len(runs), 2),
        "questions_by": dict(sources),
        "scope_violations": statuses["scope_violation"],
    }


def _workers(runs: Iterable[RunState]) -> dict:
    groups: dict[str, list[RunState]] = defaultdict(list)
    for run in runs:
        groups[run.worker.backend if run.worker else "none"].append(run)
    return {name: _worker_entry(items) for name, items in sorted(groups.items())}


def _reviewers(runs: Iterable[RunState]) -> dict:
    counts: dict[str, Counter] = defaultdict(Counter)
    for review in (r.review for run in runs for r in run.rounds if r.review is not None):
        counts[review.backend]["unreviewed" if review.verdict == "error" else review.verdict] += 1
    return {name: {k: c[k] for k in ("ok", "fix", "unreviewed")} for name, c in sorted(counts.items())}


def _scouts(runs: Iterable[RunState]) -> dict:
    groups: dict[str, list] = defaultdict(list)
    for scout in (run.scout for run in runs if run.scout is not None and run.scout.backend):
        groups[scout.backend].append(scout)
    return {
        name: {"runs": len(items), "ok": sum(s.ok for s in items), "median_s": _median([s.seconds for s in items])}
        for name, items in sorted(groups.items())
    }


def _ask_entries(cutoff: float, repo: str | None) -> list[dict]:
    path = ask_log()
    entries = []
    for line in path.read_text(encoding="utf-8").splitlines() if path.is_file() else ():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # a torn or foreign line is skipped, not fatal
        if isinstance(entry, dict) and isinstance(entry.get("ts"), (int, float)) and entry["ts"] >= cutoff:
            if repo is None or entry.get("repo") == repo:
                entries.append(entry)
    return entries


def _asks(entries: list[dict]) -> dict:
    groups: dict[str, list[dict]] = defaultdict(list)
    for entry in entries:
        groups[str(entry.get("backend") or "none")].append(entry)
    return {
        name: {
            "count": len(items),
            "ok": sum(1 for e in items if e.get("status") == "ok"),
            "median_s": _median([float(e["seconds"]) for e in items if isinstance(e.get("seconds"), (int, float))]),
        }
        for name, items in sorted(groups.items())
    }


def stats_report(since_days: int, repo: str | None) -> dict:
    cutoff = time.time() - since_days * 86400
    states, skipped = iter_states()
    runs = [s for s in states if s.started_at >= cutoff and (repo is None or s.request.repo == repo)]
    autos = [a for a in iter_autos() if a.started_at >= cutoff and (repo is None or a.repo == repo)]
    return {
        "status": "ok",
        "since_days": since_days,
        "repo": repo,
        "runs": len(runs),
        "workers": _workers(runs),
        "reviewers": _reviewers(runs),
        "scouts": _scouts(runs),
        "ask": _asks(_ask_entries(cutoff, repo)),
        "auto": {"runs": len(autos), "statuses": dict(Counter(a.status or a.phase for a in autos))},
        "skipped_states": skipped,
    }
