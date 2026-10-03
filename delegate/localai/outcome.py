"""Status rules: when to send the worker another round, and the final status of a run."""
from __future__ import annotations

from .scope_rules import Scope
from .state import Round, RunState

OK_STATUSES = frozenset({"ok", "unverified"})
ARBITRABLE = frozenset({"ok", "unverified", "unreviewed", "review_concerns", "tests_failed", "timed_out"})
ARBITER_GOOD = frozenset({"approve", "fixed"})
# Local nodes are slow: a big task takes up to (1 + this) worker time limits, plus one fresh-session
# call when a stopped session cannot be resumed. Only a stopped round that committed something continues.
MAX_CONTINUATIONS = 2


def _worker_rounds(state: RunState) -> int:
    """Finished worker turns: a turn stopped at the time limit and its continuation count once."""
    return sum(1 for r in state.rounds if r.by == "worker" and not r.worker_timed_out)


def can_continue(state: RunState) -> bool:
    """Room for one more continuation of a worker stopped at the time limit (the stopped round is not
    in state.rounds yet)."""
    stopped = sum(1 for r in state.rounds if r.by == "worker" and r.worker_timed_out)
    return state.session_id is not None and stopped < MAX_CONTINUATIONS


def needs_fix(state: RunState, round_: Round) -> bool:
    """Another worker round only for problems the worker can fix: red tests or reviewer objections."""
    if not round_.worker_ok or round_.violations or (round_.commit is None and not round_.rechecked):
        return False  # a crashed worker gets no fix round: its session may be gone
    if _worker_rounds(state) > state.request.fix_rounds:
        return False
    if round_.tests_passed is False:
        return True
    return round_.review is not None and round_.review.verdict == "fix"


def effective_round(state: RunState) -> Round | None:
    """The last round that committed or rechecked something: its tests and review describe the branch tip."""
    return next((r for r in reversed(state.rounds) if r.commit or r.rechecked), None)


def _tested_tree_differs(state: RunState, current: Round) -> bool:
    """Gitignored files in scope were tested but not committed, or the tests changed scope files."""
    scope = Scope(state.request.scope, state.request.read)
    return bool(current.ignored) or any(scope.covers(p) for p in current.test_changes)


def final_status(state: RunState) -> tuple[str, str | None]:
    last = state.rounds[-1]
    if last.violations:
        return "scope_violation", None
    current = effective_round(state)
    if not last.worker_ok and (not last.worker_timed_out or current is None):
        return "error", last.worker_error or "исполнитель завершился с ошибкой"
    if current is None:
        return "no_changes", None
    status, error = _checked_status(state, current)
    if last.worker_timed_out and status in OK_STATUSES:  # unverified too: nothing checked it is complete
        return "timed_out", None  # stopped mid-edit: green checks are not enough, the arbiter decides
    return status, error


def _checked_status(state: RunState, current: Round) -> tuple[str, str | None]:
    request = state.request
    if request.test:
        if current.tests_passed is None:
            return "error", current.test_error or "тесты не запустились"
        if not current.tests_passed:
            return "tests_failed", None
    if request.reviewer != "none":
        if current.review is None or current.review.verdict == "error":
            return "unreviewed", None
        if current.review.verdict == "fix":
            return "review_concerns", None
    if not request.test or _tested_tree_differs(state, current):
        return "unverified", None
    return "ok", None


def status_after_arbiter(state: RunState, verdict: str, round_: Round) -> str:
    """Scope and tests are always re-checked after the arbiter; a failed arbiter is never ok."""
    if round_.violations:
        return "scope_violation"
    if verdict not in ARBITER_GOOD:
        return "needs_human"
    if state.request.test and round_.tests_passed is not True:
        return "needs_human"
    return "ok" if state.request.test else "unverified"
