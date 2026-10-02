import threading
import time

import pytest

from conftest import write_cluster_env
from localai import slots
from localai.config import load_config
from localai.ps import ps_report
from localai.slots import Ticket, hold_slot, try_acquire
from localai.state import QA, RunRequest, RunState, Target, run_lock, save_state


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cfg(tmp_path):
    return load_config(write_cluster_env(tmp_path, "127.0.0.1:1", "127.0.0.1:2", "127.0.0.1:3"))


def _state(run_id, phase, questions=()):
    request = RunRequest("/repo", "spec", ("a.py",), (), None, "small", "auto", "auto", 1, "session", "session", 60)
    return RunState(
        run_id, request, f"local-ai/{run_id}", "/wt", "b", "main", "b", "g", Target("mac", "m"), None, (), None,
        questions, (), (), (), phase, None, None, None, time.time() - 30, None,
    )


def test_ps_shows_slot_holders_and_occupancy(cfg):
    ticket = Ticket("20261002-120000-aaaaaa", "/repo", "worker", ("nvidia",), 1, time.time(), "worker")
    held = try_acquire({"nvidia": 2}, ("nvidia",), "worker", ticket)

    report = ps_report(cfg)

    row = next(r for r in report["runs"] if r["run_id"] == "20261002-120000-aaaaaa")
    assert (row["backend"], row["state"], row["slot"]) == ("nvidia", "worker", "worker#0")
    assert report["slots"]["nvidia"]["worker"] == {"busy": 1, "total": 2}
    assert report["slots"]["mac"] == {"worker": {"busy": 0, "total": 1}, "review": {"busy": 0, "total": 1}}
    slots.release(held[1])


def test_ps_shows_queued_runs(cfg):
    blocker = Ticket("blocker", "/repo", "worker", ("mac",), 1, time.time(), "worker")
    waiter = Ticket("20261002-120000-bbbbbb", "/repo", "worker", ("mac", "lenovo"), 1, time.time(), "worker")
    capacity = {"mac": 1, "lenovo": 1}
    held = [try_acquire(capacity, (name,), "worker", blocker)[1] for name in ("mac", "lenovo")]
    done = threading.Event()

    def wait_for_slot():
        with hold_slot(capacity, ("mac", "lenovo"), "worker", waiter):
            done.set()

    thread = threading.Thread(target=wait_for_slot)
    thread.start()
    time.sleep(0.3)
    report = ps_report(cfg)
    for fd in held:
        slots.release(fd)
    thread.join(5)

    queued = [r for r in report["runs"] if r["state"] == "queued"]
    assert [(r["run_id"], r["candidates"]) for r in queued] == [("20261002-120000-bbbbbb", ["mac", "lenovo"])]
    assert done.is_set()


def test_ps_shows_runs_waiting_for_an_answer_and_stalled_runs(cfg):
    save_state(_state("20261002-120000-cccccc", "question", (QA("int or float?", None, None),)))
    save_state(_state("20261002-120000-dddddd", "running"))
    save_state(_state("20261002-120000-eeeeee", "running"))

    with run_lock("20261002-120000-eeeeee"):
        rows = {r["run_id"]: r for r in ps_report(cfg)["runs"]}

    assert rows["20261002-120000-cccccc"]["state"] == "waiting_answer"
    assert rows["20261002-120000-cccccc"]["question"] == "int or float?"
    assert rows["20261002-120000-dddddd"]["state"] == "stalled"
    assert rows["20261002-120000-eeeeee"]["state"] == "running"
    assert rows["20261002-120000-cccccc"]["elapsed_s"] >= 30
