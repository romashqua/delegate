import json

import pytest

from conftest import write_cluster_env
from localai import cli, commands


@pytest.fixture
def env_file(tmp_path, fake_backend):
    return write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port)


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.mark.parametrize("budget", ["0", "101"])
def test_auto_rejects_a_budget_out_of_range(capsys, env_file, repo, monkeypatch, budget):
    monkeypatch.chdir(repo)

    code, out = _main(capsys, "--env-file", str(env_file), "auto", "--goal", "x", "--budget", budget)

    assert code == 2 and "--budget" in out["error"]


def test_auto_passes_the_budget_and_the_one_hour_default_timeout(capsys, env_file, repo, tmp_path, monkeypatch):
    seen = {}
    goal = tmp_path / "goal.md"
    goal.write_text("Implement add.\n", encoding="utf-8")
    monkeypatch.chdir(repo)
    monkeypatch.setattr(commands, "run_auto", lambda *a, **kw: seen.update(args=a, kw=kw) or _Stub())
    monkeypatch.setattr(commands, "build_auto_report", lambda state: {"status": "ok"})

    code, _ = _main(capsys, "--env-file", str(env_file), "auto", "--goal", str(goal), "--budget", "5")

    assert code == 0
    assert seen["kw"]["budget"] == 5 and seen["args"][5] == 3600


def test_resume_reports_the_resumed_run(capsys, env_file, monkeypatch):
    seen = {}
    monkeypatch.setattr(commands, "resume_auto", lambda cfg, auto_id, *a, **kw: seen.update(id=auto_id) or _Stub())
    monkeypatch.setattr(commands, "build_auto_report", lambda state: {"status": "ok"})

    code, out = _main(capsys, "--env-file", str(env_file), "resume", "auto-20261002-225310-7353c5")

    assert (code, out["status"], seen["id"]) == (0, "ok", "auto-20261002-225310-7353c5")


def test_resume_rejects_a_malformed_id(capsys, env_file):
    code, out = _main(capsys, "--env-file", str(env_file), "resume", "../etc")

    assert code == 2 and "auto-" in out["error"]


class _Stub:
    pass


def test_queue_add_ls_rm_round_trip(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text("Implement add.\n", encoding="utf-8")

    code, added = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--budget", "4")
    _, listed = _main(capsys, "--env-file", str(env_file), "queue", "ls")
    _, removed = _main(capsys, "--env-file", str(env_file), "queue", "rm", added["goal"]["id"])

    assert code == 0 and added["goal"]["repo"] == str(repo) and added["goal"]["budget"] == 4
    assert [g["id"] for g in listed["goals"]] == [added["goal"]["id"]]
    assert removed["goal"]["status"] == "cancelled"


def test_queue_add_outside_a_repository_is_an_input_error(capsys, env_file, tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    goal = tmp_path / "goal.md"
    goal.write_text("x\n", encoding="utf-8")

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal))

    assert code == 2 and out["status"] == "error"


def test_autopilot_once_reports_the_goals_it_ran(capsys, env_file, monkeypatch):
    seen = {}
    monkeypatch.setattr(commands, "autopilot", lambda cfg, store, env, once: seen.update(once=once) or ())

    code, out = _main(capsys, "--env-file", str(env_file), "autopilot", "--once")

    assert (code, out["status"], out["goals"], seen["once"]) == (0, "ok", [], True)
