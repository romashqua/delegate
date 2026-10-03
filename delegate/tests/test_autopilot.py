import os
from dataclasses import replace

import pytest

from localai.auto_state import AutoState, AutoTask
from localai.autopilot import Hooks, autopilot, autopilot_lock, goal_message
from localai.errors import DelegateError
from localai.goals import GoalStore
from localai.paths import state_root


def _state(auto_id, status="ok", merged=(True,), calls=3):
    tasks = tuple(AutoTask(f"t{i}", f"t{i}", "ok" if m else "no_changes", None, m, None) for i, m in enumerate(merged))
    return AutoState(auto_id, "/repo", "goal", None, f"local-ai/{auto_id}", f"/wt/{auto_id}", "abc", "main", tasks,
                     "done", status, None, "", None, "", (), None, 0.0, 1.0, budget=12, claude_calls=calls)


class Recorder:
    def __init__(self, statuses=None, resumable=()):
        self.calls, self.sent, self.directs = [], [], []
        self.statuses = dict(statuses or {})
        self.resumable_ids = set(resumable)

    def hooks(self, store):
        def run(cfg, repo, goal, test, max_parallel, timeout_s, env, budget, auto_id, direct=None):
            self.calls.append(("run", goal, auto_id, budget, max_parallel))
            self.directs.append(direct)
            recorded = next(g for g in store.list() if g.text == goal)
            assert recorded.auto_id == auto_id  # written before any work starts
            outcome = self.statuses.get(goal, "ok")
            if isinstance(outcome, Exception):
                raise outcome
            return _state(auto_id, outcome)

        def resume(cfg, auto_id, max_parallel, timeout_s, env):
            self.calls.append(("resume", auto_id))
            return _state(auto_id, "ok")

        return Hooks(run=run, resume=resume, resumable=lambda auto_id: auto_id in self.resumable_ids,
                     notify=lambda title, body, env: self.sent.append((title, body)), sleep=lambda s: None)


@pytest.fixture
def store(tmp_path):
    return GoalStore(tmp_path / "goals")


@pytest.fixture
def repo_dir(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


def test_runs_queued_goals_in_order_and_notifies_each(store, repo_dir):
    store.add(repo_dir, "first goal", budget=5, now=1.0)
    store.add(repo_dir, "second goal", now=2.0)
    rec = Recorder({"second goal": "needs_human"})

    goals = autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert [c[1] for c in rec.calls] == ["first goal", "second goal"]
    assert rec.calls[0][3] == 5 and rec.calls[0][4] == 2  # the goal's budget; one task per node
    assert [(g.status, g.result) for g in goals] == [("done", "ok"), ("done", "needs_human")]
    assert len(rec.sent) == 2 and "needs_human" in rec.sent[1][0]


def test_a_crashing_goal_is_failed_and_the_queue_goes_on(store, repo_dir):
    store.add(repo_dir, "broken", now=1.0)
    store.add(repo_dir, "fine", now=2.0)
    rec = Recorder({"broken": DelegateError("репозиторий пропал")})

    goals = autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert [(g.status, g.error) for g in goals] == [("failed", "репозиторий пропал"), ("done", None)]
    assert "репозиторий пропал" in rec.sent[0][1]


def test_a_goal_left_by_a_dead_autopilot_is_resumed(store, repo_dir):
    goal = store.add(repo_dir, "half done")
    store.save(replace(goal, status="running", pid=999_999_999, auto_id="auto-20261002-225310-7353c5"))
    rec = Recorder(resumable={"auto-20261002-225310-7353c5"})

    goals = autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert rec.calls == [("resume", "auto-20261002-225310-7353c5")]
    assert goals[0].status == "done" and goals[0].resumes == 1


def test_a_recorded_but_unresumable_auto_run_starts_over(store, repo_dir):
    goal = store.add(repo_dir, "never started")
    store.save(replace(goal, status="running", pid=999_999_999, auto_id="auto-20261002-225310-7353c5"))
    rec = Recorder()

    autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert rec.calls[0][0] == "run" and rec.calls[0][2] != "auto-20261002-225310-7353c5"


def test_the_loop_waits_for_new_goals_until_stopped(store, repo_dir):
    rec = Recorder()
    hooks = rec.hooks(store)
    naps = []

    def sleep(seconds):
        naps.append(seconds)
        if len(naps) == 1:
            store.add(repo_dir, "late goal")

    goals = autopilot(None, store, {}, once=False, hooks=replace(hooks, sleep=sleep),
                      should_stop=lambda: len(naps) >= 2)

    assert [g.text for g in goals] == ["late goal"]


def test_only_one_autopilot_runs_at_a_time():
    with autopilot_lock():
        with pytest.raises(DelegateError, match="уже запущен"):
            with autopilot_lock():
                pass
    assert (state_root() / "autopilot.lock").exists()


def test_goal_message_names_the_result_progress_and_next_step(store, repo_dir):
    goal = store.add(repo_dir, "Implement add\nwith details")
    state = _state("auto-20261002-225310-7353c5", "needs_human", merged=(True, False), calls=7)

    title, body = goal_message(goal, state)

    assert "needs_human" in title
    assert "Implement add" in body and "with details" not in body
    assert "1/2" in body and "7/12" in body
    assert "auto-20261002-225310-7353c5" in body


def test_a_bug_in_one_goal_fails_it_and_notifies(store, repo_dir):
    store.add(repo_dir, "buggy", now=1.0)
    store.add(repo_dir, "fine", now=2.0)
    rec = Recorder({"buggy": KeyError("oops")})

    goals = autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert [g.status for g in goals] == ["failed", "done"]
    assert "KeyError" in goals[0].error and "KeyError" in rec.sent[0][1]


def test_an_interrupt_leaves_the_goal_running_for_the_next_autopilot(store, repo_dir):
    from localai.errors import Interrupted

    goal = store.add(repo_dir, "stopped")
    rec = Recorder({"stopped": Interrupted("SIGTERM")})

    with pytest.raises(Interrupted):
        autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert store.get(goal.id).status == "running" and rec.sent == []


def test_a_goal_that_died_too_often_is_failed_and_notified(store, repo_dir):
    from localai.goals import MAX_RESUMES

    goal = store.add(repo_dir, "cursed")
    store.save(replace(goal, status="running", pid=os.getpid(), resumes=MAX_RESUMES))  # pid alive, still orphaned
    rec = Recorder()

    goals = autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert goals == () and store.get(goal.id).status == "failed"
    assert len(rec.sent) == 1 and "cursed" in rec.sent[0][1]


def test_goal_message_carries_no_paths_or_raw_output(store, repo_dir):
    goal = store.add(repo_dir, "x")
    state = _state("auto-20261002-225310-7353c5", "tests_failed")

    _, body = goal_message(goal, state)
    _, failed = goal_message(goal, None, "git: fatal: /Users/someone/secret path\nmore lines")

    assert "/wt/" not in body and "/repo" not in body
    assert "more lines" not in failed


def test_a_direct_goal_reaches_the_run_with_its_task_shape(store, tmp_path):
    from localai.plan import DirectTask

    repo = tmp_path / "r"
    repo.mkdir()
    shape = DirectTask(("a.py",), (), "small")
    store.add(repo, "direct goal", direct=shape)
    rec = Recorder()

    autopilot(None, store, {}, once=True, hooks=rec.hooks(store))

    assert rec.directs == [shape]
