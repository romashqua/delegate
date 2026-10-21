"""ASK_ARCHITECT handling: stop for the live session, or let Claude (subscription) answer."""
from __future__ import annotations

from dataclasses import dataclass, replace
from pathlib import Path

from .claude_cli import ANSWER_MODEL, JUDGE_EFFORT, READ_TOOLS, ClaudeReply, architect_argv, architect_env, run_claude
from .claude_settings import architect_settings, write_settings
from .prompts import ARCHITECT_ANSWER_SYSTEM, architect_answer, worker_answer
from .stages import call_worker
from .state import QA, RunState, save_state
from .workspace import RunContext

MAX_QUESTIONS = 3
MAX_ANSWER_CHARS = 4000


@dataclass(frozen=True)
class QuestionStep:
    state: RunState
    reply: ClaudeReply | None  # the worker's next reply when the run continues
    stop: str | None  # final status when the run stops here


def _ask_claude(ctx: RunContext, state: RunState, question: str) -> ClaudeReply:
    wt = Path(state.worktree)
    settings = write_settings(ctx.run_dir / "architect-settings.json", architect_settings(wt, None))
    argv = architect_argv(ctx.claude_bin, settings, ARCHITECT_ANSWER_SYSTEM, READ_TOOLS, effort=JUDGE_EFFORT,
                         model_name=ANSWER_MODEL)
    log = ctx.run_dir / "logs" / f"architect-q{len(state.questions)}.log"
    return run_claude(argv, architect_env(ctx.env), wt, architect_answer(state.request.spec, question),
                      state.request.timeout_s, log)


def _pending(state: RunState, question: str, note: str | None = None) -> RunState:
    notes = (*state.notes, note) if note else state.notes
    return replace(state, questions=(*state.questions, QA(question, None, None)), notes=notes)


def handle_question(ctx: RunContext, state: RunState, question: str) -> QuestionStep:
    if len(state.questions) >= MAX_QUESTIONS:
        note = f"исполнитель задал больше {MAX_QUESTIONS} вопросов"
        return QuestionStep(_pending(state, question, note), None, "needs_human")
    if state.request.questions == "session":
        return QuestionStep(replace(_pending(state, question), phase="question"), None, "question")
    reply = _ask_claude(ctx, state, question)
    answer = reply.text.strip()[:MAX_ANSWER_CHARS]
    if not reply.ok or not answer:
        note = f"Claude не ответил на вопрос: {reply.error or 'пустой ответ'}"
        return QuestionStep(replace(_pending(state, question, note), phase="question"), None, "question")
    answered = replace(state, questions=(*state.questions, QA(question, answer, "claude")))
    save_state(answered)
    worker_reply = call_worker(ctx, answered, worker_answer(answer), f"worker-a{len(answered.questions)}")
    return QuestionStep(answered, worker_reply, None)


def record_answer(state: RunState, answer: str) -> RunState:
    """`delegate answer`: fill the pending question asked in session mode."""
    last = state.questions[-1]
    return replace(state, questions=(*state.questions[:-1], QA(last.q, answer, "architect")), phase="running")
