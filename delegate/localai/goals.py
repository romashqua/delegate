"""The autopilot's goal queue on disk (<state>/goals/<id>.json, 0600; directory 0700).

Every change runs under an exclusive flock on <root>/.lock, so two autopilots never take one goal.
No git, network or Claude here: autopilot.py runs the goals."""
from __future__ import annotations

import fcntl
import json
import os
import re
import secrets
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Callable, Iterator

from .budget import DEFAULT_BUDGET
from .codec import decode
from .errors import DelegateError
from .plan import DirectTask, PlanError, check_direct
from .procs import write_private

GOAL_ID = re.compile(r"^g-\d{8}-\d{6}-[0-9a-f]{6}$")
MAX_GOAL_CHARS = 20_000
MAX_BUDGET = 100
MAX_RESUMES = 2
STATUSES = ("queued", "running", "done", "failed", "cancelled")


class GoalError(DelegateError):
    """Invalid input or a damaged queue."""


@dataclass(frozen=True)
class Goal:
    id: str
    repo: str
    text: str
    test: str | None
    budget: int
    status: str
    created_at: float
    auto_id: str | None = None
    pid: int | None = None
    started_at: float | None = None
    ended_at: float | None = None
    result: str | None = None
    resumes: int = 0
    error: str | None = None
    direct: DirectTask | None = None  # the goal is one ready task: no scout, plan or final review


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _validated(repo: Path, text: str, test: str | None, budget: int) -> tuple[str, str, str | None]:
    root = repo.resolve()
    if not root.is_dir():
        raise GoalError(f"нет каталога репозитория {repo}")
    body = text.strip()
    if not body or len(body) > MAX_GOAL_CHARS:
        raise GoalError(f"цель: непустой текст до {MAX_GOAL_CHARS} символов")
    if isinstance(budget, bool) or not isinstance(budget, int) or not 1 <= budget <= MAX_BUDGET:
        raise GoalError(f"бюджет: от 1 до {MAX_BUDGET} вызовов Claude")
    return str(root), body, (test.strip() or None) if test else None


def _checked_direct(direct: DirectTask | None) -> DirectTask | None:
    if direct is None:
        return None
    try:
        return check_direct(direct)
    except PlanError as exc:
        raise GoalError(str(exc)) from exc


class GoalStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        root.mkdir(mode=0o700, parents=True, exist_ok=True)

    @contextmanager
    def _locked(self) -> Iterator[None]:
        with open(self.root / ".lock", "a", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    def _path(self, goal_id: str) -> Path:
        if not GOAL_ID.match(goal_id):
            raise GoalError(f"неверный id цели: {goal_id!r}")
        return self.root / f"{goal_id}.json"

    def add(self, repo: Path, text: str, test: str | None = None, budget: int = DEFAULT_BUDGET,
            now: float | None = None, direct: DirectTask | None = None) -> Goal:
        repo_path, body, test_cmd = _validated(repo, text, test, budget)
        shape = _checked_direct(direct)
        created = time.time() if now is None else now
        goal_id = f"g-{time.strftime('%Y%m%d-%H%M%S', time.localtime(created))}-{secrets.token_hex(3)}"
        with self._locked():
            return self.save(Goal(goal_id, repo_path, body, test_cmd, budget, "queued", created, direct=shape))

    def get(self, goal_id: str) -> Goal:
        path = self._path(goal_id)
        if not path.is_file():
            raise GoalError(f"нет цели {goal_id}")
        try:
            goal = decode(Goal, json.loads(path.read_text(encoding="utf-8")))
        except (ValueError, TypeError, OSError) as exc:
            raise GoalError(f"{path}: повреждена цель ({exc})") from exc
        if goal.id != goal_id:
            raise GoalError(f"{path}: id не совпадает с именем файла")
        return goal

    def list(self) -> tuple[Goal, ...]:
        found = []
        for path in self.root.glob("g-*.json"):
            try:
                found.append(self.get(path.stem))
            except GoalError:
                continue  # a damaged file must not hide the rest of the queue
        return tuple(sorted(found, key=lambda g: (g.created_at, g.id)))

    def save(self, goal: Goal) -> Goal:
        path = self._path(goal.id)
        if goal.status not in STATUSES:
            raise GoalError(f"неверный статус цели: {goal.status}")
        tmp = path.with_name(f"{goal.id}.json.tmp")
        write_private(tmp, json.dumps(asdict(goal), ensure_ascii=False, indent=1))
        os.replace(tmp, path)
        return goal

    def claim_next(self, pid: int, now: float | None = None) -> Goal | None:
        with self._locked():
            goal = next((g for g in self.list() if g.status == "queued"), None)
            if goal is None:
                return None
            started = time.time() if now is None else now
            return self.save(replace(goal, status="running", pid=pid, started_at=started, ended_at=None, error=None))

    def cancel(self, goal_id: str) -> Goal:
        with self._locked():
            goal = self.get(goal_id)
            if goal.status != "queued":
                raise GoalError(f"цель {goal_id} уже {goal.status}, отменить нельзя")
            return self.save(replace(goal, status="cancelled", ended_at=time.time()))

    def finish(self, goal_id: str, status: str, result: str | None = None, error: str | None = None,
               now: float | None = None) -> Goal:
        if status not in ("done", "failed"):
            raise GoalError(f"цель завершается как done или failed, не {status}")
        with self._locked():
            goal = self.get(goal_id)
            if goal.status != "running":
                raise GoalError(f"цель {goal_id} не выполняется ({goal.status})")
            ended = time.time() if now is None else now
            return self.save(replace(goal, status=status, result=result, error=error, ended_at=ended, pid=None))

    def recover(self, is_alive: Callable[[int], bool] = pid_alive) -> tuple[Goal, ...]:
        """Running goals of a dead process go back to the queue (keeping auto_id), or fail after MAX_RESUMES."""
        changed = []
        with self._locked():
            for goal in self.list():
                if goal.status != "running" or (goal.pid is not None and is_alive(goal.pid)):
                    continue
                if goal.resumes < MAX_RESUMES:
                    changed.append(self.save(replace(goal, status="queued", resumes=goal.resumes + 1, pid=None)))
                else:
                    error = f"процесс автопилота умер {goal.resumes} раз, цель снята"
                    changed.append(self.save(replace(goal, status="failed", pid=None, ended_at=time.time(), error=error)))
        return tuple(changed)
