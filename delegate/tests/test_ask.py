import json
import os
import stat

import pytest

from conftest import git, write_cluster_env
from localai import slots
from localai.ask import run_ask
from localai.config import load_config
from localai.errors import DelegateError
from localai.paths import ask_log
from localai.slots import Ticket, try_acquire


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def nodes(tmp_path, fake_backend):
    mac, lenovo, nvidia = fake_backend(), fake_backend(), fake_backend()
    return load_config(write_cluster_env(tmp_path, mac.host_port, lenovo.host_port, nvidia.host_port)), nvidia


def test_ask_answers_read_only_on_mac_and_logs(repo, nodes, fake_claude):
    cfg, _ = nodes
    fake_claude.program(ask=[{"result": "add() is in calc.py:1"}])

    report = run_ask(cfg, repo, "/where is add?", "auto", 30, dict(os.environ))

    assert (report["status"], report["answer"], report["backend"]) == ("ok", "add() is in calc.py:1", "mac")
    call = fake_claude.calls("ask")[0]
    assert call["argv"][call["argv"].index("--tools") + 1] == "Read,Glob,Grep"
    assert "--no-session-persistence" in call["argv"] and "--restricted" in call["argv"]
    assert call["stdin"].startswith("Codebase question from the architect")
    assert call["cwd"] == os.path.realpath(repo)
    entry = json.loads(ask_log().read_text().splitlines()[-1])
    assert (entry["backend"], entry["status"]) == ("mac", "ok")
    assert stat.S_IMODE(ask_log().stat().st_mode) == 0o600


def test_ask_never_uses_nvidia_on_auto_even_in_cloud_repo(repo, nodes, fake_claude):
    cfg, nvidia = nodes
    git(repo, "config", "local-ai.cloud", "true")
    fake_claude.program(ask=[{"result": "x"}])

    assert run_ask(cfg, repo, "q", "auto", 30, dict(os.environ))["backend"] == "mac"
    assert nvidia.requests == []  # not even probed: its RPM is for workers


def test_explicit_nvidia_needs_cloud(repo, nodes, fake_claude):
    cfg, _ = nodes

    with pytest.raises(DelegateError, match="облако"):
        run_ask(cfg, repo, "q", "nvidia", 30, dict(os.environ))


def test_busy_mac_review_slot_sends_ask_to_lenovo(repo, nodes, fake_claude):
    cfg, _ = nodes
    fake_claude.program(ask=[{"result": "x"}])
    held = try_acquire({"mac": 1}, ("mac",), "review", Ticket("other", "/r", "review", ("mac",), 1, 0.0))

    report = run_ask(cfg, repo, "q", "auto", 30, dict(os.environ))

    assert report["backend"] == "lenovo"
    slots.release(held[1])


def test_long_answer_is_capped_at_300_words(repo, nodes, fake_claude):
    cfg, _ = nodes
    fake_claude.program(ask=[{"result": " ".join(f"w{i}" for i in range(400))}])

    answer = run_ask(cfg, repo, "q", "auto", 30, dict(os.environ))["answer"]

    assert len(answer.split()) == 301 and answer.endswith("…")


def test_failed_ask_is_an_error(repo, nodes, fake_claude):
    cfg, _ = nodes
    fake_claude.program(ask=[{"raw": "boom", "exit": 1}])

    report = run_ask(cfg, repo, "q", "auto", 30, dict(os.environ))

    assert report["status"] == "error" and report["answer"] is None and report["error"]


def test_no_local_node_is_cluster_down(repo, tmp_path, dead_host_port, fake_claude):
    cfg = load_config(write_cluster_env(tmp_path, dead_host_port, dead_host_port))

    report = run_ask(cfg, repo, "q", "auto", 30, dict(os.environ))

    assert report["status"] == "cluster_down" and fake_claude.calls() == []


def test_empty_question_is_rejected(repo, nodes):
    with pytest.raises(DelegateError):
        run_ask(nodes[0], repo, "   ", "auto", 30, dict(os.environ))
