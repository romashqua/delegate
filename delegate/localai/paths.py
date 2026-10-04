"""Where delegate keeps its state; resolved from HOME at call time so tests can isolate it."""
from __future__ import annotations

from pathlib import Path

BRIEF_FILE = "brief.md"  # the scout brief inside a run or auto run folder


def state_root() -> Path:
    return Path("~/.local/state/local-ai").expanduser()


def runs_dir() -> Path:
    return state_root() / "runs"


def goals_dir() -> Path:
    return state_root() / "goals"


def worktrees_dir() -> Path:
    return state_root() / "worktrees"


def ask_log() -> Path:
    return state_root() / "ask.jsonl"


def bench_log() -> Path:
    return state_root() / "bench.jsonl"


def worker_config_root() -> Path:
    return Path("~/.local/share/local-ai/worker-config").expanduser()


def tmp_dir(run_id: str) -> Path:
    """Per-run TMPDIR and tool caches; outside runs/, whose logs sandboxed commands must not read."""
    return state_root() / "tmp" / run_id
