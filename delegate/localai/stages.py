"""One round after the worker (or the arbiter) stopped: integrity and scope check, commit to the run
branch, sandboxed tests, cross-review. Nothing is committed when the round violates the scope."""
from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

from . import gitops
from .claude_cli import ClaudeReply, run_claude, worker_argv, worker_env
from .errors import DelegateError
from .paths import tmp_dir
from .prompts import tests_summary, worker_system
from .review import Review, cross_review
from .sandbox import SandboxSpec, TestOutcome, run_tests
from .sandbox_policy import local_ports, tool_env
from .scope import check_scope, snapshot
from .slots import SlotTimeout, Ticket, capacity, hold_slot
from .state import Round, RunState, save_state
from .workspace import RunContext

MAX_DIFF_CHARS = 60_000


def call_worker(ctx: RunContext, state: RunState, prompt: str, label: str) -> ClaudeReply:
    if ctx.worker is None or ctx.worker_key is None:
        raise DelegateError(f"у запуска {state.run_id} нет исполнителя на кластере")
    request = state.request
    system = worker_system(request.scope, request.read, request.test)
    argv = worker_argv(ctx.claude_bin, ctx.settings, system, resume=state.session_id)
    tools = tool_env(tmp_dir(state.run_id))
    env = worker_env(ctx.env, ctx.worker, ctx.worker_key, ctx.config_dir, request.timeout_s, tools)
    log = ctx.run_dir / "logs" / f"{label}.log"
    return run_claude(argv, env, Path(state.worktree), prompt, request.timeout_s, log)


def _integrity(state: RunState) -> tuple[str, ...]:
    """The worker must not have rewritten .git, committed, or switched branches."""
    wt = Path(state.worktree)
    try:
        gitops.verify_gitfile(wt, state.gitfile)
    except DelegateError as exc:
        return (f".git: {exc}",)
    if gitops.rev_parse(wt) != state.head or gitops.current_branch(wt) != state.branch:
        return ("HEAD: исполнитель сделал коммит или сменил ветку",)
    return ()


def _tests(ctx: RunContext, state: RunState, index: int) -> TestOutcome:
    box = SandboxSpec(Path(state.worktree), ctx.git_dir, tmp_dir(state.run_id), Path(state.request.repo),
                  local_ports(ctx.backends))
    log = ctx.run_dir / "logs" / f"tests-{index}.log"
    return run_tests(state.request.test or "", box, state.request.timeout_s, log)


def _review(ctx: RunContext, state: RunState, head: str, round_: Round) -> Review | None:
    """Cross-review inside the reviewer's review slot, so it never competes with another review or ask."""
    reviewer, key = ctx.reviewer, ctx.reviewer_key
    if reviewer is None or key is None:
        return None
    timeout = state.request.timeout_s
    ticket = Ticket(state.run_id, state.request.repo, "review", (reviewer.name,), os.getpid(), time.time(), "review")
    diff = gitops.diff(Path(state.worktree), state.base_commit, head, MAX_DIFF_CHARS)
    try:
        with hold_slot(capacity(ctx.backends, "review"), (reviewer.name,), "review", ticket, max_wait_s=timeout):
            return cross_review(reviewer, key, state.request.spec, diff, tests_summary(round_), timeout)
    except SlotTimeout:
        return Review("error", (f"ревьюер {reviewer.name} занят дольше {timeout} с",), reviewer.name, reviewer.model)


def _diff_keys(before: dict[str, str], after: dict[str, str]) -> tuple[str, ...]:
    return tuple(sorted(p for p in before.keys() | after.keys() if before.get(p) != after.get(p)))


def _stopped(state: RunState, round_: Round) -> tuple[RunState, Round]:
    stopped = replace(state, rounds=(*state.rounds, round_))
    save_state(stopped)
    return stopped, round_


def finish_round(ctx: RunContext, state: RunState, reply: ClaudeReply, by: str, force_tests: bool = False,
                 review: bool = True) -> tuple[RunState, Round]:
    started = time.monotonic()
    wt = Path(state.worktree)
    blank = Round(len(state.rounds), by, reply.ok, reply.error, (), (), (), None, None, "", None, None, reply.seconds)
    violations = _integrity(state)
    if violations:
        return _stopped(state, replace(blank, violations=violations))
    check, _ = check_scope(ctx.scope, wt, dict(state.baseline), dict(state.read_hashes))
    if check.violations:
        return _stopped(state, replace(blank, violations=check.violations))
    commit = gitops.commit_paths(wt, check.changed, f"local-ai {state.run_id}: {by} round {blank.index}")
    head = commit or state.head
    before_tests = snapshot(wt, ctx.scope.artifacts)
    tests = _tests(ctx, state, blank.index) if state.request.test and (commit or force_tests) else None
    after_tests = snapshot(wt, ctx.scope.artifacts) if tests else before_tests
    round_ = replace(
        blank, changed=check.changed, ignored=check.ignored, commit=commit,
        tests_passed=tests.passed if tests else None,
        test_tail=tests.tail if tests and not tests.passed else "", test_error=tests.error if tests else None,
        test_changes=_diff_keys(before_tests, after_tests),
    )
    if review and commit:
        round_ = replace(round_, review=_review(ctx, state, head, round_))
    round_ = replace(round_, seconds=round(reply.seconds + time.monotonic() - started, 1))
    # Test by-products become the next baseline (they are reported in test_changes, not blamed on the worker).
    updated = replace(state, head=head, baseline=tuple(sorted(after_tests.items())), rounds=(*state.rounds, round_))
    save_state(updated)
    return updated, round_
