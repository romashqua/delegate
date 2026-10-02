import json
import os
import sys

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import slots
from localai.auto import run_auto
from localai.auto_state import load_auto
from localai.config import load_config
from localai.report import build_auto_report

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
GOAL = "Implement calc.add and write notes about it."


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cfg(tmp_path, fake_backend):
    return load_config(write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port))


def _task(task_id, spec, scope, deps=(), test=None):
    return {"id": task_id, "title": task_id, "spec": spec, "scope": scope, "read": [], "test": test,
            "size": "small", "depends_on": list(deps)}


def _plan(*tasks):
    return "Plan:\n" + json.dumps({"tasks": list(tasks)})


def _program(fake_claude, plan, workers, final="VERDICT: approve - good"):
    arbiters = [{"match": "Arbitrate", "result": "VERDICT: approve - fine"}] * 4
    fake_claude.program(
        scout=[{"result": "calc.py:1 has add(); docs live in docs/."}],
        claude=[{"match": "Plan the goal", "result": plan}, *arbiters, {"match": "Final review", "result": final}],
        worker=workers,
    )


def _run(cfg, repo):
    state = run_auto(cfg, repo, GOAL, TEST_CMD, max_parallel=4, timeout_s=60, env=dict(os.environ))
    return state, build_auto_report(state)


def test_auto_plans_from_scout_brief_runs_tasks_and_merges(repo, cfg, fake_claude):
    plan = _plan(_task("calc", "Implement add in calc.py", ["calc.py"], test=TEST_CMD),
                 _task("notes", "Write notes.md about add", ["notes.md"], deps=["calc"]))
    _program(fake_claude, plan, [
        {"match": "Implement add in calc.py", "write": {"calc.py": GOOD_BODY}},
        {"match": "Write notes.md", "write": {"notes.md": "add returns a sum\n"}},
    ])

    state, report = _run(cfg, repo)

    assert report["status"] == "ok", report
    assert report["merged"] == ["calc", "notes"]
    assert git(repo, "show", f"{state.branch}:calc.py") == GOOD_BODY
    assert git(repo, "show", f"{state.branch}:notes.md") == "add returns a sum\n"
    assert "NotImplementedError" in (repo / "calc.py").read_text()
    plan_call = next(c for c in fake_claude.calls("claude") if "Plan the goal" in c["stdin"])
    assert "calc.py:1 has add()" in plan_call["stdin"]
    assert plan_call["argv"][plan_call["argv"].index("--tools") + 1] == "Read,Glob,Grep"
    assert report["scout"]["backend"] == "mac"
    assert load_auto(state.auto_id).phase == "done"


def test_independent_tasks_run_on_both_local_nodes(repo, cfg, fake_claude):
    plan = _plan(_task("calc", "Implement add in calc.py", ["calc.py"]), _task("notes", "Write notes.md", ["notes.md"]))
    _program(fake_claude, plan, [
        {"match": "Implement add in calc.py", "write": {"calc.py": GOOD_BODY}, "sleep": 1},
        {"match": "Write notes.md", "write": {"notes.md": "n\n"}, "sleep": 1},
    ])

    _, report = _run(cfg, repo)

    backends = {c["env"]["ANTHROPIC_BASE_URL"] for c in fake_claude.calls("worker")}
    assert report["status"] == "ok"
    assert len(backends) == 2


def test_conflicting_tasks_leave_one_for_a_human(repo, cfg, fake_claude):
    plan = _plan(_task("one", "First add in calc.py", ["calc.py"]), _task("two", "Second add in calc.py", ["calc.py"]))
    _program(fake_claude, plan, [
        {"match": "First add", "write": {"calc.py": GOOD_BODY}},
        {"match": "Second add", "write": {"calc.py": "def add(a, b):\n    return b + a\n"}},
    ])

    _, report = _run(cfg, repo)

    statuses = {t["id"]: (t["merged"], t["status"]) for t in report["tasks"]}
    assert report["status"] == "needs_human"
    assert sorted(merged for merged, _ in statuses.values()) == [False, True]
    assert any("конфликт" in (t["note"] or "") for t in report["tasks"])


def test_failed_dependency_blocks_dependent_task(repo, cfg, fake_claude):
    plan = _plan(_task("calc", "Implement add in calc.py", ["calc.py"]),
                 _task("notes", "Write notes.md", ["notes.md"], deps=["calc"]))
    _program(fake_claude, plan, [{"match": "Implement add in calc.py", "result": "did nothing"}])

    _, report = _run(cfg, repo)

    tasks = {t["id"]: t for t in report["tasks"]}
    assert tasks["calc"]["status"] == "no_changes"
    assert tasks["notes"]["status"] == "needs_human" and "calc" in tasks["notes"]["note"]
    assert report["status"] == "needs_human"


def test_garbage_plan_is_an_error(repo, cfg, fake_claude):
    _program(fake_claude, "I would rather not.", [])

    _, report = _run(cfg, repo)

    assert report["status"] == "error" and "план" in report["error"]


def test_final_rejection_needs_a_human(repo, cfg, fake_claude):
    plan = _plan(_task("calc", "Implement add in calc.py", ["calc.py"]))
    _program(fake_claude, plan, [{"match": "Implement add", "write": {"calc.py": GOOD_BODY}}],
             final="VERDICT: reject - wrong design")

    _, report = _run(cfg, repo)

    assert report["status"] == "needs_human"
    assert report["final_review"]["verdict"] == "reject"
