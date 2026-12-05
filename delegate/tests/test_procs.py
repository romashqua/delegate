import os
import stat
import sys
import time

from localai.procs import allowlisted_env, run_process, write_private


def test_allowlisted_env_keeps_only_basic_variables():
    source = {
        "PATH": "/bin", "HOME": "/h", "LANG": "C", "LC_ALL": "C", "TERM": "xterm", "TMPDIR": "/t", "USER": "u",
        "SHELL": "/bin/zsh", "LOGNAME": "u", "GITHUB_TOKEN": "g", "AWS_SECRET_ACCESS_KEY": "a", "OPENAI_BASE_URL": "o",
        "ANTHROPIC_API_KEY": "k", "SSH_AUTH_SOCK": "/s", "DATABASE_URL": "postgres://x",
    }

    env = allowlisted_env(source)

    assert env == {k: source[k] for k in ("PATH", "HOME", "LANG", "LC_ALL", "TERM", "TMPDIR", "USER", "SHELL", "LOGNAME")}
    assert source["GITHUB_TOKEN"] == "g"


def test_allowlisted_env_adds_extra_values():
    env = allowlisted_env({"PATH": "/bin", "SECRET": "x"}, {"ANTHROPIC_MODEL": "m"})

    assert env == {"PATH": "/bin", "ANTHROPIC_MODEL": "m"}


def test_run_process_captures_output_and_exit_code(tmp_path):
    result = run_process(["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], cwd=tmp_path, env={}, timeout_s=10)

    assert (result.exit_code, result.timed_out) == (3, False)
    assert result.stdout.strip() == "out" and result.stderr.strip() == "err"


def test_run_process_feeds_stdin(tmp_path):
    result = run_process(["/bin/cat"], cwd=tmp_path, env={}, timeout_s=10, stdin_text="привет")

    assert result.stdout == "привет"


def test_invalid_utf8_output_is_replaced_not_raised(tmp_path):
    """Regression (HANDOFF MEDIUM 8): strict decoding used to crash with a traceback."""
    result = run_process(["/usr/bin/printf", "ok\\377\\n"], cwd=tmp_path, env={}, timeout_s=10)

    assert result.exit_code == 0
    assert result.stdout.startswith("ok�")


def test_timeout_kills_the_whole_process_group(tmp_path):
    """Regression (HANDOFF LOW 10): a timeout used to kill only the direct child."""
    marker = tmp_path / "late"
    script = f"(sleep 2; touch {marker}) & sleep 30"
    started = time.monotonic()

    result = run_process(["/bin/sh", "-c", script], cwd=tmp_path, env={}, timeout_s=1)
    time.sleep(2.5)

    assert result.timed_out and result.exit_code is None
    assert time.monotonic() - started < 10
    assert not marker.exists()


def test_missing_binary_is_reported_as_exit_127(tmp_path):
    result = run_process([str(tmp_path / "nope")], cwd=tmp_path, env={}, timeout_s=5)

    assert result.exit_code == 127
    assert "nope" in result.stderr


def test_log_file_is_private_and_contains_argv_and_output(tmp_path):
    log = tmp_path / "logs" / "step.log"

    run_process([sys.executable, "-c", "print('hello')"], cwd=tmp_path, env={}, timeout_s=10, log_path=log)

    assert stat.S_IMODE(log.stat().st_mode) == 0o600
    assert stat.S_IMODE(log.parent.stat().st_mode) == 0o700
    assert "hello" in log.read_text()


def test_write_private_tightens_existing_file(tmp_path):
    path = tmp_path / "f.json"
    path.write_text("old")
    os.chmod(path, 0o644)

    write_private(path, "new")

    assert path.read_text() == "new"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_tail_keeps_last_lines():
    from localai.procs import CommandResult

    result = CommandResult(1, "\n".join(str(i) for i in range(100)), "err", False)

    assert result.tail(3).splitlines() == ["98", "99", "err"]


def test_stop_all_kills_children_of_other_threads_and_blocks_new_ones(tmp_path, monkeypatch):
    import threading

    from localai import procs

    results = []
    thread = threading.Thread(target=lambda: results.append(
        run_process(["/bin/sh", "-c", "sleep 30"], cwd=tmp_path, env={}, timeout_s=60)))
    thread.start()
    deadline = time.monotonic() + 5
    while not procs._LIVE_GROUPS and time.monotonic() < deadline:
        time.sleep(0.05)

    procs.stop_all()
    thread.join(5)
    refused = run_process(["/bin/echo", "hi"], cwd=tmp_path, env={}, timeout_s=5)

    assert results and results[0].exit_code != 0
    assert refused.exit_code == 127 and "останавливается" in refused.stderr


def test_idle_watchdog_kills_a_silent_group(tmp_path):
    """s316-19: a hung flutter_tester printed nothing for 600 s; no output for idle_s kills the group."""
    marker = tmp_path / "late"
    script = f"echo a; (sleep 2; touch {marker}) & sleep 30"
    started = time.monotonic()

    result = run_process(["/bin/sh", "-c", script], cwd=tmp_path, env={}, timeout_s=60, idle_s=1)
    time.sleep(2.5)

    assert result.timed_out and result.exit_code is None
    assert time.monotonic() - started <= 6
    assert result.stdout.strip() == "a"
    assert "[нет вывода 1 с]" in result.stderr
    assert not marker.exists()


def test_idle_watchdog_spares_a_process_that_keeps_printing(tmp_path):
    script = "for i in 1 2 3 4 5; do echo $i; echo e$i >&2; sleep 0.4; done; exit 2"

    result = run_process(["/bin/sh", "-c", script], cwd=tmp_path, env={}, timeout_s=30, idle_s=1)

    assert (result.exit_code, result.timed_out) == (2, False)
    assert result.stdout.split() == ["1", "2", "3", "4", "5"]
    assert result.stderr.split() == ["e1", "e2", "e3", "e4", "e5"]


def test_idle_watchdog_still_honours_the_overall_timeout(tmp_path):
    script = "while true; do echo x; sleep 0.2; done"
    started = time.monotonic()

    result = run_process(["/bin/sh", "-c", script], cwd=tmp_path, env={}, timeout_s=1, idle_s=5)

    assert result.timed_out and result.exit_code is None
    assert time.monotonic() - started < 6
    assert "[таймаут 1 с]" in result.stderr


def test_idle_watchdog_feeds_stdin(tmp_path):
    result = run_process(["/bin/cat"], cwd=tmp_path, env={}, timeout_s=10, stdin_text="привет", idle_s=5)

    assert result.stdout == "привет" and result.exit_code == 0
