"""`delegate autopilot`: takes goals from the queue (goals.py) one at a time and runs each as `delegate auto`
without a human. The auto id is recorded in the goal before work starts, so a goal left by a dead
autopilot (reboot, kill) is resumed instead of started over. Each finished goal sends a notification;
nothing is ever merged into the user's branch here — that stays `delegate merge`."""
from __future__ import annotations

import fcntl
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from . import notify as notify_mod
from .auto import new_auto_id, resumable, resume_auto, run_auto
from .auto_state import AutoState, load_auto
from .config import ClusterConfig
from .errors import DelegateError, Interrupted
from .goals import Goal, GoalStore
from .paths import state_root

POLL_S = 30
MAX_PARALLEL = 2  # one task per node: two tasks on one node only halve its speed
TIMEOUT_S = 3600
MAX_TITLE_LINE = 100
MAX_ERROR_CHARS = 200
NEXT_STEP = {
    "ok": "проверь дифф и влей: delegate merge <id>",
    "unverified": "тестов не было: прочитай дифф, затем delegate merge <id>",
    "tests_failed": "полный прогон тестов упал: delegate queue ls / отчёт запуска",
    "needs_human": "не всё сошлось: разбери задачи в отчёте запуска",
    "error": "сбой: смотри отчёт запуска и логи",
}


def auto_resumable(auto_id: str) -> bool:
    try:
        return resumable(load_auto(auto_id))
    except DelegateError:
        return False  # never got as far as auto.json: start over


@dataclass(frozen=True)
class Hooks:
    """The outside world, replaceable in tests."""
    run: Callable[..., AutoState] = run_auto
    resume: Callable[..., AutoState] = resume_auto
    resumable: Callable[[str], bool] = auto_resumable
    notify: Callable[[str, str, Mapping[str, str]], Any] = notify_mod.notify
    sleep: Callable[[float], None] = time.sleep


@contextmanager
def autopilot_lock() -> Iterator[None]:
    path = state_root() / "autopilot.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise DelegateError("автопилот уже запущен другим процессом") from exc
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def goal_message(goal: Goal, state: AutoState | None, error: str | None = None) -> tuple[str, str]:
    """No paths and no raw tool output: the text may leave the machine (Telegram). Details: delegate queue ls."""
    headline = goal.text.splitlines()[0][:MAX_TITLE_LINE]
    if state is None:
        reason = (error or "неизвестная ошибка").splitlines()[0][:MAX_ERROR_CHARS]
        return "delegate: цель не выполнена", f"{headline}\n{goal.id}: {reason}"
    status = state.status or "error"
    merged = sum(1 for task in state.tasks if task.merged)
    body = (f"{headline}\nвлито задач {merged}/{len(state.tasks)}, вызовов Claude {state.claude_calls}/{state.budget}\n"
            f"{state.auto_id}: {NEXT_STEP.get(status, NEXT_STEP['error'])}")
    return f"delegate: {status}", body


def _start(cfg: ClusterConfig, store: GoalStore, goal: Goal, env: Mapping[str, str], hooks: Hooks) -> AutoState:
    if goal.auto_id and hooks.resumable(goal.auto_id):
        return hooks.resume(cfg, goal.auto_id, MAX_PARALLEL, TIMEOUT_S, env)
    auto_id = new_auto_id()
    store.save(replace(goal, auto_id=auto_id))
    return hooks.run(cfg, Path(goal.repo), goal.text, goal.test, MAX_PARALLEL, TIMEOUT_S, env,
                     budget=goal.budget, auto_id=auto_id, direct=goal.direct)


def run_goal(cfg: ClusterConfig, store: GoalStore, goal: Goal, env: Mapping[str, str], hooks: Hooks) -> Goal:
    """A DelegateError fails this goal only; anything else (Ctrl-C, SIGTERM) leaves it running, to resume."""
    try:
        state = _start(cfg, store, goal, env, hooks)
    except (Interrupted, KeyboardInterrupt):
        raise  # the goal stays running: the next autopilot resumes it
    except Exception as exc:  # a broken goal must not stop the queue
        error = str(exc) if isinstance(exc, DelegateError) else f"{type(exc).__name__}: {exc}"
        finished = store.finish(goal.id, "failed", error=error)
        hooks.notify(*goal_message(goal, None, error), env)
        return finished
    finished = store.finish(goal.id, "done", result=state.status, error=state.error)
    hooks.notify(*goal_message(goal, state), env)
    return finished


def autopilot(cfg: ClusterConfig, store: GoalStore, env: Mapping[str, str], *, once: bool, hooks: Hooks = Hooks(),
              should_stop: Callable[[], bool] = lambda: False) -> tuple[Goal, ...]:
    """`once`: drain the queue and return; otherwise poll for new goals until `should_stop`."""
    done: list[Goal] = []
    with autopilot_lock():
        # Under the exclusive lock every 'running' goal is orphaned; a pid check could be fooled by pid reuse.
        for lost in store.recover(is_alive=lambda pid: False):
            if lost.status == "failed":
                hooks.notify(*goal_message(lost, None, lost.error), env)
        while not should_stop():
            goal = store.claim_next(os.getpid())
            if goal is not None:
                done.append(run_goal(cfg, store, goal, env, hooks))
                continue
            if once:
                break
            hooks.sleep(POLL_S)
    return tuple(done)
