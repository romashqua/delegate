import json

import pytest

from localai.plan import MAX_TASKS, PlanError, parse_plan


def _task(task_id, deps=(), **overrides):
    base = {"id": task_id, "title": f"Task {task_id}", "spec": "Do it.", "scope": [f"{task_id}.py"], "read": [],
            "test": None, "size": "small", "depends_on": list(deps)}
    return {**base, **overrides}


def _text(*tasks, prose="Here is the plan:\n"):
    return prose + "```json\n" + json.dumps({"tasks": list(tasks)}) + "\n```"


def test_valid_plan_is_ordered_by_dependencies():
    plan = parse_plan(_text(_task("b", deps=["a"]), _task("a")))

    assert [t.id for t in plan] == ["a", "b"]
    assert plan[1].depends_on == ("a",) and plan[0].scope == ("a.py",)


def test_optional_fields_default():
    raw = {"id": "a", "title": "A", "spec": "S", "scope": ["a.py"], "size": "big"}

    task = parse_plan(json.dumps({"tasks": [raw]}))[0]

    assert (task.read, task.test, task.depends_on) == ((), None, ())


@pytest.mark.parametrize(
    "tasks",
    [
        [],
        [_task("a"), _task("a")],
        [_task("a", deps=["missing"])],
        [_task("a", deps=["a"])],
        [_task("a", deps=["b"]), _task("b", deps=["a"])],
        [_task("Bad_Id")],
        [_task("a", size="huge")],
        [_task("a", scope=[])],
        [_task("a", scope="a.py")],
        [_task("a", spec="")],
        [_task("a", test=5)],
        [_task(f"t{i}") for i in range(MAX_TASKS + 1)],
    ],
)
def test_invalid_plans_are_rejected(tasks):
    with pytest.raises(PlanError):
        parse_plan(_text(*tasks))


def test_reply_without_plan_json_is_rejected():
    with pytest.raises(PlanError, match="tasks"):
        parse_plan("I could not plan this.")


def test_last_plan_object_wins():
    text = _text(_task("old")) + "\nRevised:\n" + json.dumps({"tasks": [_task("new")]})

    assert [t.id for t in parse_plan(text)] == ["new"]
