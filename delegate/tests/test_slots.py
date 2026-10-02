import multiprocessing
import threading
import time

import pytest

from localai import slots
from localai.slots import Ticket, hold_slot, holders, try_acquire, waiting

CAPACITY = {"nvidia": 2, "lenovo": 1, "mac": 1}


def _ticket(run_id, role="worker", backends=("nvidia",)):
    return Ticket(run_id, "/repo", role, tuple(backends), 1, time.time())


def test_slots_fill_up_then_refuse():
    first = try_acquire(CAPACITY, ("nvidia",), "worker", _ticket("a"))
    second = try_acquire(CAPACITY, ("nvidia",), "worker", _ticket("b"))
    third = try_acquire(CAPACITY, ("nvidia",), "worker", _ticket("c"))

    assert first[0] == second[0] == "nvidia"
    assert third is None
    slots.release(first[1])
    assert try_acquire(CAPACITY, ("nvidia",), "worker", _ticket("d")) is not None


def test_worker_and_review_pools_are_separate():
    worker = try_acquire({"lenovo": 1}, ("lenovo",), "worker", _ticket("a"))
    review = try_acquire({"lenovo": 1}, ("lenovo",), "review", _ticket("b", role="review"))

    assert worker is not None and review is not None


def test_busy_preferred_backend_falls_through_to_an_idle_one():
    with hold_slot(CAPACITY, ("lenovo",), "worker", _ticket("busy")):
        with hold_slot(CAPACITY, ("lenovo", "mac"), "worker", _ticket("next")) as backend:
            assert backend == "mac"


def test_waiter_is_queued_until_a_slot_frees():
    got = {}

    def later():
        with hold_slot({"lenovo": 1}, ("lenovo",), "worker", _ticket("second", backends=("lenovo",)), poll_s=0.05) as b:
            got["backend"], got["at"] = b, time.monotonic()

    with hold_slot({"lenovo": 1}, ("lenovo",), "worker", _ticket("first", backends=("lenovo",))):
        thread = threading.Thread(target=later)
        thread.start()
        time.sleep(0.4)
        queued = waiting()
        released_at = time.monotonic()
    thread.join(5)

    assert [t.run_id for t in queued] == ["second"]
    assert got["backend"] == "lenovo" and got["at"] >= released_at
    assert waiting() == ()


def test_queue_wait_times_out():
    with hold_slot({"lenovo": 1}, ("lenovo",), "worker", _ticket("first")):
        with pytest.raises(slots.SlotTimeout):
            with hold_slot({"lenovo": 1}, ("lenovo",), "worker", _ticket("second"), max_wait_s=0.2, poll_s=0.05):
                pass


def test_holders_report_who_uses_which_slot():
    with hold_slot(CAPACITY, ("nvidia",), "worker", _ticket("run-1")):
        rows = holders(CAPACITY, {"nvidia": 1})

    busy = [r for r in rows if r.holder is not None]
    assert [(r.backend, r.role, r.holder.run_id) for r in busy] == [("nvidia", "worker", "run-1")]
    assert len([r for r in rows if r.role == "worker"]) == 4  # nvidia 2 + lenovo 1 + mac 1
    assert all(r.holder is None for r in holders(CAPACITY, {}))


def _hold_and_die(home, ready):
    import os

    os.environ["HOME"] = home
    try_acquire({"lenovo": 1}, ("lenovo",), "worker", _ticket("dead"))
    ready.set()
    time.sleep(30)


def test_slot_of_a_killed_process_is_free_again(home):
    """Unlike v1 claims (HANDOFF MEDIUM 5), a dead holder can never keep a slot."""
    ctx = multiprocessing.get_context("fork")
    ready = ctx.Event()
    proc = ctx.Process(target=_hold_and_die, args=(str(home), ready))
    proc.start()
    ready.wait(5)

    assert try_acquire({"lenovo": 1}, ("lenovo",), "worker", _ticket("x")) is None
    proc.kill()
    proc.join(5)
    assert try_acquire({"lenovo": 1}, ("lenovo",), "worker", _ticket("y")) is not None


@pytest.mark.parametrize("backends", [(), ("removed",)])
def test_no_capacity_fails_fast_instead_of_queueing(backends):
    started = time.monotonic()

    with pytest.raises(Exception, match="нет слотов"):
        with hold_slot(CAPACITY, backends, "worker", _ticket("z")):
            pass
    assert time.monotonic() - started < 1
