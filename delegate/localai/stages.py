"""One round after the worker (or the arbiter) stopped: integrity and scope check, commit to the run
branch, sandboxed tests (then Docker integration tests), cross-review. Nothing is committed when the round
violates the scope."""
from __future__ import annotations

import os
import time
import uuid
from dataclasses import replace
from pathlib import Path

from . import gitops, test_guard
from .claude_cli import ClaudeReply, run_claude, worker_argv, worker_env
from .errors import DelegateError
from .integration import run_integration
from .paths import tmp_dir
from .prompts import tests_summary, worker_continue, worker_system
from .review import Review, cross_review
from .sandbox import TestOutcome, run_tests
from .sandbox_policy import tool_env
from .scope import check_scope, snapshot
from .slots import SlotTimeout, Ticket, capacity, hold_slot
from .state import Round, RunState, save_state
from .worker_test import run_test_box
from .workspace import RunContext

MAX_DIFF_CHARS = 60_000


def call_worker(ctx: RunContext, state: RunState, prompt: str, label: str, new_session: bool = False) -> ClaudeReply:
    """`new_session`: start the session named by state.session_id instead of resuming it."""
    if ctx.worker is None or ctx.worker_key is None:
        raise DelegateError(f"у запуска {state.run_id} нет исполнителя на кластере")
    request = state.request
    system = worker_system(request.scope, request.read, request.test, ctx.test_wrapper, request.integration)
    if new_session:
        argv = worker_argv(ctx.claude_bin, ctx.settings, system, session_id=state.session_id)
    else:
        argv = worker_argv(ctx.claude_bin, ctx.settings, system, resume=state.session_id)
    tools = tool_env(tmp_dir(state.run_id))
    env = worker_env(ctx.env, ctx.worker, ctx.worker_key, ctx.config_dir, request.timeout_s, tools)
    log = ctx.run_dir / "logs" / f"{label}.log"
    return run_claude(argv, env, Path(state.worktree), prompt, request.timeout_s, log)


def start_session(state: RunState) -> RunState:
    """Name the worker session before the first call: a worker killed at the time limit returns no id."""
    started = replace(state, session_id=str(uuid.uuid4()))
    save_state(started)
    return started


def continue_worker(ctx: RunContext, state: RunState, round_: Round) -> tuple[RunState, ClaudeReply]:
    """Resume a worker stopped at the time limit. A session that cannot be resumed (killed mid-write)
    is replaced by a fresh one: the prompt repeats the spec and the edits are already committed."""
    prompt = worker_continue(state.request.spec, round_)
    label = f"worker-c{len(state.rounds)}"
    reply = call_worker(ctx, state, prompt, label)
    if reply.ok or reply.timed_out:
        return state, reply
    fresh = start_session(state)
    return fresh, call_worker(ctx, fresh, prompt, f"{label}-new", new_session=True)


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


def _weakened_tests(state: RunState, wt: Path, changed: tuple[str, ...]) -> tuple[str, ...]:
    """Deleted test files, removed test functions, added skips in this round (unless the step allows it)."""
    if state.request.allow_test_removal:
        return ()
    return test_guard.check_tests(
        (p, _old_text(wt, state.head, p), _new_text(wt / p)) for p in changed
    )


def _old_text(wt: Path, rev: str, path: str) -> str | None:
    old = gitops.show_file(wt, rev, path)
    return old.decode("utf-8", errors="replace") if old is not None else None


def _new_text(path: Path) -> str | None:
    """Current worktree text; None when the file is gone (a deleted or replaced test file)."""
    if path.is_file() and not path.is_symlink():
        return path.read_text(encoding="utf-8", errors="replace")
    return None


def _tests(ctx: RunContext, state: RunState, index: int) -> TestOutcome:
    try:
        box = run_test_box(state, ctx.backends)
    except DelegateError as exc:  # the listener scan failed: no tests rather than tests with open ports
        return TestOutcome(None, None, "", str(exc))
    log = ctx.run_dir / "logs" / f"tests-{index}.log"
    return run_tests(state.request.test or "", box, state.request.timeout_s, log)


def _checks(ctx: RunContext, state: RunState, index: int) -> tuple[TestOutcome, bool | None]:
    """The test step, then (only after it is green) the Docker integration step. The returned outcome is the one
    that decides the round: integration's when it ran, so needs_fix and final_status need no changes."""
    tests = _tests(ctx, state, index)
    if tests.passed is not True or not state.request.integration:
        return tests, None
    log = ctx.run_dir / "logs" / f"integration-{index}.log"
    request = state.request
    outcome = run_integration(request.integration, Path(state.worktree), tmp_dir(state.run_id), request.timeout_s, log)
    return outcome, outcome.passed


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
                 review: bool = True, recheck: bool = False) -> tuple[RunState, Round]:
    """`recheck`: test and review the branch tip even when this round committed nothing (a continuation
    that found the work done). `review=False` skips the review of a round that will be continued. The step's
    Docker integration tests run after a green test and decide the round's test verdict when they do."""
    started = time.monotonic()
    wt = Path(state.worktree)
    blank = Round(len(state.rounds), by, reply.ok, reply.error, (), (), (), None, None, "", None, None, reply.seconds,
                  worker_timed_out=reply.timed_out)
    violations = _integrity(state)
    if violations:
        return _stopped(state, replace(blank, violations=violations))
    check, _ = check_scope(ctx.scope, wt, dict(state.baseline), dict(state.read_hashes))
    if check.violations:
        return _stopped(state, replace(blank, violations=check.violations))
    weakened = _weakened_tests(state, wt, check.changed)
    if weakened:
        return _stopped(state, replace(blank, violations=weakened))
    commit = gitops.commit_paths(wt, check.changed, f"local-ai {state.run_id}: {by} round {blank.index}")
    head = commit or state.head
    rechecked = recheck and not commit and head != state.base_commit
    checked = bool(commit) or rechecked
    before_tests = snapshot(wt, ctx.scope.artifacts)
    run_checks = bool(state.request.test) and (checked or force_tests)
    tests, integration_passed = _checks(ctx, state, blank.index) if run_checks else (None, None)
    after_tests = snapshot(wt, ctx.scope.artifacts) if tests else before_tests
    round_ = replace(
        blank, changed=check.changed, ignored=check.ignored, commit=commit,
        tests_passed=tests.passed if tests else None,
        test_tail=tests.tail if tests and not tests.passed else "", test_error=tests.error if tests else None,
        test_changes=_diff_keys(before_tests, after_tests), rechecked=rechecked,
        integration_passed=integration_passed,
    )
    if review and checked:
        round_ = replace(round_, review=_review(ctx, state, head, round_))
    round_ = replace(round_, seconds=round(reply.seconds + time.monotonic() - started, 1))
    # Test by-products become the next baseline (they are reported in test_changes, not blamed on the worker).
    updated = replace(state, head=head, baseline=tuple(sorted(after_tests.items())), rounds=(*state.rounds, round_))
    save_state(updated)
    return updated, round_
