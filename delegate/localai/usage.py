"""Token usage accounting from `runs/<id>/logs/*.log` and the Opus 5.5 price comparison for `delegate stats`."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .auto_state import AutoState
from .state import RunState, run_dir

OPUS_USD_PER_MTOK = {"input": 4.0, "cache_creation": 5.0, "cache_read": 0.20, "output": 20.0}
CLAUDE_KEY = "claude"
MAX_LOG_BYTES = 1_000_000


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
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def parse_result_usage(text: str) -> Usage | None:
    """Result JSON of a `claude -p` log, looked up from the end because stderr follows stdout; None if absent."""
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if not stripped.startswith("{"):
            continue
        try:
            payload = json.loads(stripped)
        except ValueError:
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


def _merge(result: dict[str, Usage], key: str, usage: Usage) -> None:
    result[key] = usage if key not in result else result[key].plus(usage)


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
            _merge(result, key, usage)
    return result


def auto_usage(auto: AutoState) -> Usage:
    """Every non-test log of an auto run was made by Claude, so one Usage covers them all."""
    logs = run_dir(auto.auto_id) / "logs"
    total = Usage()
    for path in sorted(logs.glob("*.log")) if logs.is_dir() else ():
        if path.name == "tests.log" or path.name.startswith("tests-"):
            continue
        usage = _file_usage(path)
        if usage is not None:
            total = total.plus(usage)
    return total


def _backend_entry(usage: Usage) -> dict:
    return {
        "calls": usage.calls, "input": usage.input_tokens, "cache_creation": usage.cache_creation_tokens,
        "cache_read": usage.cache_read_tokens, "output": usage.output_tokens,
        "api_s": round(usage.api_seconds, 1),
        "tok_s": round(usage.output_tokens / usage.api_seconds, 1) if usage.api_seconds else None,
    }


def usage_report(runs: Iterable[RunState], autos: Iterable[AutoState]) -> dict:
    """`tokens` per backend (plus CLAUDE_KEY) and the `economy` comparison against Opus 5.5 list prices."""
    grouped: dict[str, Usage] = {}
    for run in runs:
        for key, usage in run_usage(run).items():
            _merge(grouped, key, usage)
    for auto in autos:
        usage = auto_usage(auto)
        if usage.calls:
            _merge(grouped, CLAUDE_KEY, usage)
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
