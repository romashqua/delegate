"""Status rules: when to send the worker another round, and the final status of a run."""
from __future__ import annotations

from .scope_rules import Scope
from .state import Round, RunState

OK_STATUSES = frozenset({"ok", "unverified"})
ARBITRABLE = frozenset({"ok", "unverified", "unreviewed", "review_concerns", "tests_failed"})
ARBITER_GOOD = frozenset({"approve", "fixed"})


def _worker_rounds(state: RunState) -> int:
    return sum(1 for r in state.rounds if r.by == "worker")


def needs_fix(state: RunState, round_: Round) -> bool:
    """Another worker round only for problems the worker can fix: red tests or reviewer objections."""
    if not round_.worker_ok or round_.violations or round_.commit is None:
        return False  # a crashed or timed-out worker gets no fix round: its session may be gone
    if _worker_rounds(state) > state.request.fix_rounds:
        return False
    if round_.tests_passed is False:
        return True
    return round_.review is not None and round_.review.verdict == "fix"


def effective_round(state: RunState) -> Round | None:
    """The last round that committed something: its tests and review describe the branch tip."""
    return next((r for r in reversed(state.rounds) if r.commit), None)


def _tested_tree_differs(state: RunState, current: Round) -> bool:
    """Gitignored files in scope were tested but not committed, or the tests changed scope files."""
    scope = Scope(state.request.scope, state.request.read)
    return bool(current.ignored) or any(scope.covers(p) for p in current.test_changes)


def final_status(state: RunState) -> tuple[str, str | None]:
    last = state.rounds[-1]
    if last.violations:
        return "scope_violation", None
    if not last.worker_ok:  # killed mid-edit: never ok, even with green tests
        return "error", last.worker_error or "исполнитель завершился с ошибкой"
    current = effective_round(state)
    if current is None:
        return "no_changes", None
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
