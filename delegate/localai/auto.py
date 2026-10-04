"""`delegate auto`: a local scout briefs the goal, Claude (subscription) plans tasks from the brief,
the cluster runs them concurrently, results are merged into local-ai/auto-<id>, the full test suite
runs in the sandbox and Claude reviews the integrated diff. A direct goal (spec + scope given) is one
ready task: no scout, no plan, and no final review when the arbiter approved it untouched."""
from __future__ import annotations

import json
import time
from dataclasses import asdict, replace
from pathlib import Path
from typing import Mapping

from . import gitops
from .arbiter import parse_arbiter
from .auto_state import AutoState, load_auto, save_auto
from .auto_tasks import execute
from .backends import probe_all
from .budget import DEFAULT_BUDGET, ClaudeBudget
from .claude_cli import JUDGE_EFFORT, READ_TOOLS, ClaudeReply, architect_argv, architect_env, find_claude, run_claude
from .claude_settings import architect_settings, write_settings
from .codec import decode
from .config import ClusterConfig
from .errors import DelegateError, Interrupted
from .paths import BRIEF_FILE, tmp_dir, worktrees_dir
from .plan import MAX_TASKS, DirectTask, PlanError, PlannedTask, direct_plan, parse_plan
from .procs import write_private
from .prompts import FINAL_REVIEW_SYSTEM, PLAN_SYSTEM, final_review_task, plan_task, scout_task
from .sandbox import SandboxSpec, TestOutcome, run_tests
from .sandbox_policy import blocked_ports
from .scout import scout_brief
from .stages import MAX_DIFF_CHARS
from .state import ArbiterView, load_state, new_run_id, run_dir, run_lock

MAX_PARALLEL = 8
INTERRUPTED = "прервано"
APPROVE, SKIPPED = "approve", "skipped"  # skipped: a direct goal the arbiter already approved untouched


def new_auto_id() -> str:
    return f"auto-{new_run_id()}"


def _finish(state: AutoState, status: str, error: str | None = None) -> AutoState:
    final = replace(state, status=status, error=error, phase="done", ended_at=time.time())
    save_auto(final)
    return final


def _save_plan(auto_id: str, plan: tuple[PlannedTask, ...]) -> None:
    write_private(run_dir(auto_id) / "plan.json", json.dumps([asdict(t) for t in plan], ensure_ascii=False, indent=1))


def _setup(repo: Path, auto_id: str, goal: str, test: str | None, budget: int,
           plan: tuple[PlannedTask, ...] | None) -> AutoState:
    """A ready plan (a direct goal) is saved up front, so _drive and a resume never scout or plan."""
    base_commit = gitops.rev_parse(repo)
    base_ref = gitops.current_branch(repo) or base_commit
    wt, branch = worktrees_dir() / auto_id, f"local-ai/{auto_id}"
    gitops.worktree_add(repo, wt, branch, base_commit)
    if plan is not None:  # before auto.json: a direct run must never be resumed into the planner
        _save_plan(auto_id, plan)
    state = AutoState(auto_id, str(repo), goal, test, branch, str(wt), base_commit, base_ref, (), "running", None,
                      None, "", None, "", (), None, time.time(), None, budget=budget, direct=plan is not None)
    save_auto(state)
    return state


def _scout_goal(cfg: ClusterConfig, state: AutoState, timeout_s: int, env: Mapping[str, str]) -> tuple[AutoState, str]:
    folder = run_dir(state.auto_id)
    probes = probe_all([b for b in cfg.backends if not b.cloud], cloud_allowed=False)
    view, brief = scout_brief(cfg, probes, Path(state.worktree), scout_task(state.goal, (), ()), state.auto_id,
                              timeout_s, env, folder / "logs", folder / BRIEF_FILE)
    note = () if view.ok else (f"разведка не удалась, Claude планирует сам: {view.error}",)
    scouted = replace(state, scout=view, notes=(*state.notes, *note))
    save_auto(scouted)
    return scouted, brief


def _claude(cfg: ClusterConfig, state: AutoState, system: str, prompt: str, label: str, timeout_s: int,
            env: Mapping[str, str]) -> ClaudeReply:
    wt, folder = Path(state.worktree), run_dir(state.auto_id)
    settings = write_settings(folder / "architect-settings.json", architect_settings(wt, None))
    argv = architect_argv(find_claude(cfg.claude_bin), settings, system, READ_TOOLS, effort=JUDGE_EFFORT)
    return run_claude(argv, architect_env(env), wt, prompt, timeout_s, folder / "logs" / f"{label}.log")


