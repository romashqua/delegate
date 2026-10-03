"""Claude (subscription) takes over a task the cluster failed: a fresh worktree from the same base,
Claude edits and creates files inside the scope (no commands), then the usual scope check, commit and
sandboxed tests. Red tests get one more attempt with the test tail; a scope violation is never retried."""
from __future__ import annotations

import secrets
from dataclasses import replace
from pathlib import Path
from typing import Callable, Mapping

from .claude_cli import ARCHITECT_MODEL, TAKEOVER_TOOLS, architect_argv, architect_env, run_claude
from .claude_settings import takeover_settings, write_settings
from .config import ClusterConfig
from .driver import finish
from .outcome import effective_round, final_status
from .pipeline import create_safely, guarded
from .prompts import TAKEOVER_SYSTEM, takeover_task
from .scope_rules import Scope
from .stages import finish_round
from .state import RunRequest, RunState, Target, new_run_id, run_dir, run_lock, save_state
from .workspace import claude_context

TAKEOVER_ATTEMPTS = 2
MAX_FAILURE_CHARS = 4000
CLAUDE_TARGET = Target("claude", ARCHITECT_MODEL)
NO_TEST = "Claude подхватил задачу без теста: без проверки не вливается, нужен человек"


def failure_summary(failed: RunState) -> str:
    """What the cluster attempt left behind, so Claude does not repeat it."""
    lines = [f"status: {failed.status}"]
    lines += [f"error: {failed.error}"] if failed.error else []
    lines += [f"note: {note}" for note in failed.notes[-3:]]
    last, current = (failed.rounds[-1] if failed.rounds else None), effective_round(failed)
    if last is not None and last.violations:
        lines.append("scope violations: " + "; ".join(last.violations))
    if current is not None and current.test_tail:
        lines.append(f"last test output:\n{current.test_tail}")
    if current is not None and current.review is not None and current.review.issues:
        lines.append("reviewer issues:\n" + "\n".join(f"- {issue}" for issue in current.review.issues))
    if failed.arbiter is not None:
        lines.append(f"arbiter ({failed.arbiter.verdict}): {failed.arbiter.summary}")
    return "\n".join(lines)[-MAX_FAILURE_CHARS:]


def resume_point(failed: RunState, base: str) -> str:
    """Claude finishes the cluster's committed work instead of redoing it. A run that ever left the scope
    or the git rules starts clean from `base`."""
    if any(r.violations for r in failed.rounds) or effective_round(failed) is None:
        return base
    return failed.head


def _attempts(cfg: ClusterConfig, state: RunState, failure: str, may_call: Callable[[], bool],
              env: Mapping[str, str], partial: bool) -> RunState:
    request, wt = state.request, Path(state.worktree)
    scope = Scope(request.scope, request.read, request.artifacts)
    settings = write_settings(run_dir(state.run_id) / "takeover-settings.json", takeover_settings(wt, scope))
    ctx = claude_context(cfg, state, settings, env)
    argv = architect_argv(ctx.claude_bin, settings, TAKEOVER_SYSTEM, TAKEOVER_TOOLS)
    tests: str | None = None
    marker = secrets.token_hex(8)
    for attempt in range(TAKEOVER_ATTEMPTS):
        if attempt and not may_call():
            state = replace(state, notes=(*state.notes, "бюджет Claude исчерпан: повторная попытка не запущена"))
            break
        prompt = takeover_task(request.spec, request.scope, request.read, failure, tests, marker, partial)
        reply = run_claude(argv, architect_env(ctx.env), wt, prompt, request.timeout_s,
                           ctx.run_dir / "logs" / f"takeover-{attempt}.log")
        state, round_ = finish_round(ctx, state, reply, by="claude", force_tests=True, review=False)
        if round_.violations or not reply.ok or round_.tests_passed is not False:
            break
        tests = round_.test_tail
    status, error = final_status(state)
    if status == "unverified":  # Claude wrote it from untrusted context and nothing checked it: a human merges
        return finish(state, "needs_human", NO_TEST)
    return finish(state, status, error)


def takeover_run(cfg: ClusterConfig, request: RunRequest, scope: Scope, env: Mapping[str, str], base: str,
                 failed: RunState, may_call: Callable[[], bool]) -> RunState:
    """The caller has already paid for the first attempt; `may_call` pays for each further one."""
    claude_request = replace(request, worker="claude", reviewer="none", fix_rounds=0, arbiter="session")
    run_id = new_run_id()
    start = resume_point(failed, base)
    partial = start != base
    note = (f"Claude подхватил задачу после {failed.run_id} ({failed.status})"
            + (", продолжая её ветку" if partial else ""))
    with run_lock(run_id):
        state = create_safely(run_id, claude_request, scope, (note,), start, copy_read=False)
        state = replace(state, worker=CLAUDE_TARGET)
        save_state(state)
        return guarded(run_id, lambda: _attempts(cfg, state, failure_summary(failed), may_call, env, partial))
