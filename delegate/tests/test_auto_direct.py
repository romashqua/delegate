"""Autopilot fast paths: a direct goal skips scout, plan and final review; planned tasks reuse the goal's
scout brief instead of scouting again; Claude roles run at their own effort."""
import json
import os
import sys

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import slots
from localai.auto import run_auto
from localai.auto_state import load_auto
from localai.config import load_config
from localai.plan import DirectTask
from localai.report import build_auto_report
from localai.state import run_dir

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
GOAL = "# Add calc.add\n\nImplement calc.add so the acceptance tests pass."
ARBITER_OK = {"match": "Arbitrate", "result": "VERDICT: approve - fine"}


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cfg(tmp_path, fake_backend):
    return load_config(write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port))


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def _run(cfg, repo, direct=None, goal=GOAL):
    state = run_auto(cfg, repo, goal, TEST_CMD, max_parallel=4, timeout_s=60, env=dict(os.environ), direct=direct)
    return state, build_auto_report(state)


def test_direct_goal_skips_scout_plan_and_final_review(repo, cfg, fake_claude):
    fake_claude.program(claude=[ARBITER_OK], worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])

    state, report = _run(cfg, repo, DirectTask(("calc.py",), (), "small"))

    prompts = [c["stdin"] for c in fake_claude.calls("claude")]
    assert report["status"] == "ok", report
    assert fake_claude.calls("scout") == []
    assert not any("Plan the goal" in p or "Final review" in p for p in prompts)
    assert len(prompts) == 1 and "Arbitrate" in prompts[0]
    assert state.claude_calls == 1
    assert state.final_verdict == "skipped" and "пропущено" in state.final_summary
    assert report["direct"] is True
    assert git(repo, "show", f"{state.branch}:calc.py") == GOOD_BODY


def test_direct_goal_writes_a_one_task_plan_with_the_goal_as_spec(repo, cfg, fake_claude):
    fake_claude.program(claude=[ARBITER_OK], worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])

    state, _ = _run(cfg, repo, DirectTask(("calc.py",), ("README.md",), "big"))

    plan = json.loads((run_dir(state.auto_id) / "plan.json").read_text())
    assert [(t["id"], t["title"], t["spec"], t["scope"], t["read"], t["size"], t["test"]) for t in plan] == [
        ("goal", "Add calc.add", GOAL, ["calc.py"], ["README.md"], "big", TEST_CMD)]
    assert fake_claude.calls("scout") == []  # a big direct task does not scout either


def test_direct_goal_rejected_by_the_arbiter_is_not_merged_and_not_final_reviewed(repo, cfg, fake_claude):
    fake_claude.program(claude=[{"match": "Arbitrate", "result": "VERDICT: reject - wrong"}],
                        worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])

    state, report = _run(cfg, repo, DirectTask(("calc.py",), (), "small"))

    assert report["status"] == "needs_human"
    assert not any("Final review" in c["stdin"] for c in fake_claude.calls("claude"))
    assert not state.tasks[0].merged


def test_skipped_final_review_still_fails_on_red_global_tests(repo, cfg, fake_claude, monkeypatch):
    from localai import auto
    from localai.sandbox import TestOutcome

    fake_claude.program(claude=[ARBITER_OK], worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])
    monkeypatch.setattr(auto, "run_tests", lambda *a, **k: TestOutcome(False, 1, "1 failed", None))

    state, report = _run(cfg, repo, DirectTask(("calc.py",), (), "small"))

    assert report["status"] == "tests_failed"
    assert state.final_verdict == "skipped"


def test_resumed_direct_goal_never_scouts_or_plans(repo, cfg, fake_claude):
    from dataclasses import replace

    from localai.auto import resume_auto
    from localai.auto_state import save_auto

    fake_claude.program(claude=[ARBITER_OK], worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])
    state, _ = _run(cfg, repo, DirectTask(("calc.py",), (), "small"))
    save_auto(replace(state, phase="running", status=None, tasks=()))  # killed before the task settled

    resumed = resume_auto(cfg, state.auto_id, max_parallel=4, timeout_s=60, env=dict(os.environ))

    prompts = [c["stdin"] for c in fake_claude.calls("claude")]
    assert resumed.phase == "done"  # the task re-runs on a branch that already has it: status is not the point
    assert fake_claude.calls("scout") == []
    assert not any("Plan the goal" in p or "Final review" in p for p in prompts)


