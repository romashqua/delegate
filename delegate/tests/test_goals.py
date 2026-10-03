import os
import stat
import threading
from dataclasses import replace

import pytest

from localai.goals import MAX_GOAL_CHARS, MAX_RESUMES, GoalError, GoalStore, pid_alive


@pytest.fixture
def store(tmp_path):
    return GoalStore(tmp_path / "goals")


@pytest.fixture
def repo_dir(tmp_path):
    path = tmp_path / "project"
    path.mkdir()
    return path


def test_add_writes_a_private_queued_goal(store, repo_dir, tmp_path):
    goal = store.add(repo_dir, "  build it  ", test="  ", budget=7)

    path = tmp_path / "goals" / f"{goal.id}.json"
    assert goal.status == "queued" and goal.text == "build it" and goal.test is None and goal.budget == 7
    assert goal.repo == str(repo_dir.resolve())
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE((tmp_path / "goals").stat().st_mode) == 0o700
    assert store.get(goal.id) == goal


@pytest.mark.parametrize("text,budget", [("", 12), ("x" * (MAX_GOAL_CHARS + 1), 12), ("ok", 0), ("ok", 101), ("ok", True)])
def test_add_rejects_bad_input(store, repo_dir, text, budget):
    with pytest.raises(GoalError):
        store.add(repo_dir, text, budget=budget)


def test_add_rejects_a_missing_repository(store, tmp_path):
    with pytest.raises(GoalError):
        store.add(tmp_path / "nope", "goal")


@pytest.mark.parametrize("goal_id", ["../x", "g-1", "g-20261002-225310-zzzzzz"])
def test_get_rejects_malformed_ids(store, goal_id):
    with pytest.raises(GoalError):
        store.get(goal_id)


def test_get_rejects_unknown_corrupt_and_mismatched_files(store, repo_dir, tmp_path):
    goal = store.add(repo_dir, "goal")
    other = "g-20261002-225310-abcdef"
    (tmp_path / "goals" / f"{other}.json").write_text((tmp_path / "goals" / f"{goal.id}.json").read_text())

    with pytest.raises(GoalError, match="нет цели"):
        store.get("g-20261002-225310-000000")
    with pytest.raises(GoalError):
        store.get(other)
    (tmp_path / "goals" / f"{goal.id}.json").write_text("{broken")
    with pytest.raises(GoalError):
        store.get(goal.id)


def test_list_skips_corrupt_files_and_sorts_by_creation(store, repo_dir, tmp_path):
    late = store.add(repo_dir, "late", now=200.0)
    early = store.add(repo_dir, "early", now=100.0)
    (tmp_path / "goals" / "g-20261002-225310-abcdef.json").write_text("{broken")

    assert [g.id for g in store.list()] == [early.id, late.id]


def test_claim_next_takes_the_oldest_queued_goal(store, repo_dir):
    first = store.add(repo_dir, "first", now=1.0)
    second = store.add(repo_dir, "second", now=2.0)

    a = store.claim_next(pid=11, now=5.0)
    b = store.claim_next(pid=11)
    c = store.claim_next(pid=11)

    assert (a.id, a.status, a.pid, a.started_at) == (first.id, "running", 11, 5.0)
    assert b.id == second.id and c is None


def test_concurrent_claims_never_take_a_goal_twice(store, repo_dir):
    for i in range(20):
        store.add(repo_dir, f"goal {i}", now=float(i))
    taken = []

    def worker():
        while (goal := store.claim_next(pid=os.getpid())) is not None:
            taken.append(goal.id)

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(taken) == 20 and len(set(taken)) == 20


def test_cancel_only_works_on_queued_goals(store, repo_dir):
    queued = store.add(repo_dir, "a", now=1.0)
    running = store.add(repo_dir, "b", now=2.0)
    store.save(replace(running, status="running"))

    assert store.cancel(queued.id).status == "cancelled"
    with pytest.raises(GoalError, match="отменить нельзя"):
        store.cancel(running.id)


def test_finish_records_the_result_of_a_running_goal(store, repo_dir):
    store.add(repo_dir, "a")
    goal = store.claim_next(pid=5)

    done = store.finish(goal.id, "done", result="needs_human", now=9.0)

    assert (done.status, done.result, done.ended_at, done.pid) == ("done", "needs_human", 9.0, None)
    with pytest.raises(GoalError):
        store.finish(goal.id, "done")  # no longer running
    other = store.add(repo_dir, "b")
    with pytest.raises(GoalError):
        store.finish(store.claim_next(pid=5).id, "queued")
    assert store.get(other.id).status == "running"


def test_recover_requeues_dead_goals_and_keeps_their_auto_id(store, repo_dir):
    dead = store.save(replace(store.add(repo_dir, "dead"), status="running", pid=1, auto_id="auto-20261002-225310-7353c5"))
    alive = store.save(replace(store.add(repo_dir, "alive"), status="running", pid=2))
    cursed = store.save(replace(store.add(repo_dir, "cursed"), status="running", pid=1, resumes=MAX_RESUMES))

    changed = store.recover(is_alive=lambda pid: pid == 2)

    assert {g.id for g in changed} == {dead.id, cursed.id}
    requeued = store.get(dead.id)
    assert (requeued.status, requeued.resumes, requeued.pid, requeued.auto_id) == ("queued", 1, None, dead.auto_id)
    assert store.get(alive.id).status == "running"
    failed = store.get(cursed.id)
    assert failed.status == "failed" and "умер" in failed.error


def test_pid_alive():
    assert pid_alive(os.getpid())
    assert not pid_alive(0)


def test_add_keeps_a_direct_task_shape(store, repo_dir):
    from localai.plan import DirectTask

    goal = store.add(repo_dir, "build it", direct=DirectTask(("a.py", "tests/test_a.py"), ("b.py",), "big"))

    assert store.get(goal.id).direct == DirectTask(("a.py", "tests/test_a.py"), ("b.py",), "big")


def test_goal_files_from_before_direct_tasks_still_load(store, repo_dir, tmp_path):
    import json

    goal = store.add(repo_dir, "build it")
    path = tmp_path / "goals" / f"{goal.id}.json"
    data = json.loads(path.read_text())
    del data["direct"]
    path.write_text(json.dumps(data))

    assert store.get(goal.id).direct is None


@pytest.mark.parametrize("scope,read,size", [((), (), "small"), (("a.py",), (), "huge"), (("",), (), "small"),
                                             (("a.py",) * 51, (), "small"), (("a.py",), ("",), "small")])
def test_add_rejects_bad_direct_tasks(store, repo_dir, scope, read, size):
    from localai.plan import DirectTask

    with pytest.raises(GoalError):
        store.add(repo_dir, "build it", direct=DirectTask(scope, read, size))
