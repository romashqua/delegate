"""The worker's own acceptance-test command. Claude Code's sandbox gives the worker's Bash no localhost, and
allowLocalBinding would open every local port. So each run gets a fixed wrapper that Claude Code runs outside
its sandbox (sandbox.excludedCommands, exact text, no arguments): it runs the run's --test in delegate's own
test sandbox, with the same profile, environment allowlist and port denials as the pipeline's test step."""
from __future__ import annotations

import os
import shlex
import sys
import time
from pathlib import Path
from typing import Iterable, Mapping

from . import gitops
from .config import Backend, ClusterConfig
from .errors import DelegateError
from .paths import tmp_dir
from .procs import write_private
from .sandbox import SandboxSpec, run_tests
from .sandbox_policy import blocked_ports
from .state import RunState, load_state, run_dir

WRAPPER_NAME = "worker-test"
WORKER_TEST_TIMEOUT_S = 600  # within the 10-minute ceiling of Claude Code's Bash tool
DELEGATE_ENTRY = Path(__file__).resolve().parent.parent / "delegate.py"
SAFE_PATH = "/usr/bin:/bin:/usr/sbin:/sbin"
ACTIVE_PHASES = frozenset({"running", "question"})


def trusted_path(environ: Mapping[str, str]) -> str:
    """Delegate's own PATH minus relative entries, SAFE_PATH if none is left. The pipeline's test step runs
    with this PATH (the autopilot LaunchAgent's has /opt/homebrew/bin), so the wrapper finds the same `go`."""
    dirs = [entry for entry in environ.get("PATH", "").split(os.pathsep) if os.path.isabs(entry)]
    return os.pathsep.join(dirs) or SAFE_PATH


def wrapper_script(python: str, entry: Path, env_file: Path, run_id: str, home: Path, path: str = SAFE_PATH) -> str:
    """`env -i` and `python -I`: nothing from the worker's environment reaches delegate outside the sandbox.
    PATH is baked in when delegate writes the wrapper, never read from the caller."""
    argv = [python, "-I", str(entry), "--env-file", str(env_file), "worker-test", run_id]
    return (
        "#!/bin/sh\n"
        "# delegate: the worker's acceptance tests, run in delegate's test sandbox\n"
        f"exec /usr/bin/env -i HOME={shlex.quote(str(home))} PATH={shlex.quote(path)} {shlex.join(argv)}\n"
    )


def write_wrapper(folder: Path, run_id: str, env_file: Path) -> Path:
    """In the run folder: the worker's sandboxed Bash can neither read nor write it."""
    path = folder / WRAPPER_NAME
    write_private(path, wrapper_script(sys.executable, DELEGATE_ENTRY, env_file.resolve(), run_id, Path.home(),
                                       trusted_path(os.environ)))
    path.chmod(0o700)
    return path


def run_test_box(state: RunState, backends: Iterable[Backend]) -> SandboxSpec:
    """The sandbox of a run's tests, shared by the pipeline's test step and the worker's wrapper."""
    repo = Path(state.request.repo)
    return SandboxSpec(Path(state.worktree), gitops.common_dir(repo), tmp_dir(state.run_id), repo,
                       blocked_ports(backends))


def run_worker_tests(cfg: ClusterConfig, run_id: str) -> dict:
    state = load_state(run_id)
    test = state.request.test
    if state.phase not in ACTIVE_PHASES:  # security review: no test runs on finished or cleaned runs
        raise DelegateError(f"запуск {run_id} не активен (фаза {state.phase}): тесты исполнителя не запускаются")
    if not test:
        raise DelegateError(f"у запуска {run_id} нет команды тестов")
    log = run_dir(run_id) / "logs" / f"worker-tests-{time.time_ns()}.log"
    outcome = run_tests(test, run_test_box(state, cfg.backends), min(state.request.timeout_s, WORKER_TEST_TIMEOUT_S), log)
    status = "ok" if outcome.passed else ("failed" if outcome.passed is False else "error")
    return {"status": status, "passed": outcome.passed, "tail": outcome.tail, "error": outcome.error}
