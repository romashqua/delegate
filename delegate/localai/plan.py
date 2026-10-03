"""The architect's plan for `delegate auto`: strict validation of the JSON Claude returns."""
from __future__ import annotations

import re
from dataclasses import dataclass

from .jsonscan import json_objects

MAX_TASKS = 12
MAX_PATHS = 50
MAX_SPEC_CHARS = 20_000
TASK_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
SIZES = ("big", "small")
DIRECT_ID = "goal"
MAX_TITLE_CHARS = 200


class PlanError(ValueError):
    """Claude's plan is missing or malformed."""


@dataclass(frozen=True)
class PlannedTask:
    id: str
    title: str
    spec: str
    scope: tuple[str, ...]
    read: tuple[str, ...]
    test: str | None
    size: str
    depends_on: tuple[str, ...]


@dataclass(frozen=True)
class DirectTask:
    """A goal that already is a task (spec + scope, usually with acceptance tests): no scout, no plan."""
    scope: tuple[str, ...]
    read: tuple[str, ...] = ()
    size: str = "small"


def _text(item: dict, key: str, limit: int, where: str) -> str:
    value = item.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise PlanError(f"{where}: поле {key} должно быть непустой строкой до {limit} символов")
    return value.strip()


def _paths(item: dict, key: str, required: bool, where: str) -> tuple[str, ...]:
    value = item.get(key, [] if not required else None)
    if not isinstance(value, list) or not all(isinstance(p, str) and p.strip() for p in value):
        raise PlanError(f"{where}: поле {key} должно быть списком путей")
    if (required and not value) or len(value) > MAX_PATHS:
        raise PlanError(f"{where}: в {key} нужно от {int(required)} до {MAX_PATHS} путей")
    return tuple(p.strip() for p in value)


def _task(item: object, index: int) -> PlannedTask:
    where = f"задача {index + 1}"
    if not isinstance(item, dict):
        raise PlanError(f"{where}: ожидался объект")
    task_id = item.get("id")
    if not isinstance(task_id, str) or not TASK_ID.fullmatch(task_id):
        raise PlanError(f"{where}: id должен быть kebab-case до 32 символов")
    test = item.get("test")
    if test is not None and (not isinstance(test, str) or len(test) > 2000):
        raise PlanError(f"{where}: test должен быть строкой или null")
    size = item.get("size")
    if size not in SIZES:
        raise PlanError(f"{where}: size должен быть big или small")
    deps = item.get("depends_on", [])
    if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
        raise PlanError(f"{where}: depends_on должен быть списком id")
    return PlannedTask(
        task_id, _text(item, "title", 200, where), _text(item, "spec", MAX_SPEC_CHARS, where),
        _paths(item, "scope", True, where), _paths(item, "read", False, where),
        (test.strip() or None) if isinstance(test, str) else None, size, tuple(dict.fromkeys(deps)),
    )


def _ordered(tasks: tuple[PlannedTask, ...]) -> tuple[PlannedTask, ...]:
    """Topological order; unknown, self or cyclic dependencies are plan errors."""
    by_id = {t.id: t for t in tasks}
    for task in tasks:
        unknown = [d for d in task.depends_on if d not in by_id or d == task.id]
        if unknown:
            raise PlanError(f"{task.id}: недопустимые зависимости {', '.join(unknown)}")
    ordered: list[PlannedTask] = []
    while len(ordered) < len(tasks):
        done = {t.id for t in ordered}
        ready = [t for t in tasks if t.id not in done and set(t.depends_on) <= done]
        if not ready:
            raise PlanError("циклические зависимости в плане")
        ordered.extend(ready)
    return tuple(ordered)


def parse_plan(text: str) -> tuple[PlannedTask, ...]:
    plans = [obj for obj in json_objects(text) if isinstance(obj.get("tasks"), list)]
    if not plans:
        raise PlanError("в ответе Claude нет JSON с полем tasks")
    raw = plans[-1]["tasks"]
    if not 1 <= len(raw) <= MAX_TASKS:
        raise PlanError(f"в плане должно быть от 1 до {MAX_TASKS} задач")
    tasks = tuple(_task(item, index) for index, item in enumerate(raw))
    if len({t.id for t in tasks}) != len(tasks):
        raise PlanError("повторяющиеся id задач")
    return _ordered(tasks)


def check_direct(direct: DirectTask) -> DirectTask:
    """Same path rules as a planned task; build_scope checks the paths against the repo at run time."""
    where = "прямая задача"
    if direct.size not in SIZES:
        raise PlanError(f"{where}: size должен быть big или small")
    return DirectTask(_paths({"scope": list(direct.scope)}, "scope", True, where),
                      _paths({"read": list(direct.read)}, "read", False, where), direct.size)


def _title(goal: str) -> str:
    first = next((line.strip().lstrip("#").strip() for line in goal.splitlines() if line.strip()), "")
    return first[:MAX_TITLE_CHARS] or DIRECT_ID


def direct_plan(goal: str, test: str | None, direct: DirectTask) -> tuple[PlannedTask, ...]:
    """The goal text is the task spec verbatim: the user (or the session) already wrote it."""
    shape = check_direct(direct)
    spec = _text({"goal": goal}, "goal", MAX_SPEC_CHARS, "прямая задача")
    return (PlannedTask(DIRECT_ID, _title(goal), spec, shape.scope, shape.read, test, shape.size, ()),)
