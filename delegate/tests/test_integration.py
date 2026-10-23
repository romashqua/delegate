"""Go integration tests on Docker, outside the sandbox: package check, fixed argv, Docker pre-check, machine lock."""
import fcntl
from pathlib import Path

import pytest

from localai import integration
from localai.errors import DelegateError
from localai.integration import check_packages, run_integration
from localai.paths import state_root
from localai.procs import CommandResult


@pytest.mark.parametrize("packages, scope", [
    (("./services/billing",), ("services/billing/store.go",)),
    (("./services/billing",), ("./services/billing/",)),
    (("./services/billing/...",), ("services/billing/internal/db/",)),
    (("./services/billing/...",), ("services/billing",)),
    (("./pkg/testinfra", "./services/a/..."), ("services/a/x/y.go", "pkg/testinfra/t.go")),
])
def test_check_packages_accepts_packages_that_cover_scope(packages, scope):
    check_packages(packages, scope)


@pytest.mark.parametrize("package", [
    "./services/../etc", "./../x", "./a/./b", "./a//b", "./a;rm -rf x", "./a b", "./a$(id)", "/abs/path", "services/a",
    "./", ".", "./...", "./a...", "./a/.../b", "-race", "./-race", "./a\n./b",
])
def test_check_packages_refuses_malformed_packages(package):
    with pytest.raises(DelegateError, match="пакет"):
        check_packages((package,), ("a/x.go",))


def test_check_packages_refuses_a_package_outside_scope_with_its_number():
    with pytest.raises(DelegateError, match=r"integration\[1\].*\./other.*не покрывает ни одного пути scope"):
        check_packages(("./a", "./other"), ("a/x.go",))


def test_check_packages_exact_package_does_not_cover_deeper_files():
    with pytest.raises(DelegateError, match="не покрывает"):
        check_packages(("./a",), ("a/deep/x.go",))


def test_check_packages_prefix_is_not_a_path_prefix():
    with pytest.raises(DelegateError, match="не покрывает"):
        check_packages(("./svc/...",), ("svc2/x.go",))


# --- run_integration ---------------------------------------------------------------------------------------------

class Spy:
    def __init__(self, result=None):
        self.calls = []
        self.result = result or CommandResult(0, "ok  \tpkg\t0.1s", "", False)

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        return self.result


@pytest.fixture
def sock(tmp_path, monkeypatch):
    path = tmp_path / "docker.sock"
    path.write_text("")
    monkeypatch.setenv("DOCKER_HOST", f"unix://{path}")
    return path


@pytest.fixture
def spy(monkeypatch):
    fake = Spy()
    monkeypatch.setattr(integration, "run_process", fake)
    monkeypatch.setattr(integration.shutil, "which", lambda name, path=None: "/opt/go/bin/go")
    return fake


def _run(tmp_path, timeout_s=300, packages=("./services/a/...", "./pkg/b")):
    return run_integration(packages, tmp_path / "wt", tmp_path / "tmp", timeout_s, tmp_path / "logs" / "i.log")


def test_runs_a_fixed_argv_without_shell_in_the_worktree(tmp_path, sock, spy):
    outcome = _run(tmp_path)

    argv, kwargs = spy.calls[0]
    assert argv == ["/opt/go/bin/go", "test", "-tags", "integration", "-p", "1", "-count=1", "-timeout=300s",
                    "./services/a/...", "./pkg/b"]
    assert kwargs["cwd"] == tmp_path / "wt" and kwargs["timeout_s"] == 360
    assert kwargs["log_path"] == tmp_path / "logs" / "i.log"
    assert "shell" not in kwargs
    assert outcome.passed is True and outcome.exit_code == 0


def test_go_is_looked_up_on_the_trusted_path(tmp_path, sock, spy, monkeypatch):
    seen = {}

    def which(name, path=None):
        seen.update(name=name, path=path)
        return "/x/go"

    monkeypatch.setattr(integration.shutil, "which", which)
    monkeypatch.setenv("PATH", "/opt/homebrew/bin:relative/bin:/usr/bin")

    _run(tmp_path)

    assert seen == {"name": "go", "path": "/opt/homebrew/bin:/usr/bin"}


