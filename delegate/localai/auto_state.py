"""State of a `delegate auto` run (runs/auto-<id>/auto.json, 0600) for merge, clean, ps and stats."""
from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass

from .codec import decode
from .errors import DelegateError
from .paths import runs_dir
from .procs import write_private
from .state import ScoutView, run_dir


@dataclass(frozen=True)
class AutoTask:
    id: str
    title: str
    status: str
    run_id: str | None
    merged: bool
    note: str | None
    escalated: str | None = None  # run_id of the Claude takeover after a failed cluster run


@dataclass(frozen=True)
class AutoState:
    auto_id: str
    repo: str
    goal: str
    test: str | None
    branch: str
    worktree: str
    base_commit: str
    base_ref: str
    tasks: tuple[AutoTask, ...]
    phase: str  # running | done | cleaned
    status: str | None
    tests_passed: bool | None
    test_tail: str
    final_verdict: str | None
    final_summary: str
    notes: tuple[str, ...]
    scout: ScoutView | None
    started_at: float
    ended_at: float | None
    error: str | None = None
    merged: str | None = None  # commit created by `delegate merge`
    budget: int = 0  # Claude calls allowed (0: runs from before the budget existed)
    claude_calls: int = 0
    direct: bool = False  # the goal was one ready task: no scout, plan or separate final review


def save_auto(state: AutoState) -> None:
    path = run_dir(state.auto_id) / "auto.json"
    tmp = path.with_name("auto.json.tmp")
    write_private(tmp, json.dumps(asdict(state), ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def load_auto(auto_id: str) -> AutoState:
    path = run_dir(auto_id) / "auto.json"
    if not path.is_file():
        raise DelegateError(f"нет автономного запуска {auto_id}")
    try:
        state = decode(AutoState, json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, TypeError, OSError) as exc:
        raise DelegateError(f"{path}: повреждён auto.json ({exc})") from exc
    if state.auto_id != auto_id:
        raise DelegateError(f"{path}: auto_id не совпадает с каталогом")
    return state


def iter_autos() -> tuple[AutoState, ...]:
    root = runs_dir()
    found = []
    for path in sorted(root.glob("auto-*/auto.json")) if root.is_dir() else ():
        try:
            found.append(load_auto(path.parent.name))
        except DelegateError:
            continue  # stats counts only readable runs
    return tuple(found)
