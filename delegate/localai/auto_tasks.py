"""Task execution for `delegate auto`: dependency order, the shared slot scheduler, integration merges.

Every task is an ordinary `run` (questions and arbiter by Claude) started in its own thread; the slot
scheduler decides which backend takes it, so independent tasks spread over all idle backends. A task
starts from the integration branch tip, which already holds its merged dependencies. A task runs only
its own test from the plan; the global --test runs once, on the integrated branch. A task the cluster
failed is taken over by Claude (takeover.py) while the goal's Claude budget allows.
"""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from .auto_state import AutoState, AutoTask, save_auto
from .budget import ClaudeBudget, claude_calls
from .procs import stopping
from .config import ClusterConfig
from .errors import DelegateError
from .gitops import merge_branch, repo_artifacts, rev_parse
from .outcome import OK_STATUSES
from .pipeline import start_run
from .plan import PlannedTask
from .scope_rules import Scope, build_scope
from .paths import BRIEF_FILE
from .state import RunRequest, RunState, run_dir
from .takeover import takeover_run

AUTO_FIX_ROUNDS = 1
MAX_BRIEF_CHARS = 20_000  # about scout.MAX_BRIEF_WORDS words; code-heavy briefs are cut, not dropped
NO_BUDGET = "бюджет вызовов Claude исчерпан: задача не передана Claude"


@dataclass(frozen=True)
class Attempt:
    local: RunState
    taken: RunState | None  # Claude's takeover, when the cluster failed
    note: str | None = None


def _escalate(cfg: ClusterConfig, request: RunRequest, scope: Scope, base: str, local: RunState, budget: ClaudeBudget,
              env: Mapping[str, str]) -> Attempt:
    budget.spend(claude_calls(local))  # questions and the arbiter inside the cluster run already happened
    if local.status in OK_STATUSES or stopping():  # an interrupt killed the worker: not a failure to take over
        return Attempt(local, None)
    if not budget.try_spend(1):
        return Attempt(local, None, NO_BUDGET)
    try:
        taken = takeover_run(cfg, request, scope, env, base, local, lambda: budget.try_spend(1))
    except DelegateError as exc:  # e.g. worktree_add failed: keep the pointer to the cluster run
        return Attempt(local, None, f"Claude не смог подхватить задачу: {exc}")
    return Attempt(local, taken)


def _goal_brief(auto_id: str) -> str:
    """The goal's scout brief for the task workers (a second scout per task cost 11 minutes). It reaches
    only the worker prompt, never the spec that the reviewer, the arbiter and a takeover treat as truth."""
    path = run_dir(auto_id) / BRIEF_FILE
    if not path.is_file():
        return ""  # the goal scout failed or the goal is direct: workers start without a brief
    brief = path.read_text(encoding="utf-8", errors="replace").strip()
    return brief if len(brief) <= MAX_BRIEF_CHARS else brief[:MAX_BRIEF_CHARS] + "\n[…сводка обрезана]"


def _run_one(cfg: ClusterConfig, state: AutoState, task: PlannedTask, base: str, timeout_s: int,
             env: Mapping[str, str], budget: ClaudeBudget) -> Attempt | AutoTask:
    root = Path(state.worktree)
    try:
        scope = build_scope(root, root, task.scope, task.read, repo_artifacts(Path(state.repo)))
    except DelegateError as exc:
        return AutoTask(task.id, task.title, "needs_human", None, False, f"план: {exc}")
    claude = "claude" if budget.has_room() else "session"  # out of budget: no answers, no arbiter
    request = RunRequest(
        repo=state.repo, spec=task.spec, scope=scope.entries, read=scope.read, test=task.test, size=task.size,
        worker="auto", reviewer="auto", fix_rounds=AUTO_FIX_ROUNDS, questions=claude, arbiter=claude,
        timeout_s=timeout_s, scout="off", artifacts=scope.artifacts, brief=_goal_brief(state.auto_id),
    )
    local = start_run(cfg, request, scope, env, base=base, copy_read=False)
    return _escalate(cfg, request, scope, base, local, budget, env)


def _settle(state: AutoState, task: PlannedTask, future: Future) -> AutoTask:
    try:
        attempt = future.result()
    except Exception as exc:  # thread boundary: one broken task must not sink the whole auto run
        return AutoTask(task.id, task.title, "error", None, False, f"{type(exc).__name__}: {exc}")
    if isinstance(attempt, AutoTask):
        return attempt
    outcome = attempt.taken or attempt.local
    escalated = attempt.taken.run_id if attempt.taken else None
    if outcome.status not in OK_STATUSES:
        status = "needs_human" if outcome.status == "question" else (outcome.status or "error")
        note = attempt.note or outcome.error
        return AutoTask(task.id, task.title, status, attempt.local.run_id, False, note, escalated)
    try:
        merge_branch(Path(state.worktree), outcome.branch, f"local-ai {state.auto_id}: {task.title}")
    except DelegateError as exc:
        return AutoTask(task.id, task.title, "needs_human", attempt.local.run_id, False, str(exc), escalated)
    return AutoTask(task.id, task.title, outcome.status, attempt.local.run_id, True, None, escalated)


def _blocked(task: PlannedTask, results: Mapping[str, AutoTask]) -> AutoTask | None:
    failed = [dep for dep in task.depends_on if not results[dep].merged]
    if not failed:
        return None
    return AutoTask(task.id, task.title, "needs_human", None, False, f"не влиты зависимости: {', '.join(failed)}")


def _launch_ready(cfg: ClusterConfig, state: AutoState, pending: list[PlannedTask], results: dict[str, AutoTask],
                  pool: ThreadPoolExecutor, timeout_s: int, env: Mapping[str, str],
                  budget: ClaudeBudget) -> dict[Future, PlannedTask]:
    launched: dict[Future, PlannedTask] = {}
    for task in [t for t in pending if all(dep in results for dep in t.depends_on)]:
        pending.remove(task)
        blocked = _blocked(task, results)
        if blocked is not None:
            results[task.id] = blocked
            continue
        base = rev_parse(Path(state.worktree))
        launched[pool.submit(_run_one, cfg, state, task, base, timeout_s, env, budget)] = task
    return launched


def execute(cfg: ClusterConfig, state: AutoState, plan: tuple[PlannedTask, ...], max_parallel: int,
            timeout_s: int, env: Mapping[str, str], budget: ClaudeBudget,
            settled: Mapping[str, AutoTask] | None = None) -> AutoState:
    """`settled` (a resumed run): tasks already merged or failed are kept, the rest run."""
    results: dict[str, AutoTask] = dict(settled or {})
    pending: list[PlannedTask] = [task for task in plan if task.id not in results]
    running: dict[Future, PlannedTask] = {}
    pool = ThreadPoolExecutor(max_workers=max_parallel)
    try:
        while pending or running:
            before = len(results)
            running.update(_launch_ready(cfg, state, pending, results, pool, timeout_s, env, budget))
            if not running:
                if len(results) == before:
                    raise DelegateError("план завис: задачи ждут зависимостей, которых нет")
                continue
            done, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in done:
                task = running.pop(future)
                results[task.id] = _settle(state, task, future)
            save_auto(replace(state, tasks=tuple(results[t.id] for t in plan if t.id in results),
                               claude_calls=budget.used))
    finally:
        # On an interrupt procs.stop_all() has killed the children: drop queued tasks, let threads unwind.
        pool.shutdown(wait=True, cancel_futures=True)
    return replace(state, tasks=tuple(results[t.id] for t in plan), claude_calls=budget.used)
