"""Persistent run state (~/.local/state/local-ai/runs/<id>/state.json, 0600) so that `answer`,
`merge`, `clean` and `stats` can continue or inspect a run after delegate exited."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterator

from .codec import decode
from .errors import DelegateError
from .paths import runs_dir
from .procs import write_private
from .review import Review

RUN_ID = re.compile(r"(auto-)?\d{8}-\d{6}-[0-9a-f]{6}")
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
PHASES = frozenset({"running", "question", "done", "cleaned"})


@dataclass(frozen=True)
class RunRequest:
    repo: str
    spec: str
    scope: tuple[str, ...]
    read: tuple[str, ...]
    test: str | None
    size: str
    worker: str
    reviewer: str
    fix_rounds: int
    questions: str  # session | claude
    arbiter: str  # session | claude
    timeout_s: int
    scout: str = "auto"  # auto (on for --size big) | on | off
    artifacts: tuple[str, ...] = ()  # extra exact artifact names (git config local-ai.artifact)
    brief: str = ""  # a ready scout brief (the auto goal's), shown to the worker only when scout is off
    allow_test_removal: bool = False  # the step may remove or weaken tests (the finish_round gate is off)
    integration: tuple[str, ...] = ()  # Go packages whose integration tests delegate runs on Docker after a green test


@dataclass(frozen=True)
class Target:
    backend: str
    model: str


@dataclass(frozen=True)
class QA:
    q: str
    a: str | None
    by: str | None  # architect | claude


@dataclass(frozen=True)
class Round:
    index: int
    by: str  # worker | arbiter
    worker_ok: bool
    worker_error: str | None
    changed: tuple[str, ...]
    ignored: tuple[str, ...]
    violations: tuple[str, ...]
    commit: str | None
    tests_passed: bool | None
    test_tail: str
    test_error: str | None
    review: Review | None
    seconds: float
    test_changes: tuple[str, ...] = ()  # paths the test run itself created or changed
    worker_timed_out: bool = False  # stopped at the time limit; its session may be continued
    rechecked: bool = False  # no new commit, but tests and review ran again on the branch tip
    integration_passed: bool | None = None  # None: not run (no packages, red test) or could not run


@dataclass(frozen=True)
class ScoutView:
    backend: str
    model: str
    seconds: float
    ok: bool
    error: str | None


@dataclass(frozen=True)
class ArbiterView:
    verdict: str  # approve | fixed | reject | unknown | error
    summary: str


@dataclass(frozen=True)
class RunState:
    run_id: str
    request: RunRequest
    branch: str
    worktree: str
    base_commit: str
    base_ref: str
    head: str
    gitfile: str
    worker: Target | None
    reviewer: Target | None
    notes: tuple[str, ...]
    session_id: str | None
    questions: tuple[QA, ...]
    rounds: tuple[Round, ...]
    read_hashes: tuple[tuple[str, str], ...]
    baseline: tuple[tuple[str, str], ...]
    phase: str
    status: str | None
    error: str | None
    arbiter: ArbiterView | None
    started_at: float
    ended_at: float | None
    scout: ScoutView | None = None
    merged: str | None = None  # commit created by `delegate merge`


def new_run_id() -> str:
    return f"{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(3)}"


def run_dir(run_id: str) -> Path:
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise DelegateError(f"недопустимый RUN_ID {run_id!r}: ожидается вида 20261002-120000-a1b2c3")
    return runs_dir() / run_id


def _validate(state: RunState, run_id: str) -> RunState:
    if state.run_id != run_id:
        raise ValueError("run_id не совпадает с каталогом")
    if state.phase not in PHASES:
        raise ValueError(f"неизвестная фаза {state.phase!r}")
    if state.session_id is not None and not SESSION_ID.fullmatch(state.session_id):
        raise ValueError("недопустимый session_id")
    return state


def save_state(state: RunState) -> None:
    path = run_dir(state.run_id) / "state.json"
    tmp = path.with_name("state.json.tmp")
    write_private(tmp, json.dumps(asdict(state), ensure_ascii=False, indent=1))
    os.replace(tmp, path)


def load_state(run_id: str) -> RunState:
    path = run_dir(run_id) / "state.json"
    if not path.is_file():
        raise DelegateError(f"нет запуска {run_id}")
    try:
        return _validate(decode(RunState, json.loads(path.read_text(encoding="utf-8"))), run_id)
    except (ValueError, TypeError, OSError) as exc:
        raise DelegateError(f"{path}: повреждён state.json ({exc})") from exc


def iter_states() -> tuple[tuple[RunState, ...], int]:
    """All readable run states plus the number of unreadable ones (stats and clean --done)."""
    found, skipped = [], 0
    root = runs_dir()
    for path in sorted(root.glob("*/state.json")) if root.is_dir() else ():
        try:
            found.append(load_state(path.parent.name))
        except DelegateError:
            skipped += 1
    return tuple(found), skipped


@contextmanager
def run_lock(run_id: str) -> Iterator[None]:
    """One process at a time per run: answer/merge/clean must not interleave."""
    path = run_dir(run_id) / ".lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DelegateError(f"запуск {run_id} занят другим процессом delegate") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def run_is_live(run_id: str) -> bool:
    """True while some delegate process holds the run's lock (working, queued or arbitrating)."""
    path = run_dir(run_id) / ".lock"
    if not path.is_file():
        return False
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(handle, fcntl.LOCK_UN)
    return False
