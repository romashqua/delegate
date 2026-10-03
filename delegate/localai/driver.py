"""The run loop once a worker is at work: questions, rounds, fix rounds, then the arbiter and the end."""
from __future__ import annotations

import time
from dataclasses import replace

from .arbiter import arbitrate
from .claude_cli import ClaudeReply, extract_question
from .errors import DelegateError
from .outcome import ARBITRABLE, can_continue, final_status, needs_fix
from .prompts import worker_feedback
from .questions import handle_question
from .stages import call_worker, continue_worker, finish_round
from .state import RunState, load_state, save_state
from .workspace import RunContext


def finish(state: RunState, status: str, error: str | None = None) -> RunState:
    phase = "question" if status == "question" else "done"
    final = replace(state, status=status, error=error, phase=phase, ended_at=None if phase == "question" else time.time())
    save_state(final)
    return final


def fail(run_id: str, message: str) -> RunState | None:
    """A failure or interrupt mid-run: the last saved state ends as error instead of 'running'."""
    try:
        state = load_state(run_id)
    except DelegateError:
        return None  # nothing was saved yet
    return finish(state, "error", message)


def drive(ctx: RunContext, state: RunState, reply: ClaudeReply) -> tuple[RunState, str, str | None]:
    """Worker rounds until done; returns the state, the pre-arbiter status and an error text.
    A worker stopped at the time limit continues its session (outcome.MAX_CONTINUATIONS times); the
    stopped round is tested but not reviewed, the continuation rechecks the branch tip."""
    while True:
        state = replace(state, session_id=reply.session_id or state.session_id)
        question = extract_question(reply.text) if reply.ok else None
        if question:
            step = handle_question(ctx, state, question)
            if step.stop:
                return step.state, step.stop, None
            state, reply = step.state, step.reply
            continue
        resumed = bool(state.rounds) and state.rounds[-1].worker_timed_out  # also after `delegate answer`
        more = reply.timed_out and can_continue(state)
        state, round_ = finish_round(ctx, state, reply, by="worker", review=not more, recheck=resumed)
        if more and round_.commit and not round_.violations:  # no progress (a hung backend): stop here
            state, reply = continue_worker(ctx, state, round_)
            continue
        if not needs_fix(state, round_):
            break
        reply = call_worker(ctx, state, worker_feedback(round_), f"worker-{len(state.rounds)}")
    status, error = final_status(state)
    return state, status, error


def conclude(ctx: RunContext, state: RunState, status: str, error: str | None) -> RunState:
    """The arbiter runs after the worker slot is released: it needs Claude, not the backend."""
    if state.request.arbiter == "claude" and status in ARBITRABLE:
        state, status = arbitrate(ctx, state)
        error = None
    return finish(state, status, error)