def _plan(cfg: ClusterConfig, state: AutoState, brief: str, timeout_s: int,
          env: Mapping[str, str]) -> tuple[PlannedTask, ...]:
    reply = _claude(cfg, state, PLAN_SYSTEM, plan_task(state.goal, state.test, MAX_TASKS, brief), "plan", timeout_s, env)
    if not reply.ok:
        raise PlanError(f"Claude не составил план: {reply.error}")
    plan = parse_plan(reply.text)
    _save_plan(state.auto_id, plan)
    return plan


def _status(state: AutoState, tests: TestOutcome | None, verdict: str) -> str:
    if tests is not None and tests.passed is not True:
        return "tests_failed"
    if verdict not in (APPROVE, SKIPPED) or any(not t.merged for t in state.tasks):
        return "needs_human"
    return "ok" if state.test else "unverified"


def _arbiter_accepted(state: AutoState) -> bool:
    """A direct goal whose one task the cluster wrote, Claude's arbiter approved without editing a line
    and tests cover: the final review would judge the same diff against the same text again. Anything
    else (no tests, a takeover, arbiter edits or none at all) still gets the final review."""
    if not state.direct or not state.test or len(state.tasks) != 1:
        return False
    task = state.tasks[0]
    if not task.merged or task.escalated or task.run_id is None:
        return False
    try:
        run = load_state(task.run_id)
    except DelegateError:
        return False  # unreadable run: let the final review look instead
    last = run.rounds[-1] if run.rounds else None
    untouched = last is not None and last.by == "arbiter" and last.commit is None
    return run.arbiter is not None and run.arbiter.verdict == "approve" and untouched


def _final_view(cfg: ClusterConfig, state: AutoState, diff: str, tests_text: str, timeout_s: int,
                env: Mapping[str, str], budget: ClaudeBudget) -> ArbiterView:
    if _arbiter_accepted(state):
        return ArbiterView(SKIPPED, "финальное ревью пропущено: прямая задача, арбитр принял дифф без правок, тесты есть")
    budget.spend(1)  # the reserved final review
    return parse_arbiter(_claude(cfg, state, FINAL_REVIEW_SYSTEM, final_review_task(state.goal, diff, tests_text),
                                 "final-review", timeout_s, env))


def _final(cfg: ClusterConfig, state: AutoState, timeout_s: int, env: Mapping[str, str],
           budget: ClaudeBudget) -> AutoState:
    if not any(t.merged for t in state.tasks):
        return _finish(replace(state, notes=(*state.notes, "ни одна задача не влита")), "needs_human")
    wt, folder = Path(state.worktree), run_dir(state.auto_id)
    tests = None
    if state.test:
        repo = Path(state.repo)
        try:
            box = SandboxSpec(wt, gitops.common_dir(repo), tmp_dir(state.auto_id), repo, blocked_ports(cfg.backends))
            tests = run_tests(state.test, box, timeout_s, folder / "logs" / "tests.log")
        except DelegateError as exc:  # the listener scan failed: no tests rather than tests with open ports
            tests = TestOutcome(None, None, "", str(exc))
    tests_text = "not run" if tests is None else ("passed" if tests.passed else f"failed:\n```\n{tests.tail}\n```")
    diff = gitops.diff(wt, state.base_commit, gitops.rev_parse(wt), MAX_DIFF_CHARS)
    view = _final_view(cfg, state, diff, tests_text, timeout_s, env, budget)
    truncated = diff.endswith(gitops.TRUNCATED)  # the review saw part of it: never ok without a human
    cut = (f"дифф для финального ревью обрезан до {MAX_DIFF_CHARS} символов: читай целиком",) if truncated else ()
    notes = (*state.notes, *cut)
    reviewed = replace(state, notes=notes, tests_passed=tests.passed if tests else None,
                       test_tail=tests.tail if tests and not tests.passed else "",
                       final_verdict=view.verdict, final_summary=view.summary, claude_calls=budget.used)
    status = _status(reviewed, tests, view.verdict)
    return _finish(reviewed, "needs_human" if truncated and status in ("ok", "unverified") else status)


