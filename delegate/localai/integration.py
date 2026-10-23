"""Go integration tests on Docker, run by delegate itself OUTSIDE the OS sandbox (the queue's `integration` field).

Why outside: testcontainers need the Docker socket, and the sandbox denies everything but localhost. The test code
was written by the executor and runs with the user's rights, so the exposure is bounded by what delegate fixes:
the argv is built here (`go test -tags integration -p 1 ...`, no shell), the packages come from the architect's
queue and must lie inside the step's scope, one run per machine at a time (a file lock), and the environment is the
allowlist plus Docker/testcontainers variables only: no tokens, no GOCACHE override (the user's warm cache is
wanted). The wait for the lock is not counted in go's `-timeout`."""
from __future__ import annotations

import fcntl
import os
import posixpath
import re
import shutil
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator, Mapping

from .errors import DelegateError
from .paths import state_root
from .procs import EXIT_NOT_STARTED, allowlisted_env, run_process, stopping
from .sandbox import TAIL_LINES, TestOutcome
from .worker_test import trusted_path

PACKAGE = re.compile(r"^\./[A-Za-z0-9_][A-Za-z0-9_./-]*$")
ALL_BELOW = "/..."
LOCK_POLL_S = 2
GO_GRACE_S = 60  # go kills a slow test itself; the process timeout only catches a hung `go`
PASS_THROUGH = frozenset({"DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG"})


def _scope_path(raw: str) -> str:
    path = raw.removeprefix("./").rstrip("/")
    return posixpath.normpath(path) if path else path


def _directory(package: str) -> tuple[str, bool]:
    """The package's directory without `./`, and whether it ends in `/...`; a bad shape raises ValueError."""
    if not PACKAGE.fullmatch(package):
        raise ValueError("допустимы только ./каталог или ./каталог/... из букв, цифр, _ . / -")
    body = package.removeprefix("./")
    recursive = body.endswith(ALL_BELOW)
    body = body.removesuffix(ALL_BELOW)
    if any(part in ("", ".", "..") or ".." in part for part in body.split("/")):
        raise ValueError("компоненты '.', '..' и '...' внутри пути недопустимы")
    return body, recursive


def _covers(directory: str, recursive: bool, scope_path: str) -> bool:
    if scope_path == directory:
        return True
    if recursive:
        return scope_path.startswith(directory + "/")
    return posixpath.dirname(scope_path) == directory


def check_packages(packages: tuple[str, ...], scope: tuple[str, ...]) -> None:
    """Every package must be a plain Go package path and cover at least one path of the step's scope."""
    paths = [_scope_path(raw) for raw in scope]
    for number, package in enumerate(packages):
        label = f"integration[{number}]"
        try:
            directory, recursive = _directory(package)
        except ValueError as exc:
            raise DelegateError(f"{label} пакет {package!r}: {exc}") from exc
        if not any(_covers(directory, recursive, path) for path in paths):
            raise DelegateError(f"{label} пакет {package} не покрывает ни одного пути scope")


def default_sockets() -> tuple[Path, ...]:
    return Path("/var/run/docker.sock"), Path.home() / ".docker" / "run" / "docker.sock"


def docker_problem(environ: Mapping[str, str]) -> str | None:
    """Why Docker cannot be reached, without the docker CLI. DOCKER_HOST wins when set; a non-unix one is trusted."""
    host = environ.get("DOCKER_HOST", "")
    if host:
        if not host.startswith("unix://"):
            return None
        wanted = (Path(host.removeprefix("unix://")),)
    else:
        wanted = default_sockets()
    if any(path.exists() for path in wanted):
        return None
    return f"Docker недоступен: нет сокета {', '.join(str(p) for p in wanted)}"


def _env(environ: Mapping[str, str], tmp: Path) -> dict[str, str]:
    through = {k: v for k, v in environ.items() if k in PASS_THROUGH or k.startswith("TESTCONTAINERS_")}
    return allowlisted_env(environ, {"TMPDIR": str(tmp), **through})


@contextmanager
def _machine_lock(wait_s: float) -> Iterator[bool]:
    """True while this process holds the one-per-machine lock; False when it stayed taken for `wait_s`."""
    path = state_root() / "integration.lock"
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    deadline = time.monotonic() + wait_s
    with open(path, "a", encoding="utf-8") as handle:
        held = False
        while not held:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
            except BlockingIOError:
                left = deadline - time.monotonic()
                if left <= 0 or stopping():
                    break
                time.sleep(min(LOCK_POLL_S, left))
        try:
            yield held
        finally:
            if held:
                fcntl.flock(handle, fcntl.LOCK_UN)


def run_integration(packages: tuple[str, ...], wt: Path, tmp: Path, timeout_s: int, log_path: Path) -> TestOutcome:
    """passed=None is an infrastructure error (no go, no Docker, lock never freed): no fix round follows."""
    go = shutil.which("go", path=trusted_path(os.environ))
    if go is None:
        return TestOutcome(None, None, "", "integration: go не найден в PATH delegate")
    problem = docker_problem(os.environ)
    if problem:
        return TestOutcome(None, None, "", problem)
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    argv = [go, "test", "-tags", "integration", "-p", "1", "-count=1", f"-timeout={timeout_s}s", *packages]
    with _machine_lock(timeout_s) as held:
        if not held:
            return TestOutcome(None, None, "", f"integration занят другим запуском дольше {timeout_s} с")
        result = run_process(argv, cwd=wt, env=_env(os.environ, tmp), timeout_s=timeout_s + GO_GRACE_S,
                             log_path=log_path)
    tail = result.tail(TAIL_LINES) or f"[код {result.exit_code}, вывода нет]"
    if result.exit_code == EXIT_NOT_STARTED:
        return TestOutcome(None, result.exit_code, tail, f"integration не запустился: {tail}")
    return TestOutcome(result.exit_code == 0, result.exit_code, tail, None)
