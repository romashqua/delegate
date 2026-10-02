"""The cluster as one mechanism: big-task pool, cross-review pairing, slots and queueing, scouts."""
import os
import sys
import threading
import time
from pathlib import Path

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import pipeline, slots
from localai.config import load_config
from localai.report import build_report
from localai.scope_rules import build_scope
from localai.slots import Ticket, capacity, try_acquire
from localai.state import RunRequest, run_dir

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
GOOD = {"write": {"calc.py": GOOD_BODY}, "result": "implemented add"}
BRIEF = "calc.py:1-2 holds add(); tests use python -c. Reuse nothing else."


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def nodes(tmp_path, fake_backend):
    mac, lenovo, nvidia = fake_backend(), fake_backend(), fake_backend()
    cfg = load_config(write_cluster_env(tmp_path, mac.host_port, lenovo.host_port, nvidia.host_port))
    return cfg, mac, lenovo, nvidia


def _request(repo, **overrides):
    base = dict(
        repo=str(repo), spec="Implement add(a, b) in calc.py.", scope=("calc.py",), read=(), test=TEST_CMD,
        size="big", worker="auto", reviewer="auto", fix_rounds=0, questions="session", arbiter="session",
        timeout_s=60,
    )
    return RunRequest(**{**base, **overrides})


def _start(cfg, repo, **overrides):
    request = _request(repo, **overrides)
    state = pipeline.start_run(cfg, request, build_scope(repo, repo, request.scope, request.read), dict(os.environ))
    return state, build_report(state)


def _hold(cfg, backend, role="worker"):
    """Occupy every slot of a backend, as other delegate processes would."""
    count = capacity(cfg.backends, role)[backend]
    ticket = Ticket("other-run", "/elsewhere", role, (backend,), 1, time.time())
    return [try_acquire({backend: count}, (backend,), role, ticket)[1] for _ in range(count)]


def test_big_task_in_cloud_repo_goes_to_nvidia_and_lenovo_reviews(repo, nodes, fake_claude):
    cfg, mac, lenovo, nvidia = nodes
    git(repo, "config", "local-ai.cloud", "true")
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])

    _, report = _start(cfg, repo)

    assert report["status"] == "ok"
    assert (report["worker"]["backend"], report["reviewer"]["backend"]) == ("nvidia", "lenovo")
    assert len(lenovo.posts()) == 1


def test_big_task_without_cloud_goes_to_lenovo_and_mac_reviews(repo, nodes, fake_claude):
    cfg, mac, _, nvidia = nodes
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])

    _, report = _start(cfg, repo)

    assert (report["worker"]["backend"], report["reviewer"]["backend"]) == ("lenovo", "mac")
    assert nvidia.requests == []


def test_busy_nvidia_hands_the_big_task_to_idle_lenovo_reviewed_by_nvidia(repo, nodes, fake_claude):
    cfg, *_ = nodes
    git(repo, "config", "local-ai.cloud", "true")
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])
    held = _hold(cfg, "nvidia")

    _, report = _start(cfg, repo)

    assert (report["worker"]["backend"], report["reviewer"]["backend"]) == ("lenovo", "nvidia")
    assert any("nvidia заняты" in n for n in report["notes"])
    for fd in held:
        slots.release(fd)


def test_run_waits_in_the_queue_while_its_backend_is_busy(repo, nodes, fake_claude):
    cfg, *_ = nodes
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])
    held = _hold(cfg, "lenovo")
    result = {}
    thread = threading.Thread(target=lambda: result.update(report=_start(cfg, repo)[1]))

    thread.start()
    deadline = time.monotonic() + 20
    while not slots.waiting() and time.monotonic() < deadline:
        time.sleep(0.05)
    queued = slots.waiting()
    assert fake_claude.calls("worker") == []
    for fd in held:
        slots.release(fd)
    thread.join(60)

    assert [t.role for t in queued] == ["worker"] and queued[0].backends == ("lenovo",)
    assert result["report"]["status"] == "ok"


def test_scout_brief_is_saved_and_prepended_to_the_worker_prompt(repo, nodes, fake_claude):
    cfg, *_ = nodes
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])

    state, report = _start(cfg, repo)

    scout_call = fake_claude.calls("scout")[0]
    worker_call = fake_claude.calls("worker")[0]
    assert scout_call["argv"][scout_call["argv"].index("--tools") + 1] == "Read,Glob,Grep"
    assert scout_call["env"]["ANTHROPIC_BASE_URL"].startswith("http://127.0.0.1")
    assert scout_call["cwd"] == os.path.realpath(state.worktree)
    assert worker_call["stdin"].startswith("Delegated task from the architect")
    assert BRIEF in worker_call["stdin"] and worker_call["stdin"].index(BRIEF) < worker_call["stdin"].index("## Specification")
    brief = run_dir(state.run_id) / "brief.md"
    assert brief.read_text().strip() == BRIEF and oct(brief.stat().st_mode)[-3:] == "600"
    assert report["scout"]["backend"] == "mac" and report["scout"]["ok"] is True


def test_scout_never_uses_nvidia(repo, tmp_path, fake_backend, dead_host_port, fake_claude):
    nvidia = fake_backend()
    cfg = load_config(write_cluster_env(tmp_path, dead_host_port, fake_backend().host_port, nvidia.host_port))
    git(repo, "config", "local-ai.cloud", "true")
    fake_claude.program(worker=[GOOD], scout=[{"result": BRIEF}])

    _, report = _start(cfg, repo)

    assert report["scout"]["backend"] == "lenovo"
    scout_env = fake_claude.calls("scout")[0]["env"]
    assert scout_env["ANTHROPIC_BASE_URL"] != nvidia.url


def test_scout_is_off_for_small_tasks_unless_asked(repo, nodes, fake_claude):
    cfg, *_ = nodes
    fake_claude.program(worker=[GOOD, GOOD], scout=[{"result": BRIEF}])

    _, small = _start(cfg, repo, size="small")
    _, forced = _start(cfg, repo, size="small", scout="on")

    assert "scout" not in small
    assert forced["scout"]["ok"] is True


def test_failed_scout_does_not_block_the_run(repo, nodes, fake_claude):
    cfg, *_ = nodes
    fake_claude.program(worker=[GOOD], scout=[{"raw": "crash", "exit": 1}])

    _, report = _start(cfg, repo)

    assert report["status"] == "ok"
    assert report["scout"]["ok"] is False
    assert any("разведка" in n for n in report["notes"])
    assert "Context brief" not in fake_claude.calls("worker")[0]["stdin"]


def test_review_waits_for_the_review_slot_not_the_worker_slot(repo, nodes, fake_claude):
    cfg, mac, *_ = nodes
    fake_claude.program(worker=[GOOD])
    held = _hold(cfg, "mac", role="worker")

    _, report = _start(cfg, repo, size="small", worker="lenovo", reviewer="mac")

    assert report["status"] == "ok" and len(mac.posts()) == 1
    for fd in held:
        slots.release(fd)