def test_environment_passes_docker_and_testcontainers_but_no_secrets_or_gocache(tmp_path, sock, spy, monkeypatch):
    monkeypatch.setenv("TESTCONTAINERS_RYUK_DISABLED", "true")
    monkeypatch.setenv("DOCKER_CONTEXT", "colima")
    monkeypatch.setenv("DOCKER_CONFIG", "/home/u/.docker")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")
    monkeypatch.setenv("GOFLAGS", "-mod=mod")
    monkeypatch.setenv("GOCACHE", "/elsewhere")

    _run(tmp_path)

    env = spy.calls[0][1]["env"]
    assert env["DOCKER_HOST"] == f"unix://{sock}"
    assert env["TESTCONTAINERS_RYUK_DISABLED"] == "true"
    assert env["DOCKER_CONTEXT"] == "colima" and env["DOCKER_CONFIG"] == "/home/u/.docker"
    assert env["TMPDIR"] == str(tmp_path / "tmp") and env["HOME"] == str(Path.home())
    assert "GITHUB_TOKEN" not in env and "GOFLAGS" not in env and "GOCACHE" not in env


def test_exit_code_one_is_a_red_run_with_the_output_tail(tmp_path, sock, spy):
    spy.result = CommandResult(1, "\n".join(f"line {n}" for n in range(100)), "FAIL pkg", False)

    outcome = _run(tmp_path)

    assert outcome.passed is False and outcome.exit_code == 1 and outcome.error is None
    assert outcome.tail.splitlines()[-1] == "FAIL pkg" and len(outcome.tail.splitlines()) == 60


def test_go_timeout_is_a_red_run(tmp_path, sock, spy):
    spy.result = CommandResult(None, "", "[таймаут 360 с]", True)

    outcome = _run(tmp_path)

    assert outcome.passed is False and outcome.exit_code is None


def test_missing_go_is_an_infrastructure_error(tmp_path, sock, spy, monkeypatch):
    monkeypatch.setattr(integration.shutil, "which", lambda name, path=None: None)

    outcome = _run(tmp_path)

    assert outcome.passed is None and "go" in outcome.error and spy.calls == []


def test_go_that_does_not_start_is_an_infrastructure_error(tmp_path, sock, spy):
    spy.result = CommandResult(127, "", "не запускается /opt/go/bin/go: boom", False)

    outcome = _run(tmp_path)

    assert outcome.passed is None and "не запускается" in outcome.error


def test_no_docker_socket_skips_the_run(tmp_path, spy, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", f"unix://{tmp_path}/nope.sock")

    outcome = _run(tmp_path)

    assert outcome.passed is None and outcome.exit_code is None and spy.calls == []
    assert outcome.error.startswith("Docker недоступен: нет сокета") and "nope.sock" in outcome.error


def test_default_sockets_are_used_when_docker_host_is_unset(tmp_path, spy, monkeypatch):
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    missing = tmp_path / "var-run.sock"
    user_sock = tmp_path / "user.sock"
    monkeypatch.setattr(integration, "default_sockets", lambda: (missing, user_sock))

    assert _run(tmp_path).passed is None
    user_sock.write_text("")
    assert _run(tmp_path).passed is True


def test_a_non_unix_docker_host_is_trusted(tmp_path, spy, monkeypatch):
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.5:2375")

    assert _run(tmp_path).passed is True


def test_busy_machine_lock_gives_up_after_the_timeout(tmp_path, sock, spy, monkeypatch):
    monkeypatch.setattr(integration, "LOCK_POLL_S", 0.05)
    lock = state_root() / "integration.lock"
    lock.parent.mkdir(parents=True)
    with open(lock, "a") as other:
        fcntl.flock(other, fcntl.LOCK_EX)

        outcome = _run(tmp_path, timeout_s=1)

    assert outcome.passed is None and spy.calls == []
    assert outcome.error == "integration занят другим запуском дольше 1 с"


def test_lock_is_held_during_the_run_and_released_afterwards(tmp_path, sock, spy, monkeypatch):
    lock = state_root() / "integration.lock"
    held = []

    def run_process(argv, **kwargs):
        with open(lock, "a") as probe:  # inside the run the lock is ours: a second taker is refused
            with pytest.raises(BlockingIOError):
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held.append(True)
        return CommandResult(0, "", "", False)

    monkeypatch.setattr(integration, "run_process", run_process)

    assert _run(tmp_path).passed is True and held
    with open(lock, "a") as probe:
        fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)  # released
