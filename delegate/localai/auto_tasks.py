"""Task execution for `delegate auto`: dependency order, the shared slot scheduler, integration merges.

Every task is an ordinary `run` (questions and arbiter by Claude) started in its own thread; the slot
scheduler decides which backend takes it, so independent tasks spread over all idle backends. A task
starts from the integration branch tip, which already holds its merged dependencies. A task runs only
its own test from the plan; the global --test runs once, on the integrated branch.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import replace
from pathlib import Path
from typing import Mapping

from .auto_state import AutoState, AutoTask, save_auto
from .config import ClusterConfig
from .errors import DelegateError
from .gitops import merge_branch, repo_artifacts, rev_parse
from .outcome import OK_STATUSES
from .pipeline import start_run
from .plan import PlannedTask
from .scope_rules import build_scope
from .state import RunRequest, RunState

AUTO_FIX_ROUNDS = 1


def _run_one(cfg: ClusterConfig, state: AutoState, task: PlannedTask, base: str, timeout_s: int,
             env: Mapping[str, str]) -> RunState | AutoTask:
    root = Path(state.worktree)
    try:
        scope = build_scope(root, root, task.scope, task.read, repo_artifacts(Path(state.repo)))
    except DelegateError as exc:
        return AutoTask(task.id, task.title, "needs_human", None, False, f"план: {exc}")
    request = RunRequest(
        repo=state.repo, spec=task.spec, scope=scope.entries, read=scope.read, test=task.test,
        size=task.size, worker="auto", reviewer="auto", fix_rounds=AUTO_FIX_ROUNDS, questions="claude",
        arbiter="claude", timeout_s=timeout_s, artifacts=scope.artifacts,
    )
    return start_run(cfg, request, scope, env, base=base, copy_read=False)


def _settle(state: AutoState, task: PlannedTask, future: Future) -> AutoTask:
    try:
        outcome = future.result()
    except Exception as exc:  # thread boundary: one broken task must not sink the whole auto run
        return AutoTask(task.id, task.title, "error", None, False, f"{type(exc).__name__}: {exc}")
    if isinstance(outcome, AutoTask):
        return outcome
    if outcome.status not in OK_STATUSES:
        status = "needs_human" if outcome.status == "question" else (outcome.status or "error")
        return AutoTask(task.id, task.title, status, outcome.run_id, False, outcome.error)
    try:
        merge_branch(Path(state.worktree), outcome.branch, f"local-ai {state.auto_id}: {task.title}")
    except DelegateError as exc:
        return AutoTask(task.id, task.title, "needs_human", outcome.run_id, False, str(exc))
    return AutoTask(task.id, task.title, outcome.status, outcome.run_id, True, None)


def _blocked(task: PlannedTask, results: Mapping[str, AutoTask]) -> AutoTask | None:
    failed = [dep for dep in task.depends_on if not results[dep].merged]
    if not failed:
        return None
    return AutoTask(task.id, task.title, "needs_human", None, False, f"не влиты зависимости: {', '.join(failed)}")


def _launch_ready(cfg: ClusterConfig, state: AutoState, pending: list[PlannedTask], results: dict[str, AutoTask],
                  pool: ThreadPoolExecutor, timeout_s: int, env: Mapping[str, str]) -> dict[Future, PlannedTask]:
    launched: dict[Future, PlannedTask] = {}
    for task in [t for t in pending if all(dep in results for dep in t.depends_on)]:
        pending.remove(task)
        blocked = _blocked(task, results)
        if blocked is not None:
            results[task.id] = blocked
            continue
        base = rev_parse(Path(state.worktree))
        launched[pool.submit(_run_one, cfg, state, task, base, timeout_s, env)] = task
    return launched


def execute(cfg: ClusterConfig, state: AutoState, plan: tuple[PlannedTask, ...], max_parallel: int,
            timeout_s: int, env: Mapping[str, str]) -> AutoState:
    results: dict[str, AutoTask] = {}
    pending: list[PlannedTask] = list(plan)
    running: dict[Future, PlannedTask] = {}
    pool = ThreadPoolExecutor(max_workers=max_parallel)
    try:
        while pending or running:
            before = len(results)
            running.update(_launch_ready(cfg, state, pending, results, pool, timeout_s, env))
            if not running:
                if len(results) == before:
                    raise DelegateError("план завис: задачи ждут зависимостей, которых нет")
                continue
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                task = running.pop(future)
                results[task.id] = _settle(state, task, future)
            save_auto(replace(state, tasks=tuple(results[t.id] for t in plan if t.id in results)))
    finally:
        # On an interrupt procs.stop_all() has killed the children: drop queued tasks, let threads unwind.
        pool.shutdown(wait=True, cancel_futures=True)
    return replace(state, tasks=tuple(results[t.id] for t in plan))