def test_direct_goal_without_plan_json_is_an_error_not_a_planner_run(repo, cfg, fake_claude):
    from dataclasses import replace

    from localai.auto import resume_auto
    from localai.auto_state import save_auto

    fake_claude.program(claude=[ARBITER_OK], worker=[{"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}}])
    state, _ = _run(cfg, repo, DirectTask(("calc.py",), (), "small"))
    (run_dir(state.auto_id) / "plan.json").unlink()
    save_auto(replace(state, phase="running", status=None, tasks=()))

    resumed = resume_auto(cfg, state.auto_id, max_parallel=4, timeout_s=60, env=dict(os.environ))

    assert resumed.status == "error" and "plan.json" in resumed.error
    assert fake_claude.calls("scout") == []


@pytest.mark.parametrize("case", ["arbiter_edits", "no_tests", "takeover", "no_budget"])
def test_final_review_still_runs_when_the_arbiter_did_not_judge_the_merged_diff_untouched(repo, cfg, fake_claude, case):
    edited = GOOD_BODY + "# tidied by the arbiter\n"
    arbiter = ({"match": "Arbitrate", "write": {"calc.py": edited}, "result": "VERDICT: approve - tidied"}
               if case == "arbiter_edits" else ARBITER_OK)
    worker = ({"match": "Implement calc.add", "result": "did nothing"} if case == "takeover"
              else {"match": "Implement calc.add", "write": {"calc.py": GOOD_BODY}})
    fake_claude.program(claude=[arbiter, {"match": "Take over", "write": {"calc.py": GOOD_BODY}, "result": "DONE - ok"},
                                {"match": "Final review", "result": "VERDICT: approve - good"}], worker=[worker])
    test = None if case == "no_tests" else TEST_CMD
    budget = 1 if case == "no_budget" else 10

    state = run_auto(cfg, repo, GOAL, test, max_parallel=4, timeout_s=60, env=dict(os.environ), budget=budget,
                     direct=DirectTask(("calc.py",), (), "small"))

    assert any("Final review" in c["stdin"] for c in fake_claude.calls("claude")), state
    assert state.final_verdict == "approve"


def test_planned_big_task_reuses_the_goal_brief_instead_of_scouting_again(repo, cfg, fake_claude):
    plan = {"tasks": [{"id": "calc", "title": "calc", "spec": "Implement add in calc.py", "scope": ["calc.py"],
                       "read": [], "test": TEST_CMD, "size": "big", "depends_on": []}]}
    fake_claude.program(
        scout=[{"result": "BRIEF-MARKER calc.py:1 has add()"}],
        claude=[{"match": "Plan the goal", "result": json.dumps(plan)}, ARBITER_OK,
                {"match": "Final review", "result": "VERDICT: approve - good"}],
        worker=[{"match": "Implement add in calc.py", "write": {"calc.py": GOOD_BODY}}],
    )

    _, report = _run(cfg, repo)

    assert report["status"] == "ok", report
    assert len(fake_claude.calls("scout")) == 1  # the goal's scout only
    claude_prompts = [c["stdin"] for c in fake_claude.calls("claude") if "Plan the goal" not in c["stdin"]]
    assert "BRIEF-MARKER" in fake_claude.calls("worker")[0]["stdin"]
    assert not any("BRIEF-MARKER" in p for p in claude_prompts)  # the brief never becomes part of the spec


def test_claude_roles_run_at_their_effort(repo, cfg, fake_claude):
    plan = {"tasks": [{"id": "calc", "title": "calc", "spec": "Implement add in calc.py", "scope": ["calc.py"],
                       "read": [], "test": TEST_CMD, "size": "small", "depends_on": []}]}
    fake_claude.program(
        scout=[{"result": "brief"}],
        claude=[{"match": "Plan the goal", "result": json.dumps(plan)}, ARBITER_OK,
                {"match": "Final review", "result": "VERDICT: approve - good"}],
        worker=[{"match": "Implement add in calc.py", "write": {"calc.py": GOOD_BODY}}],
    )

    _run(cfg, repo)

    efforts = {next(k for k in ("Plan the goal", "Arbitrate", "Final review") if k in c["stdin"]): _flag(c["argv"], "--effort")
               for c in fake_claude.calls("claude")}
    assert efforts == {"Plan the goal": "high", "Arbitrate": "high", "Final review": "high"}
