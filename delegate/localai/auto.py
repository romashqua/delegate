"""`delegate auto`: a local scout briefs the goal, Claude (subscription) plans tasks from the brief,
the cluster runs them concurrently, results are merged into local-ai/auto-<id>, the full test suite
runs in the sandbox and Claude reviews the integrated diff."""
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
from .claude_cli import READ_TOOLS, ClaudeReply, architect_argv, architect_env, find_claude, run_claude
from .claude_settings import architect_settings, write_settings
from .config import ClusterConfig
from .errors import DelegateError
from .paths import tmp_dir, worktrees_dir
from .plan import MAX_TASKS, PlanError, PlannedTask, parse_plan
from .procs import write_private
from .prompts import FINAL_REVIEW_SYSTEM, PLAN_SYSTEM, final_review_task, plan_task, scout_task
from .sandbox import SandboxSpec, TestOutcome, run_tests
from .sandbox_policy import local_ports
from .scout import scout_brief
from .stages import MAX_DIFF_CHARS
from .state import new_run_id, run_dir, run_lock

MAX_PARALLEL = 8


def _finish(state: AutoState, status: str, error: str | None = None) -> AutoState:
    final = replace(state, status=status, error=error, phase="done", ended_at=time.time())
    save_auto(final)
    return final


def _setup(repo: Path, auto_id: str, goal: str, test: str | None) -> AutoState:
    base_commit = gitops.rev_parse(repo)
    base_ref = gitops.current_branch(repo) or base_commit
    wt, branch = worktrees_dir() / auto_id, f"local-ai/{auto_id}"
    gitops.worktree_add(repo, wt, branch, base_commit)
    state = AutoState(auto_id, str(repo), goal, test, branch, str(wt), base_commit, base_ref, (), "running", None,
                      None, "", None, "", (), None, time.time(), None)
    save_auto(state)
    return state


def _scout_goal(cfg: ClusterConfig, state: AutoState, timeout_s: int, env: Mapping[str, str]) -> tuple[AutoState, str]:
    folder = run_dir(state.auto_id)
    probes = probe_all([b for b in cfg.backends if not b.cloud], cloud_allowed=False)
    view, brief = scout_brief(cfg, probes, Path(state.worktree), scout_task(state.goal, (), ()), state.auto_id,
                              timeout_s, env, folder / "logs", folder / "brief.md")
    note = () if view.ok else (f"разведка не удалась, Claude планирует сам: {view.error}",)
    scouted = replace(state, scout=view, notes=(*state.notes, *note))
    save_auto(scouted)
    return scouted, brief


def _claude(cfg: ClusterConfig, state: AutoState, system: str, prompt: str, label: str, timeout_s: int,
            env: Mapping[str, str]) -> ClaudeReply:
    wt, folder = Path(state.worktree), run_dir(state.auto_id)
    settings = write_settings(folder / "architect-settings.json", architect_settings(wt, None))
    argv = architect_argv(find_claude(cfg.claude_bin), settings, system, READ_TOOLS)
    return run_claude(argv, architect_env(env), wt, prompt, timeout_s, folder / "logs" / f"{label}.log")


def _plan(cfg: ClusterConfig, state: AutoState, brief: str, timeout_s: int,
          env: Mapping[str, str]) -> tuple[PlannedTask, ...]:
    reply = _claude(cfg, state, PLAN_SYSTEM, plan_task(state.goal, state.test, MAX_TASKS, brief), "plan", timeout_s, env)
    if not reply.ok:
        raise PlanError(f"Claude не составил план: {reply.error}")
    plan = parse_plan(reply.text)
    write_private(run_dir(state.auto_id) / "plan.json", json.dumps([asdict(t) for t in plan], ensure_ascii=False, indent=1))
    return plan


def _status(state: AutoState, tests: TestOutcome | None, verdict: str) -> str:
    if tests is not None and tests.passed is not True:
        return "tests_failed"
    if verdict != "approve" or any(not t.merged for t in state.tasks):
        return "needs_human"
    return "ok" if state.test else "unverified"


def _final(cfg: ClusterConfig, state: AutoState, timeout_s: int, env: Mapping[str, str]) -> AutoState:
    if not any(t.merged for t in state.tasks):
        return _finish(replace(state, notes=(*state.notes, "ни одна задача не влита")), "needs_human")
    wt, folder = Path(state.worktree), run_dir(state.auto_id)
    tests = None
    if state.test:
        repo = Path(state.repo)
        box = SandboxSpec(wt, gitops.common_dir(repo), tmp_dir(state.auto_id), repo, local_ports(cfg.backends))
        tests = run_tests(state.test, box, timeout_s, folder / "logs" / "tests.log")
    tests_text = "not run" if tests is None else ("passed" if tests.passed else f"failed:\n```\n{tests.tail}\n```")
    diff = gitops.diff(wt, state.base_commit, gitops.rev_parse(wt), MAX_DIFF_CHARS)
    view = parse_arbiter(_claude(cfg, state, FINAL_REVIEW_SYSTEM, final_review_task(state.goal, diff, tests_text),
                                 "final-review", timeout_s, env))
    reviewed = replace(state, tests_passed=tests.passed if tests else None,
                       test_tail=tests.tail if tests and not tests.passed else "",
                       final_verdict=view.verdict, final_summary=view.summary)
    return _finish(reviewed, _status(reviewed, tests, view.verdict))


def run_auto(cfg: ClusterConfig, repo: Path, goal: str, test: str | None, max_parallel: int, timeout_s: int,
             env: Mapping[str, str]) -> AutoState:
    auto_id = f"auto-{new_run_id()}"
    with run_lock(auto_id):
        state = _setup(repo, auto_id, goal, test)
        try:
            state, brief = _scout_goal(cfg, state, timeout_s, env)
            plan = _plan(cfg, state, brief, timeout_s, env)
            state = execute(cfg, state, plan, max_parallel, timeout_s, env)
            return _final(cfg, state, timeout_s, env)
        except PlanError as exc:
            return _finish(load_auto(auto_id), "error", f"план: {exc}")
        except DelegateError as exc:
            return _finish(load_auto(auto_id), "error", str(exc))
        except BaseException as exc:  # Ctrl-C/SIGTERM: record, then let the CLI report it
            _finish(load_auto(auto_id), "error", f"прервано: {type(exc).__name__}")
            raise
