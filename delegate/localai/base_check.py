"""A step's `test` on its base, before the executor starts. A queue step whose test is already red on the base
cannot pass whatever the worker writes; finding that out costs one test run instead of a whole step. The base is
checked out into a throwaway detached worktree and the test runs in the same sandbox as the pipeline's test step.
The step's `integration` packages are not run on the base: step 0 with acceptance tests is red by design."""
from __future__ import annotations

import shutil
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Iterable

from . import gitops
from .config import Backend
from .errors import DelegateError
from .paths import state_root, tmp_dir, worktrees_dir
from .sandbox import SandboxSpec, run_tests
from .sandbox_policy import blocked_ports

if TYPE_CHECKING:
    from .batch import Step

RED_ON_BASE = "test красный на базе до шага"


def _commit_of(repo: Path, base: str | None) -> str:
    try:
        return gitops.rev_parse(repo, base or "HEAD")
    except DelegateError as exc:
        raise DelegateError(f"base {base}: нет такой ветки или коммита") from exc


def check_base(step: Step, base: str | None, repo: Path, backends: Iterable[Backend]) -> str | None:
    """None when the step may start; otherwise the reason it must not. The test gets at most the step's timeout.
    An unusable base or a failing git raises DelegateError: the step fails with that text."""
    if step.test is None or step.base_red_ok:
        return None
    commit = _commit_of(repo, base)
    name = f"basecheck-{step.id}-{uuid.uuid4().hex[:8]}"
    wt, tmp, log_dir = worktrees_dir() / name, tmp_dir(name), state_root() / "basecheck" / name
    gitops.worktree_add_detached(repo, wt, commit)
    try:
        box = SandboxSpec(wt, gitops.common_dir(repo), tmp, repo, blocked_ports(tuple(backends)))
        log = log_dir / "base-test.log"
        outcome = run_tests(step.test, box, step.timeout, log)
        if outcome.passed:
            shutil.rmtree(log_dir, ignore_errors=True)
            return None
        if outcome.passed is None:
            return f"test на базе не запустился: {outcome.error}"
        if outcome.exit_code is None:
            return f"test на базе не уложился в timeout шага ({step.timeout} с); лог {log}"
        return f"{RED_ON_BASE} (код {outcome.exit_code}, лог {log})"
    finally:
        gitops.worktree_remove(repo, wt)
        shutil.rmtree(tmp, ignore_errors=True)
