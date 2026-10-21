"""Claude (subscription) as arbiter in autonomous mode: reviews the branch, may fix files inside the
scope, and returns approve | fixed | reject. Scope check, commit and tests always run afterwards."""
from __future__ import annotations

import re
from dataclasses import replace
from pathlib import Path

from . import gitops
from .claude_cli import ANSWER_MODEL, ARBITER_TOOLS, JUDGE_EFFORT, ClaudeReply, architect_argv, architect_env, run_claude
from .claude_settings import architect_settings, write_settings
from .outcome import effective_round, status_after_arbiter
from .prompts import ARBITER_SYSTEM, arbiter_task, tests_summary
from .stages import MAX_DIFF_CHARS, finish_round
from .state import ArbiterView, RunState, save_state
from .workspace import RunContext

VERDICT = re.compile(r"VERDICT:\s*[*_`]*\s*(approve|fixed|reject)\b", re.IGNORECASE)
MAX_SUMMARY_CHARS = 1500


def parse_arbiter(reply: ClaudeReply) -> ArbiterView:
    if not reply.ok:
        return ArbiterView("error", (reply.error or "")[:MAX_SUMMARY_CHARS])
    matches = VERDICT.findall(reply.text)
    verdict = matches[-1].lower() if matches else "unknown"
    return ArbiterView(verdict, reply.text[-MAX_SUMMARY_CHARS:])


def _prompt(state: RunState) -> str:
    current = effective_round(state)
    diff = gitops.diff(Path(state.worktree), state.base_commit, state.head, MAX_DIFF_CHARS)
    issues = current.review.issues if current and current.review else ()
    tests = tests_summary(current) if current else "not run"
    workers = [r for r in state.rounds if r.by == "worker"]
    stopped = bool(workers) and workers[-1].worker_timed_out
    return arbiter_task(state.request.spec, state.request.scope, diff, tests, issues, stopped)


def arbitrate(ctx: RunContext, state: RunState) -> tuple[RunState, str]:
    wt = Path(state.worktree)
    settings = write_settings(ctx.run_dir / "arbiter-settings.json", architect_settings(wt, ctx.scope))
    argv = architect_argv(ctx.claude_bin, settings, ARBITER_SYSTEM, ARBITER_TOOLS, effort=JUDGE_EFFORT,
                          model_name=ANSWER_MODEL)
    reply = run_claude(argv, architect_env(ctx.env), wt, _prompt(state), state.request.timeout_s,
                       ctx.run_dir / "logs" / "arbiter.log")
    view = parse_arbiter(reply)
    checked, round_ = finish_round(ctx, state, reply, by="arbiter", force_tests=True, review=False)
    updated = replace(checked, arbiter=view)
    save_state(updated)
    return updated, status_after_arbiter(updated, view.verdict, round_)
