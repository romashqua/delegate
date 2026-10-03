"""`delegate stats`: how each backend performs, from persisted run states, ask.jsonl and auto runs."""
from __future__ import annotations

import json
import math
import statistics
import time
from collections import Counter, defaultdict
from typing import Iterable

from .auto_state import AutoState, iter_autos
from .outcome import OK_STATUSES
from .paths import ask_log
from .state import RunState, iter_states, run_is_live
from .usage import usage_report

QUESTION_SOURCE = {"claude": "claude", "architect": "session", None: "unanswered"}
TITLE_CHARS = 120


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 1) if values else None


def _p90(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    return round(ordered[math.ceil(0.9 * len(ordered)) - 1], 1)


def run_status(run: RunState) -> str:
    """Final status, else the phase; a 'running' run whose delegate process died is 'stalled' (as in ps)."""
    if run.status:
        return run.status
    return "stalled" if run.phase == "running" and not run_is_live(run.run_id) else run.phase


def _worker_entry(runs: list[RunState]) -> dict:
    statuses = Counter(run_status(run) for run in runs)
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


def _window(since_days: int, repo: str | None) -> tuple[float, list[RunState], list[AutoState], int]:
    cutoff = time.time() - since_days * 86400
    states, skipped = iter_states()
    runs = [s for s in states if s.started_at >= cutoff and (repo is None or s.request.repo == repo)]
    autos = [a for a in iter_autos() if a.started_at >= cutoff and (repo is None or a.repo == repo)]
    return cutoff, runs, autos, skipped


def _daily(runs: Iterable[RunState]) -> list[dict]:
    """Statuses per local calendar day; days without runs are left out."""
    days: dict[str, Counter] = defaultdict(Counter)
    for run in runs:
        days[time.strftime("%Y-%m-%d", time.localtime(run.started_at))][run_status(run)] += 1
    return [{"day": day, "statuses": dict(counts)} for day, counts in sorted(days.items())]


def stats_report(since_days: int, repo: str | None, with_daily: bool = False) -> dict:
    """with_daily adds the per-day series for `delegate ui`; the CLI report stays short for Claude."""
    cutoff, runs, autos, skipped = _window(since_days, repo)
    usage = usage_report(runs, autos)
    report = {
        "status": "ok",
        "since_days": since_days,
        "repo": repo,
        "runs": len(runs),
        "median_s": _median([run.ended_at - run.started_at for run in runs if run.ended_at]),
        "workers": _workers(runs),
        "reviewers": _reviewers(runs),
        "scouts": _scouts(runs),
        "ask": _asks(_ask_entries(cutoff, repo)),
        "auto": {"runs": len(autos), "statuses": dict(Counter(a.status or a.phase for a in autos))},
        "tokens": usage["backends"],
        "economy": usage["economy"],
        "skipped_states": skipped,
    }
    return {**report, "daily": _daily(runs)} if with_daily else report


def spec_title(text: str) -> str:
    """First non-empty line of a spec or goal, without a markdown heading marker."""
    line = next((line.strip() for line in text.splitlines() if line.strip()), "")
    return line.lstrip("#").strip()[:TITLE_CHARS]


def _seconds(started_at: float, ended_at: float | None) -> float | None:
    return round(ended_at - started_at, 1) if ended_at else None


def _run_row(run: RunState) -> dict:
    return {
        "run_id": run.run_id, "kind": "run", "repo": run.request.repo, "title": spec_title(run.request.spec),
        "worker": run.worker.backend if run.worker else None,
        "reviewer": run.reviewer.backend if run.reviewer else None,
        "status": run_status(run), "phase": run.phase, "started_at": run.started_at,
        "seconds": _seconds(run.started_at, run.ended_at), "rounds": sum(1 for r in run.rounds if r.by == "worker"),
        "merged": run.merged is not None,
    }


def _auto_row(auto: AutoState) -> dict:
    return {
        "run_id": auto.auto_id, "kind": "auto", "repo": auto.repo, "title": spec_title(auto.goal), "worker": None,
        "reviewer": None, "status": auto.status or auto.phase, "phase": auto.phase, "started_at": auto.started_at,
        "seconds": _seconds(auto.started_at, auto.ended_at), "rounds": len(auto.tasks),
        "merged": auto.merged is not None,
    }


def recent_runs(since_days: int, repo: str | None, limit: int) -> dict:
    """Runs and auto runs of the period, newest first; `repos` lists every repo before the repo filter."""
    _, runs, autos, _ = _window(since_days, None)
    rows = [_run_row(run) for run in runs] + [_auto_row(auto) for auto in autos]
    chosen = sorted((r for r in rows if repo is None or r["repo"] == repo), key=lambda r: r["started_at"], reverse=True)
    return {
        "status": "ok", "since_days": since_days, "repo": repo, "repos": sorted({r["repo"] for r in rows}),
        "total": len(chosen), "runs": chosen[:limit],
    }
