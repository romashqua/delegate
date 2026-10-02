import json
import os
import sys
from dataclasses import replace

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import slots
from localai.auto import resume_auto, run_auto
from localai.auto_state import load_auto, save_auto
from localai.config import load_config
from localai.errors import DelegateError
from localai.report import build_auto_report
from localai.state import run_dir

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
GOAL = "Implement calc.add and write notes."


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cfg(tmp_path, fake_backend):
    return load_config(write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port))


def _plan():
    def task(task_id, spec, scope, deps=()):
        return {"id": task_id, "title": task_id, "spec": spec, "scope": scope, "read": [], "test": None,
                "size": "small", "depends_on": list(deps)}
    return json.dumps({"tasks": [task("calc", "Implement add in calc.py", ["calc.py"]),
                                 task("notes", "Write notes.md", ["notes.md"], ["calc"])]})


def _crashed(state):
    """What a killed process leaves behind: the last saved state, still running, `notes` never settled."""
    crashed = replace(state, phase="running", status=None, ended_at=None, final_verdict=None, final_summary="",
                      tasks=tuple(t for t in state.tasks if t.id == "calc"))
    save_auto(crashed)
    return crashed


def _reprogram(fake_claude, **roles):
    """A new script for the resumed process: forget which steps the first run consumed."""
    (fake_claude.bin_dir / "fake_claude.state.json").unlink(missing_ok=True)
    fake_claude.program(**roles)


def _first_run(cfg, repo, fake_claude):
    fake_claude.program(
        scout=[{"result": "brief"}],
        claude=[{"match": "Plan the goal", "result": _plan()}, {"match": "Arbitrate", "result": "VERDICT: approve - ok"},
                {"match": "Arbitrate", "result": "VERDICT: approve - ok"}, {"match": "Final review", "result": "VERDICT: approve - ok"}],
        worker=[{"match": "Implement add", "write": {"calc.py": GOOD_BODY}}, {"match": "Write notes", "write": {"notes.md": "n\n"}}],
    )
    return run_auto(cfg, repo, GOAL, TEST_CMD, max_parallel=2, timeout_s=60, env=dict(os.environ), budget=12)


def test_resume_runs_only_unsettled_tasks_and_reuses_the_plan(repo, cfg, fake_claude):
    crashed = _crashed(_first_run(cfg, repo, fake_claude))
    git(crashed.worktree, "reset", "-q", "--hard", "HEAD~1")  # notes was merged last: undo it
    _reprogram(
        fake_claude,
        claude=[{"match": "Arbitrate", "result": "VERDICT: approve - ok"}, {"match": "Final review", "result": "VERDICT: approve - ok"}],
        worker=[{"match": "Write notes", "write": {"notes.md": "again\n"}}],
    )
    calls_before = len(fake_claude.calls())

    state = resume_auto(cfg, crashed.auto_id, max_parallel=2, timeout_s=60, env=dict(os.environ))

    new_calls = fake_claude.calls()[calls_before:]
    report = build_auto_report(state)
    assert report["status"] == "ok", report
    assert report["merged"] == ["calc", "notes"]
    assert not any("Plan the goal" in c["stdin"] or "Implement add" in c["stdin"] for c in new_calls)
    assert git(repo, "show", f"{state.branch}:notes.md") == "again\n"
    assert any("продолжен" in note for note in state.notes)
    assert state.claude_calls > crashed.claude_calls


def test_resume_without_a_plan_plans_again(repo, cfg, fake_claude):
    crashed = _crashed(_first_run(cfg, repo, fake_claude))
    save_auto(replace(crashed, tasks=()))
    git(crashed.worktree, "reset", "-q", "--hard", crashed.base_commit)
    (run_dir(crashed.auto_id) / "plan.json").unlink()
    _reprogram(
        fake_claude,
        scout=[{"result": "brief"}],
        claude=[{"match": "Plan the goal", "result": _plan()}, {"match": "Arbitrate", "result": "VERDICT: approve - ok"},
                {"match": "Arbitrate", "result": "VERDICT: approve - ok"}, {"match": "Final review", "result": "VERDICT: approve - ok"}],
        worker=[{"match": "Implement add", "write": {"calc.py": GOOD_BODY}}, {"match": "Write notes", "write": {"notes.md": "n\n"}}],
    )

    state = resume_auto(cfg, crashed.auto_id, max_parallel=2, timeout_s=60, env=dict(os.environ))

    assert state.status == "ok"
    assert any("Plan the goal" in c["stdin"] for c in fake_claude.calls("claude"))


def test_resume_refuses_a_finished_run(repo, cfg, fake_claude):
    state = _first_run(cfg, repo, fake_claude)

    with pytest.raises(DelegateError, match="завершён"):
        resume_auto(cfg, state.auto_id, max_parallel=2, timeout_s=60, env=dict(os.environ))


def test_resume_accepts_a_run_stopped_by_a_signal(repo, cfg, fake_claude):
    crashed = _crashed(_first_run(cfg, repo, fake_claude))
    save_auto(replace(crashed, phase="done", status="error", error="прервано: Interrupted"))
    git(crashed.worktree, "reset", "-q", "--hard", "HEAD~1")
    _reprogram(
        fake_claude,
        claude=[{"match": "Arbitrate", "result": "VERDICT: approve - ok"}, {"match": "Final review", "result": "VERDICT: approve - ok"}],
        worker=[{"match": "Write notes", "write": {"notes.md": "n\n"}}],
    )

    state = resume_auto(cfg, crashed.auto_id, max_parallel=2, timeout_s=60, env=dict(os.environ))

    assert state.status == "ok" and state.error is None
    assert load_auto(crashed.auto_id).phase == "done"


def test_resume_of_a_missing_worktree_is_an_error(repo, cfg, fake_claude):
    crashed = _crashed(_first_run(cfg, repo, fake_claude))
    git(repo, "worktree", "remove", "--force", crashed.worktree)

    with pytest.raises(DelegateError, match="worktree"):
        resume_auto(cfg, crashed.auto_id, max_parallel=2, timeout_s=60, env=dict(os.environ))


def test_a_bug_is_recorded_as_a_failure_not_as_a_resumable_interrupt(repo, cfg, fake_claude, monkeypatch):
    from localai import auto
    from localai.auto import resumable

    fake_claude.program(scout=[{"result": "brief"}], claude=[{"match": "Plan the goal", "result": _plan()}])

    def broken(*args, **kwargs):
        raise KeyError("oops")

    monkeypatch.setattr(auto, "execute", broken)

    with pytest.raises(KeyError):
        run_auto(cfg, repo, GOAL, TEST_CMD, max_parallel=2, timeout_s=60, env=dict(os.environ))

    from localai.auto_state import iter_autos
    state = iter_autos()[0]
    assert state.status == "error" and state.error.startswith("сбой: KeyError")
    assert not resumable(state)
    assert state.claude_calls == 1  # the plan was saved as soon as it ran
