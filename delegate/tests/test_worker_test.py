"""The worker's acceptance-test wrapper: a fixed command outside Claude Code's sandbox that runs the run's
--test inside delegate's own test sandbox, where tests may open localhost sockets."""
import os
import stat
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from localai import worker_test
from localai.claude_settings import worker_settings
from localai.config import ClusterConfig
from localai.errors import DelegateError
from localai.prompts import worker_system
from localai import sandbox
from localai.scope_rules import Scope
from localai.worker_test import WORKER_TEST_TIMEOUT_S, run_worker_tests, wrapper_script, write_wrapper


def test_wrapper_execs_delegate_with_an_empty_environment_and_fixed_arguments():
    text = wrapper_script("/py/bin/python3", Path("/d/delegate.py"), Path("/my env/cluster.env"), "R1",
                          Path("/Users/u"))

    lines = text.splitlines()
    assert lines[0] == "#!/bin/sh"
    assert lines[-1] == ("exec /usr/bin/env -i HOME=/Users/u PATH=/usr/bin:/bin:/usr/sbin:/sbin "
                         "/py/bin/python3 -I /d/delegate.py --env-file '/my env/cluster.env' worker-test R1")
    assert "$" not in text  # no arguments or variables from the caller reach delegate


def test_wrapper_bakes_the_given_path_quoted():
    text = wrapper_script("/py/bin/python3", Path("/d/delegate.py"), Path("/e"), "R1", Path("/Users/u"),
                          path="/opt/homebrew/bin:/my tools/bin:/usr/bin")

    assert " PATH='/opt/homebrew/bin:/my tools/bin:/usr/bin' /py/bin/python3 " in text.splitlines()[-1]


def test_trusted_path_keeps_only_absolute_entries():
    path = worker_test.trusted_path({"PATH": "/opt/homebrew/bin::.:bin:~/go/bin:/usr/bin"})

    assert path == "/opt/homebrew/bin:/usr/bin"


@pytest.mark.parametrize("environ", [{}, {"PATH": ""}, {"PATH": ".:bin"}])
def test_trusted_path_falls_back_to_the_safe_path(environ):
    assert worker_test.trusted_path(environ) == worker_test.SAFE_PATH


def test_write_wrapper_bakes_delegates_own_path(tmp_path, monkeypatch):
    """The pipeline's test step runs with delegate's PATH (the autopilot's has /opt/homebrew/bin): the
    worker's wrapper must find the same toolchains, or `go test` fails there with `go: command not found`."""
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:/usr/bin:/bin")
    env_file = tmp_path / "cluster.env"
    env_file.write_text("")

    text = write_wrapper(tmp_path / "run", "R3", env_file).read_text()

    assert " PATH=/opt/homebrew/bin:/usr/bin:/bin " in text


def test_write_wrapper_is_owner_only_and_executable(tmp_path):
    env_file = tmp_path / "cluster.env"
    env_file.write_text("")

    path = write_wrapper(tmp_path / "run", "R2", env_file)

    assert path == tmp_path / "run" / "worker-test"
    assert stat.S_IMODE(path.stat().st_mode) == 0o700
    text = path.read_text()
    assert sys.executable in text and str(env_file.resolve()) in text and text.rstrip().endswith("worker-test R2")


def test_worker_settings_exclude_only_the_exact_wrapper(tmp_path):
    wrapper = tmp_path / "run" / "worker-test"

    settings = worker_settings(tmp_path / "wt", tmp_path / ".git", Scope(("a.py",), ()), tmp_path / "t",
                               tmp_path / "repo", test_wrapper=wrapper)

    assert settings["sandbox"]["excludedCommands"] == [str(wrapper)]
    bash_rules = [rule for rule in settings["permissions"]["allow"] if rule.startswith("Bash")]
    assert bash_rules == [f"Bash({wrapper})"]
    assert settings["sandbox"]["allowUnsandboxedCommands"] is False


def test_worker_settings_without_wrapper_exclude_nothing(tmp_path):
    settings = worker_settings(tmp_path / "wt", tmp_path / ".git", Scope(("a.py",), ()), tmp_path / "t",
                               tmp_path / "repo")

    assert "excludedCommands" not in settings["sandbox"]
    assert not any(rule.startswith("Bash") for rule in settings["permissions"]["allow"])


def test_worker_with_wrapper_runs_it_alone_and_gets_no_socket_note():
    text = worker_system(("a.py",), (), "pytest -q t.py", Path("/s/runs/R/worker-test"))

    assert "`/s/runs/R/worker-test`" in text
    assert "no arguments" in text
    assert "`pytest -q t.py`" in text
    assert "PermissionError" not in text


def _state(tmp_path, phase="running", test="pytest -q", timeout_s=3600):
    request = SimpleNamespace(test=test, repo=str(tmp_path / "repo"), timeout_s=timeout_s)
    return SimpleNamespace(run_id="20261004-160000-abcdef", phase=phase, worktree=str(tmp_path / "wt"), request=request)


@pytest.fixture
def calls(tmp_path, home, monkeypatch):
    seen = []

    def fake_run_tests(cmd, box, timeout_s, log_path):
        seen.append((cmd, box, timeout_s, log_path))
        return sandbox.TestOutcome(True, 0, "3 passed", None)

    monkeypatch.setattr(worker_test, "run_tests", fake_run_tests)
    monkeypatch.setattr(worker_test.gitops, "common_dir", lambda repo: repo / ".git")
    return seen


def test_run_worker_tests_uses_the_run_sandbox_and_a_capped_timeout(tmp_path, calls, monkeypatch):
    monkeypatch.setattr(worker_test, "load_state", lambda run_id: _state(tmp_path))
    cfg = ClusterConfig((), None)

    payload = run_worker_tests(cfg, "20261004-160000-abcdef")

    assert payload == {"status": "ok", "passed": True, "tail": "3 passed", "error": None}
    cmd, box, timeout_s, log_path = calls[0]
    assert cmd == "pytest -q"
    assert box.wt == tmp_path / "wt" and box.repo == tmp_path / "repo"
    assert timeout_s == WORKER_TEST_TIMEOUT_S
    assert log_path.parent.name == "logs" and log_path.name.startswith("worker-tests-")


def test_run_worker_tests_reports_failures(tmp_path, home, monkeypatch):
    monkeypatch.setattr(worker_test, "load_state", lambda run_id: _state(tmp_path, timeout_s=60))
    monkeypatch.setattr(worker_test.gitops, "common_dir", lambda repo: repo / ".git")
    seen = []
    monkeypatch.setattr(worker_test, "run_tests",
                        lambda cmd, box, timeout_s, log: seen.append(timeout_s) or sandbox.TestOutcome(False, 1, "E", None))

    payload = run_worker_tests(ClusterConfig((), None), "20261004-160000-abcdef")

    assert payload["status"] == "failed" and payload["passed"] is False and seen == [60]


@pytest.mark.parametrize("phase,test", [("done", "pytest -q"), ("cleaned", "pytest -q"), ("running", None), ("running", "")])
def test_run_worker_tests_refuses_finished_runs_and_runs_without_tests(tmp_path, calls, monkeypatch, phase, test):
    monkeypatch.setattr(worker_test, "load_state", lambda run_id: _state(tmp_path, phase=phase, test=test))

    with pytest.raises(DelegateError):
        run_worker_tests(ClusterConfig((), None), "20261004-160000-abcdef")
    assert calls == []