def _load_plan(auto_id: str) -> tuple[PlannedTask, ...] | None:
    path = run_dir(auto_id) / "plan.json"
    if not path.is_file():
        return None
    try:
        return tuple(decode(PlannedTask, item) for item in json.loads(path.read_text(encoding="utf-8")))
    except (ValueError, TypeError, OSError) as exc:
        raise DelegateError(f"{path}: повреждён plan.json ({exc})") from exc


def _drive(cfg: ClusterConfig, state: AutoState, calls: ClaudeBudget, max_parallel: int, timeout_s: int,
           env: Mapping[str, str]) -> AutoState:
    """Plan (unless a saved plan exists), run the tasks not settled yet, then the final check."""
    try:
        plan = _load_plan(state.auto_id)
        if plan is None and state.direct:
            raise DelegateError("прямая цель без plan.json: запуск повреждён, поставь цель заново")
        if plan is None:
            state, brief = _scout_goal(cfg, state, timeout_s, env)
            calls.spend(1)  # the plan always runs
            plan = _plan(cfg, state, brief, timeout_s, env)
            state = replace(state, claude_calls=calls.used)
            save_auto(state)  # plan.json exists now: a resume must see that it was paid for
        settled = {task.id: task for task in state.tasks}
        state = execute(cfg, replace(state, claude_calls=calls.used), plan, max_parallel, timeout_s, env, calls, settled)
        return _final(cfg, state, timeout_s, env, calls)
    except PlanError as exc:
        return _finish(replace(load_auto(state.auto_id), claude_calls=calls.used), "error", f"план: {exc}")
    except DelegateError as exc:
        return _finish(replace(load_auto(state.auto_id), claude_calls=calls.used), "error", str(exc))
    except (Interrupted, KeyboardInterrupt) as exc:  # Ctrl-C/SIGTERM: resumable, then let the CLI report it
        _finish(replace(load_auto(state.auto_id), claude_calls=calls.used), "error", f"{INTERRUPTED}: {type(exc).__name__}")
        raise
    except BaseException as exc:  # a bug: never resumed (it would fail the same way), the CLI shows the trace
        _finish(replace(load_auto(state.auto_id), claude_calls=calls.used), "error", f"сбой: {type(exc).__name__}: {exc}")
        raise


def run_auto(cfg: ClusterConfig, repo: Path, goal: str, test: str | None, max_parallel: int, timeout_s: int,
             env: Mapping[str, str], budget: int = DEFAULT_BUDGET, auto_id: str | None = None,
             direct: DirectTask | None = None) -> AutoState:
    """`auto_id` lets the autopilot record the id in its goal before any work starts. `direct`: the goal
    is one ready task (spec + scope), run without scout, planner or a separate final review."""
    try:
        plan = direct_plan(goal, test, direct) if direct is not None else None
    except PlanError as exc:
        raise DelegateError(str(exc)) from exc
    auto_id = auto_id or new_auto_id()
    calls = ClaudeBudget(budget)
    with run_lock(auto_id):
        return _drive(cfg, _setup(repo, auto_id, goal, test, budget, plan), calls, max_parallel, timeout_s, env)


def resumable(state: AutoState) -> bool:
    """Still 'running' with no live process (killed, power loss) or stopped by a signal."""
    if state.phase == "running":
        return True
    return state.phase == "done" and state.status == "error" and (state.error or "").startswith(INTERRUPTED)


def resume_auto(cfg: ClusterConfig, auto_id: str, max_parallel: int, timeout_s: int,
                env: Mapping[str, str]) -> AutoState:
    """Settled tasks (merged or failed) are kept; tasks that were in flight run again from the branch tip."""
    with run_lock(auto_id):  # a live auto process holds it: never resume under it
        state = load_auto(auto_id)
        if not resumable(state):
            raise DelegateError(f"запуск {auto_id} завершён ({state.status}), продолжать нечего")
        if not Path(state.worktree).is_dir():
            raise DelegateError(f"запуск {auto_id}: нет worktree {state.worktree}")
        calls = ClaudeBudget(state.budget or DEFAULT_BUDGET)
        calls.spend(state.claude_calls)
        state = replace(state, phase="running", status=None, error=None, ended_at=None,
                        notes=(*state.notes, "продолжен после сбоя"))
        save_auto(state)
        return _drive(cfg, state, calls, max_parallel, timeout_s, env)
