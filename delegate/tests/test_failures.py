"""Failure paths: interrupts, errors mid-run, queue timeouts, rollbacks. No run may stay 'running'."""
import os
import sys
import time

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import auto_tasks, pipeline, slots, workspace
from localai.auto import run_auto
from localai.auto_state import iter_autos
from localai.config import load_config
from localai.errors import DelegateError
from localai.housekeeping import clean_run
from localai.paths import worktrees_dir
from localai.report import build_report
from localai.scope_rules import build_scope
from localai.slots import Ticket, capacity, try_acquire
from localai.state import RunRequest, iter_states, load_state

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
GOOD = {"write": {"calc.py": GOOD_BODY}, "result": "done"}


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cfg(tmp_path, fake_backend):
    return load_config(write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port,
                                         fake_backend().host_port))


def _request(repo, **overrides):
    base = dict(repo=str(repo), spec="Implement add.", scope=("calc.py",), read=(), test=TEST_CMD, size="small",
                worker="auto", reviewer="auto", fix_rounds=0, questions="session", arbiter="session", timeout_s=60)
    return RunRequest(**{**base, **overrides})


def _start(cfg, repo, **overrides):
    request = _request(repo, **overrides)
    return pipeline.start_run(cfg, request, build_scope(repo, repo, request.scope, request.read), dict(os.environ))


def _only_state():
    states, _ = iter_states()
    assert len(states) == 1
    return states[0]


def test_interrupt_mid_run_is_recorded_and_the_run_can_be_cleaned(repo, cfg, fake_claude, monkeypatch):
    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(pipeline, "call_worker", interrupted)

    with pytest.raises(KeyboardInterrupt):
        _start(cfg, repo)

    state = _only_state()
    assert (state.phase, state.status) == ("done", "error") and "прервано" in state.error
    assert clean_run(state.run_id)["cleaned"] == [state.run_id]


def test_delegate_error_mid_run_ends_as_error(repo, cfg, fake_claude, monkeypatch):
    def broken(*args, **kwargs):
        raise DelegateError("git сломался")

    monkeypatch.setattr(pipeline, "call_worker", broken)

    state = _start(cfg, repo)

    assert (state.status, state.error) == ("error", "git сломался")
    assert load_state(state.run_id).phase == "done"


def test_queue_timeout_ends_as_cluster_down(repo, cfg, fake_claude, monkeypatch):
    monkeypatch.setattr(slots, "QUEUE_MAX_WAIT_S", 0.3)
    ticket = Ticket("other", "/r", "worker", ("mac", "lenovo"), 1, time.time())
    held = [try_acquire(capacity(cfg.backends, "worker"), (name,), "worker", ticket)[1] for name in ("mac", "lenovo")]

    state = _start(cfg, repo)

    assert state.status == "cluster_down" and any("не освободился" in n for n in state.notes)
    for fd in held:
        slots.release(fd)


def test_half_created_run_is_rolled_back(repo, cfg, fake_claude, monkeypatch):
    def broken_copy(*args, **kwargs):
        raise DelegateError("copy failed")

    monkeypatch.setattr(workspace, "copy_read_files", broken_copy)

    with pytest.raises(DelegateError, match="copy failed"):
        _start(cfg, repo, read=("docs/design.md",))

    assert not worktrees_dir().exists() or not any(worktrees_dir().iterdir())
    assert "local-ai/" not in git(repo, "branch", "--list")


def _question_run(cfg, repo, fake_claude, **overrides):
    fake_claude.program(worker=[{"result": "ASK_ARCHITECT: floats?"}, GOOD],
                        claude=[{"raw": "boom", "exit": 1}], scout=[{"result": "brief"}])
    state = _start(cfg, repo, **overrides)
    assert state.status == "question"
    return state


def test_answer_refuses_nvidia_after_cloud_off(repo, cfg, fake_claude):
    git(repo, "config", "local-ai.cloud", "true")
    state = _question_run(cfg, repo, fake_claude, size="big")
    assert state.worker.backend == "nvidia"
    git(repo, "config", "local-ai.cloud", "false")

    with pytest.raises(DelegateError, match="облако"):
        pipeline.answer_run(cfg, state.run_id, "yes", dict(os.environ))
    assert load_state(state.run_id).phase == "question"


def test_answer_while_backend_busy_keeps_the_question_open(repo, cfg, fake_claude, monkeypatch):
    state = _question_run(cfg, repo, fake_claude)
    monkeypatch.setattr(slots, "QUEUE_MAX_WAIT_S", 0.3)
    held = try_acquire({"mac": 1}, ("mac",), "worker", Ticket("other", "/r", "worker", ("mac",), 1, time.time()))

    with pytest.raises(DelegateError, match="занят"):
        pipeline.answer_run(cfg, state.run_id, "yes", dict(os.environ))

    saved = load_state(state.run_id)
    assert saved.phase == "question" and saved.questions[-1].a is None
    slots.release(held[1])


def test_arbiter_failure_after_answer_needs_a_human(repo, cfg, fake_claude):
    state = _question_run(cfg, repo, fake_claude, arbiter="claude")

    final = pipeline.answer_run(cfg, state.run_id, "yes", dict(os.environ))

    report = build_report(final)
    assert report["status"] == "needs_human" and report["arbiter"]["verdict"] == "error"


def test_interrupted_auto_is_recorded(repo, cfg, fake_claude, monkeypatch):
    plan = '{"tasks": [{"id": "a", "title": "a", "spec": "s", "scope": ["calc.py"], "size": "small"}]}'
    fake_claude.program(scout=[{"result": "brief"}], claude=[{"match": "Plan the goal", "result": plan}])

    def interrupted(*args, **kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(auto_tasks, "_run_one", interrupted)

    with pytest.raises(KeyboardInterrupt):
        run_auto(cfg, repo, "goal", None, 2, 60, dict(os.environ))

    (auto,) = iter_autos()
    assert (auto.phase, auto.status) == ("done", "error") and "прервано" in auto.error
