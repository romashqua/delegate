"""finish_round with the `integration` field: integration runs only after a green `test` and replaces its verdict."""
import os

import pytest

from conftest import GOOD_BODY, TEST_CMD, write_cluster_env
from localai import pipeline, slots, stages
from localai.config import load_config
from localai.report import build_report
from localai.sandbox import TestOutcome as Outcome
from localai.scope_rules import build_scope
from localai.state import RunRequest

GOOD = {"write": {"calc.py": GOOD_BODY}, "result": "implemented add"}
FIXED = {"write": {"calc.py": GOOD_BODY + "\n"}, "result": "fixed"}
GREEN = Outcome(True, 0, "ok", None)
RED = Outcome(False, 1, "FAIL integration pkg", None)
INFRA = Outcome(None, None, "", "Docker недоступен: нет сокета /var/run/docker.sock")


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


class Stub:
    """Replaces the sandboxed test step and the Docker step; records how often each ran."""

    def __init__(self, monkeypatch, tests=GREEN, integration=GREEN):
        self.tests, self.integration, self.test_runs, self.integration_runs = tests, integration, 0, []
        monkeypatch.setattr(stages, "_tests", self._test)
        monkeypatch.setattr(stages, "run_integration", self._integration)

    def _test(self, ctx, state, index):
        self.test_runs += 1
        return self.tests

    def _integration(self, packages, wt, tmp, timeout_s, log_path):
        self.integration_runs.append((packages, wt, tmp, timeout_s, log_path))
        return self.integration


def _start(tmp_path, fake_backend, repo, **overrides):
    cfg = load_config(write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port))
    base = dict(
        repo=str(repo), spec="Implement add(a, b) in calc.py.", scope=("calc.py",), read=(), test=TEST_CMD,
        size="small", worker="auto", reviewer="none", fix_rounds=0, questions="session", arbiter="session",
        timeout_s=60, integration=("./calc",),
    )
    request = RunRequest(**{**base, **overrides})
    scope = build_scope(repo, repo, request.scope, request.read)
    state = pipeline.start_run(cfg, request, scope, dict(os.environ))
    return state, build_report(state)


def test_green_test_and_red_integration_fail_the_round(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    stub = Stub(monkeypatch, integration=RED)
    fake_claude.program(worker=[GOOD])

    state, report = _start(tmp_path, fake_backend, repo)

    round_ = state.rounds[0]
    assert (round_.tests_passed, round_.integration_passed) == (False, False)
    assert round_.test_tail == "FAIL integration pkg" and round_.test_error is None
    assert report["status"] == "tests_failed" and report["test_tail"] == "FAIL integration pkg"
    packages, wt, tmp, timeout_s, log = stub.integration_runs[0]
    assert packages == ("./calc",) and str(wt) == state.worktree and tmp.name == state.run_id and timeout_s == 60
    assert log.name == "integration-0.log" and log.parent.name == "logs"


def test_red_integration_goes_to_a_fix_round_with_its_output(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    stub = Stub(monkeypatch, integration=RED)
    fake_claude.program(worker=[GOOD, FIXED])

    state, _ = _start(tmp_path, fake_backend, repo, fix_rounds=1)

    assert len(state.rounds) == 2 and len(stub.integration_runs) == 2
    assert "FAIL integration pkg" in fake_claude.calls("worker")[1]["stdin"]


def test_both_green(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    stub = Stub(monkeypatch)
    fake_claude.program(worker=[GOOD])

    state, report = _start(tmp_path, fake_backend, repo)

    round_ = state.rounds[0]
    assert (round_.tests_passed, round_.integration_passed, round_.test_tail) == (True, True, "")
    assert report["status"] == "ok" and stub.test_runs == 1 and len(stub.integration_runs) == 1


def test_red_test_never_reaches_integration(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    stub = Stub(monkeypatch, tests=Outcome(False, 1, "unit red", None))
    fake_claude.program(worker=[GOOD])

    state, _ = _start(tmp_path, fake_backend, repo)

    round_ = state.rounds[0]
    assert (round_.tests_passed, round_.integration_passed, round_.test_tail) == (False, None, "unit red")
    assert stub.integration_runs == []


def test_empty_integration_is_not_run(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    stub = Stub(monkeypatch)
    fake_claude.program(worker=[GOOD])

    state, report = _start(tmp_path, fake_backend, repo, integration=())

    assert stub.integration_runs == [] and state.rounds[0].integration_passed is None
    assert report["status"] == "ok"


def test_integration_infrastructure_error_is_an_error_not_a_fix_round(tmp_path, repo, fake_backend, fake_claude,
                                                                      monkeypatch):
    stub = Stub(monkeypatch, integration=INFRA)
    fake_claude.program(worker=[GOOD])

    state, report = _start(tmp_path, fake_backend, repo, fix_rounds=2)

    round_ = state.rounds[0]
    assert (round_.tests_passed, round_.integration_passed) == (None, None)
    assert report["status"] == "error" and "Docker недоступен" in report["error"]
    assert len(state.rounds) == 1 and len(stub.integration_runs) == 1


def test_report_round_view_carries_the_integration_verdict(tmp_path, repo, fake_backend, fake_claude, monkeypatch):
    Stub(monkeypatch, integration=RED)
    fake_claude.program(worker=[GOOD])

    _, red = _start(tmp_path, fake_backend, repo)

    assert red["rounds"][0]["integration_passed"] is False


def test_report_round_view_integration_is_true_when_green_and_null_when_not_run(tmp_path, repo, fake_backend,
                                                                              fake_claude, monkeypatch):
    Stub(monkeypatch)
    fake_claude.program(worker=[GOOD])

    _, green = _start(tmp_path, fake_backend, repo)
    _, none = _start(tmp_path, fake_backend, repo, integration=())

    assert green["rounds"][0]["integration_passed"] is True
    assert none["rounds"][0]["integration_passed"] is None
