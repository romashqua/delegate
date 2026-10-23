import argparse
import json
import stat
import sys
from pathlib import Path

import pytest

from conftest import GOOD_BODY, TEST_CMD, git, write_cluster_env
from localai import cli, commands, slots
from localai.batch import Step
from localai.paths import state_root, worktrees_dir

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def env_file(tmp_path, fake_backend, dead_host_port):
    return write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port, fake_backend(451).host_port)


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_status_lists_backends_slots_tools_and_geo_block(capsys, env_file, repo, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)

    code, out = _main(capsys, "--env-file", str(env_file), "status")

    backends = {b["name"]: b for b in out["backends"]}
    assert code == 0 and out["status"] == "ok" and out["cloud"] is False
    assert backends["mac"]["healthy"] and backends["mac"]["slots"]["worker"] == {"busy": 0, "total": 1}
    assert backends["mac"]["busy"] is False
    assert "не проверялся" in backends["nvidia"]["detail"]  # cloud is off here: NVIDIA not contacted
    assert backends["nvidia"]["allowed"] is False
    git(repo, "config", "local-ai.cloud", "true")
    _, cloudy = _main(capsys, "--env-file", str(env_file), "status")
    nvidia = next(b for b in cloudy["backends"] if b["name"] == "nvidia")
    assert not nvidia["healthy"] and "451" in nvidia["detail"] and nvidia["allowed"] is True
    assert out["tools"]["claude"] == str(fake_claude.path) and out["tools"]["sandbox"]


def test_status_with_all_backends_down_needs_action(capsys, tmp_path, dead_host_port):
    env = write_cluster_env(tmp_path, dead_host_port, dead_host_port)

    code, out = _main(capsys, "--env-file", str(env), "status")

    assert (code, out["status"]) == (1, "cluster_down")


def test_missing_config_is_json_exit_2(capsys, tmp_path):
    code, out = _main(capsys, "--env-file", str(tmp_path / "nope.env"), "status")

    assert (code, out["status"]) == (2, "error") and "cluster.env.example" in out["error"]


def test_bad_arguments_are_json_exit_2(capsys):
    code, out = _main(capsys, "run", "--worker", "fireworks")

    assert code == 2 and out["status"] == "error" and "аргументы" in out["error"]


def test_unexpected_exception_is_json_not_traceback(capsys, monkeypatch):
    """Regression (HANDOFF MEDIUM 8): any failure path prints JSON."""
    def boom(args):
        raise RuntimeError("kaputt")

    monkeypatch.setattr(commands, "cmd_ps", boom)

    code, out = _main(capsys, "ps")

    assert code == 2 and "RuntimeError: kaputt" in out["error"]
    log = state_root() / "crash.log"
    assert "Traceback" in log.read_text() and stat.S_IMODE(log.stat().st_mode) == 0o600


def test_sigterm_unwinds_to_json(capsys, monkeypatch):
    def interrupted(args):
        raise cli.Interrupted("SIGTERM")

    monkeypatch.setattr(commands, "cmd_ps", interrupted)

    code, out = _main(capsys, "ps")

    assert code == 130 and out["error"] == "прервано сигналом"


def test_cloud_on_off_status(capsys, repo, monkeypatch):
    monkeypatch.chdir(repo)

    assert _main(capsys, "cloud", "on")[1]["cloud"] is True
    assert git(repo, "config", "--local", "--get", "local-ai.cloud").strip() == "true"
    assert _main(capsys, "cloud", "status")[1]["cloud"] is True
    assert _main(capsys, "cloud", "off")[1]["cloud"] is False


@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--scope", "/etc/passwd"], "вне репозитория"),
        (["--scope", "calc.py", "--read", "calc.py"], "--read"),
        (["--scope", "calc.py", "--worker", "nvidia"], "delegate cloud on"),
        (["--scope", "calc.py", "--timeout", "0"], "--timeout"),
        (["--scope", "calc.py", "--test", "--evil"], "--test"),
    ],
)
def test_run_input_errors_exit_2(capsys, env_file, repo, spec_file, monkeypatch, fake_claude, extra, message):
    monkeypatch.chdir(repo)

    code, out = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), *extra)

    assert code == 2 and message in out["error"]


def test_empty_spec_exit_2(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    spec = tmp_path / "empty.md"
    spec.write_text("  \n")

    code, out = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec), "--scope", "calc.py")

    assert code == 2 and "пуст" in out["error"]


def _program_good(fake_claude):
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY}}])


@darwin_only
def test_run_merge_squash_and_clean_done(capsys, env_file, repo, spec_file, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)
    _program_good(fake_claude)

    code, run = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc.py",
                      "--test", TEST_CMD)
    assert (code, run["status"]) == (0, "ok")

    code, merged = _main(capsys, "merge", run["run_id"], "--squash")
    assert (code, merged["status"], merged["into"]) == (0, "ok", "main")
    assert (repo / "calc.py").read_text() == GOOD_BODY
    assert git(repo, "log", "-1", "--format=%an").strip() == "Owner"

    code, cleaned = _main(capsys, "clean", "--done")
    assert cleaned["cleaned"] == [run["run_id"]]
    assert not Path(run["worktree"]).exists()
    assert run["branch"] not in git(repo, "branch", "--list")


@darwin_only
def test_merge_refuses_dirty_main_and_reports_conflicts(capsys, env_file, repo, spec_file, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)
    _program_good(fake_claude)
    _, run = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc.py")
    (repo / "calc.py").write_text("local edit\n")

    code, out = _main(capsys, "merge", run["run_id"])
    assert code == 2 and "незакоммиченные" in out["error"]

    git(repo, "commit", "-qam", "conflicting edit")
    code, out = _main(capsys, "merge", run["run_id"])
    assert (code, out["status"]) == (1, "conflict")
    assert (repo / "calc.py").read_text() == "local edit\n"


