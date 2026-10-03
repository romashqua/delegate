"""Token usage accounting from `runs/<id>/logs/*.log` and the Opus 5.5 price comparison for `delegate stats`."""
from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .auto_state import AutoState
from .state import RunState, run_dir

OPUS_USD_PER_MTOK = {"input": 4.0, "cache_creation": 5.0, "cache_read": 0.20, "output": 20.0}
CLAUDE_KEY = "claude"
MAX_LOG_BYTES = 1_000_000
MAX_COUNT = 10**12  # above any real token count or duration; bigger values in a log are junk
AUTO_SCOUT_LOG = "scout.log"  # the auto scout runs on mac or lenovo, not on Claude


@dataclass(frozen=True)
class Usage:
    input_tokens: int = 0
    cache_creation_tokens: int = 0
    cache_read_tokens: int = 0
    output_tokens: int = 0
    api_seconds: float = 0.0
    calls: int = 0

    def plus(self, other: "Usage") -> "Usage":
        """Field-wise sum as a new object; frozen Usage is never mutated."""
        return Usage(
            self.input_tokens + other.input_tokens,
            self.cache_creation_tokens + other.cache_creation_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.output_tokens + other.output_tokens,
            self.api_seconds + other.api_seconds,
            self.calls + other.calls,
        )

    def opus_usd(self) -> float:
        """What these tokens would cost at Opus 5.5 list prices, rounded to cents-of-a-cent."""
        total = (
            self.input_tokens * OPUS_USD_PER_MTOK["input"]
            + self.cache_creation_tokens * OPUS_USD_PER_MTOK["cache_creation"]
            + self.cache_read_tokens * OPUS_USD_PER_MTOK["cache_read"]
            + self.output_tokens * OPUS_USD_PER_MTOK["output"]
        ) / 1_000_000
        return round(total, 4)


def _count(value: object) -> float:
    """A JSON number in 0..MAX_COUNT, else 0: json.loads accepts NaN, Infinity and 400-digit integers,
    and float math on those raises OverflowError or spreads inf into the economy."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    if isinstance(value, int):
        return value if 0 <= value <= MAX_COUNT else 0
    return value if math.isfinite(value) and 0 <= value <= MAX_COUNT else 0


def parse_result_usage(text: str) -> Usage | None:
    """Result JSON of a `claude -p` log, looked up from the end because stderr follows stdout; None if absent."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except (ValueError, RecursionError):  # RecursionError: absurdly nested JSON in stderr noise
            continue
        if not isinstance(payload, dict) or payload.get("type") != "result" or not isinstance(payload.get("usage"), dict):
            continue
        usage = payload["usage"]
        return Usage(
            input_tokens=int(_count(usage.get("input_tokens"))),
            cache_creation_tokens=int(_count(usage.get("cache_creation_input_tokens"))),
            cache_read_tokens=int(_count(usage.get("cache_read_input_tokens"))),
            output_tokens=int(_count(usage.get("output_tokens"))),
            api_seconds=_count(payload.get("duration_api_ms")) / 1000.0,
            calls=1,
        )
    return None


def _tail_text(path: Path) -> str:
    """Last MAX_LOG_BYTES of a file decoded leniently; an unreadable file yields "" and is not an error."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            handle.seek(max(0, handle.tell() - MAX_LOG_BYTES))
            return handle.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _file_usage(path: Path) -> Usage | None:
    return parse_result_usage(_tail_text(path))


def _run_backend(name: str, run: RunState) -> str | None:
    """Log name -> backend key of this run; a missing worker or scout makes those logs unmapped, hence skipped."""
    if name == "scout.log":
        return run.scout.backend if run.scout is not None and run.scout.backend else None
    if name == "arbiter.log" or name.startswith("architect-"):
        return CLAUDE_KEY
    if name.startswith("worker-"):
        return run.worker.backend if run.worker is not None and run.worker.backend else None
    return None


def _merge(totals: dict[str, Usage], key: str, usage: Usage) -> dict[str, Usage]:
    """A new mapping with usage added under key."""
    return {**totals, key: totals.get(key, Usage()).plus(usage)}


def run_usage(run: RunState) -> dict[str, Usage]:
    """Per-backend token totals of one run: workers, scout and Claude (arbiter, architect); other logs skipped."""
    logs = run_dir(run.run_id) / "logs"
    result: dict[str, Usage] = {}
    for path in sorted(logs.glob("*.log")) if logs.is_dir() else ():
        key = _run_backend(path.name, run)
        if key is None:
            continue
        usage = _file_usage(path)
        if usage is not None:
            result = _merge(result, key, usage)
    return result


def _auto_logs(auto: AutoState) -> list[Path]:
    logs = run_dir(auto.auto_id) / "logs"
    return sorted(logs.glob("*.log")) if logs.is_dir() else []


def auto_usage(auto: AutoState) -> Usage:
    """Claude's share of an auto run: every log but the tests and the scout, which ran on a local node."""
    total = Usage()
    for path in _auto_logs(auto):
        if path.name in ("tests.log", AUTO_SCOUT_LOG) or path.name.startswith("tests-"):
            continue
        usage = _file_usage(path)
        if usage is not None:
            total = total.plus(usage)
    return total


def _auto_scout_usage(auto: AutoState) -> tuple[str, Usage] | None:
    """(local backend, usage) of the auto run's scout; None when no scout ran or it left no result."""
    if auto.scout is None or not auto.scout.backend:
        return None
    usage = _file_usage(run_dir(auto.auto_id) / "logs" / AUTO_SCOUT_LOG)  # missing file reads as ""
    return None if usage is None else (auto.scout.backend, usage)


def _backend_entry(usage: Usage) -> dict:
    return {
        "calls": usage.calls, "input": usage.input_tokens, "cache_creation": usage.cache_creation_tokens,
        "cache_read": usage.cache_read_tokens, "output": usage.output_tokens,
        "api_s": round(usage.api_seconds, 1),
        "tok_s": round(usage.output_tokens / usage.api_seconds, 1) if usage.api_seconds else None,
    }


def _grouped(runs: Iterable[RunState], autos: Iterable[AutoState]) -> dict[str, Usage]:
    grouped: dict[str, Usage] = {}
    for run in runs:
        for key, usage in run_usage(run).items():
            grouped = _merge(grouped, key, usage)
    for auto in autos:
        usage = auto_usage(auto)
        if usage.calls:
            grouped = _merge(grouped, CLAUDE_KEY, usage)
        scout = _auto_scout_usage(auto)
        if scout is not None:
            grouped = _merge(grouped, *scout)
    return grouped


def usage_report(runs: Iterable[RunState], autos: Iterable[AutoState]) -> dict:
    """`tokens` per backend (plus CLAUDE_KEY) and the `economy` comparison against Opus 5.5 list prices."""
    grouped = _grouped(runs, autos)
    local = Usage()
    for key, usage in grouped.items():
        if key != CLAUDE_KEY:
            local = local.plus(usage)
    claude = grouped.get(CLAUDE_KEY, Usage())
    local_usd, claude_usd = local.opus_usd(), claude.opus_usd()
    total_usd = local_usd + claude_usd
    return {
        "backends": {name: _backend_entry(usage) for name, usage in sorted(grouped.items())},
        "economy": {
            "local_output_tokens": local.output_tokens,
            "local_opus_usd": round(local_usd, 2),
            "claude_opus_usd": round(claude_usd, 2),
            "local_share": round(local_usd / total_usd, 3) if total_usd else None,
        },
    }
