"""Claude (subscription) calls allowed per autopilot goal. The plan and the final review always run, except
for a direct goal (no plan; no final review when its arbiter approved the diff untouched). A task
is launched with Claude (questions, arbiter) only while the budget has room, and a takeover only if it fits,
so the overshoot is bounded by the tasks already in flight (each makes at most MAX_QUESTIONS answers and one
arbiter call)."""
from __future__ import annotations

import threading

from .state import RunState

DEFAULT_BUDGET = 20  # plan + final review + an arbiter or a takeover per task
FINAL_REVIEW_RESERVE = 1


class ClaudeBudget:
    """Shared by the task threads of one auto run; the lock keeps check-and-spend atomic."""

    def __init__(self, limit: int, reserve: int = FINAL_REVIEW_RESERVE) -> None:
        if limit < 1:
            raise ValueError("бюджет вызовов Claude — от 1")
        self.limit = limit
        self._reserve = reserve
        self._used = 0
        self._lock = threading.Lock()

    @property
    def used(self) -> int:
        with self._lock:
            return self._used

    def spend(self, calls: int) -> None:
        """Calls that already happened (or must happen) are recorded even past the limit."""
        with self._lock:
            self._used += calls

    def has_room(self) -> bool:
        with self._lock:
            return self._used + self._reserve < self.limit

    def try_spend(self, calls: int) -> bool:
        with self._lock:
            if self._used + calls + self._reserve > self.limit:
                return False
            self._used += calls
            return True


def claude_calls(state: RunState) -> int:
    """Claude calls a finished run made: answered questions, the arbiter and takeover rounds."""
    answers = sum(1 for qa in state.questions if qa.by == "claude")
    rounds = sum(1 for r in state.rounds if r.by == "claude")
    return answers + (1 if state.arbiter is not None else 0) + rounds