@darwin_only
def test_clean_single_run_removes_worktree_branch_and_config(capsys, env_file, repo, spec_file, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)
    fake_claude.program(worker=[{"result": "nothing"}])
    _, run = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc.py")

    code, out = _main(capsys, "clean", run["run_id"])

    assert (code, out["cleaned"]) == (0, [run["run_id"]])
    assert not (worktrees_dir() / run["run_id"]).exists()
    code, out = _main(capsys, "merge", run["run_id"])
    assert code == 2


def test_clean_needs_exactly_one_target(capsys, repo, monkeypatch):
    monkeypatch.chdir(repo)

    assert _main(capsys, "clean")[0] == 2


def test_answer_for_unknown_or_invalid_run(capsys, env_file):
    assert _main(capsys, "--env-file", str(env_file), "answer", "../../x", "hi")[1]["error"].startswith("недопустимый")
    assert "нет запуска" in _main(capsys, "--env-file", str(env_file), "answer", "20261002-120000-abcdef", "hi")[1]["error"]


def test_ps_and_stats_exit_0(capsys, env_file, repo):
    assert _main(capsys, "--env-file", str(env_file), "ps")[1]["status"] == "ok"
    code, out = _main(capsys, "stats", "--since", "7", "--repo", str(repo))
    assert code == 0 and out["repo"] == str(repo)


def test_ui_rejects_bad_port_before_binding(capsys, env_file):
    code, out = _main(capsys, "--env-file", str(env_file), "ui", "--port", "70000", "--no-open")
    assert code == 2 and "--port" in out["error"]


def test_signal_handler_stops_children_and_raises(monkeypatch):
    import signal as signal_module

    stopped = []
    monkeypatch.setattr(cli.procs, "stop_all", lambda: stopped.append(True))

    with pytest.raises(cli.Interrupted, match="SIGTERM"):
        cli._on_signal(signal_module.SIGTERM, None)
    assert stopped == [True]


def test_cloud_refusal_leaves_no_run_directory(capsys, env_file, repo, spec_file, monkeypatch):
    from localai.paths import runs_dir

    monkeypatch.chdir(repo)

    _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc.py", "--worker", "nvidia")

    assert not runs_dir().exists() or not any(runs_dir().iterdir())


def test_queue_add_with_scope_records_a_direct_goal(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text("# Add calc.add\n\nImplement it.")

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal),
                      "--scope", "calc.py", "--read", "README.md", "--size", "big")

    assert code == 0
    assert out["goal"]["direct"] == {"scope": ["calc.py"], "read": ["README.md"], "size": "big"}


def test_queue_add_without_scope_is_a_planned_goal_and_read_alone_is_refused(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text("Build it.")

    _, planned = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal))
    code, refused = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--read", "a.py")

    assert planned["goal"]["direct"] is None
    assert code != 0 and "--scope" in refused["error"]


def test_queue_add_resolves_scope_from_the_current_directory_and_checks_it_now(capsys, env_file, repo, tmp_path,
                                                                               monkeypatch):
    (repo / "pkg").mkdir()
    (repo / "pkg" / "calc.py").write_text("")
    monkeypatch.chdir(repo / "pkg")
    goal = tmp_path / "goal.md"
    goal.write_text("Build it.")

    _, nested = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--scope", "calc.py")
    code, escaped = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--scope", "../../x.py")
    size_code, _ = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--size", "big")

    assert nested["goal"]["direct"]["scope"] == ["pkg/calc.py"]
    assert code != 0 and escaped["status"] == "error"
    assert size_code != 0


# --- --integration -------------------------------------------------------------------------------------------------

@pytest.mark.parametrize(
    ("extra", "message"),
    [
        (["--test", "go test ./calc", "--integration", "./other"], "не покрывает ни одного пути scope"),
        (["--test", "go test ./calc", "--integration", "./calc;rm"], "пакет"),
        (["--integration", "./calc"], "integration требует test"),
    ],
)
def test_run_refuses_bad_integration_before_any_worktree(capsys, env_file, repo, spec_file, monkeypatch, extra, message):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(commands, "start_run", lambda *a, **k: pytest.fail("a run must not start"))

    code, out = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc/x.go",
                      *extra)

    assert code == 2 and message in out["error"]


def test_run_passes_integration_packages_into_the_request(capsys, env_file, repo, spec_file, monkeypatch):
    monkeypatch.chdir(repo)
    seen = []
    monkeypatch.setattr(commands, "start_run", lambda cfg, request, *a, **k: seen.append(request))
    monkeypatch.setattr(commands, "build_report", lambda state: {"status": "ok"})

    code, _ = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec_file), "--scope", "calc/x.go",
                    "--test", "go test ./calc", "--integration", "./calc", "--integration", "./calc/...")

    assert code == 0 and seen[0].integration == ("./calc", "./calc/...")


def test_batch_step_carries_integration_into_the_request(env_file, repo, spec_file, monkeypatch):
    seen = []
    monkeypatch.setattr(commands, "start_run", lambda cfg, request, *a, **k: seen.append(request))
    monkeypatch.setattr(commands, "build_report", lambda state: {"status": "ok"})
    step = Step("A", str(spec_file), ("calc/x.go",), (), "go test ./calc", "small", "auto", "none", 0, "claude",
                "claude", "off", 60, None, integration=("./calc",))

    commands._batch_step(commands._config(argparse.Namespace(env_file=str(env_file))), step, None, repo)

    assert seen[0].integration == ("./calc",) and seen[0].test == "go test ./calc"
