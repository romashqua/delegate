"""Run setup: the worktree and branch, copied --read files, the first baseline, and the runtime
context (keys, claude binary, worker settings) that is rebuilt on every `delegate answer`."""
from __future__ import annotations

import time
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping

from . import gitops
from .backends import Probe
from .claude_cli import find_claude
from .claude_settings import worker_settings, write_settings
from .config import Backend, ClusterConfig, load_key
from .errors import DelegateError
from .paths import tmp_dir, worker_config_root, worktrees_dir
from .sandbox import sandbox_kind
from .scope import copy_read_files, marker, snapshot
from .scope_rules import Scope
from .state import RunRequest, RunState, Target, run_dir, save_state
from .worker_test import write_wrapper


@dataclass(frozen=True)
class RunContext:
    backends: tuple[Backend, ...]
    claude_bin: str
    worker: Backend | None  # None: Claude itself writes the code (takeover.py)
    worker_key: str | None
    reviewer: Backend | None
    reviewer_key: str | None
    env: Mapping[str, str]
    scope: Scope
    run_dir: Path
    config_dir: Path
    settings: Path
    git_dir: Path
    test_wrapper: Path | None = None  # worker_test.py; None: no tests, sandbox or env file


def _target(probe: Probe | None) -> Target | None:
    return None if probe is None else Target(probe.name, probe.model)


def stub_state(run_id: str, request: RunRequest, notes: tuple[str, ...], status: str) -> RunState:
    """A run that never got a worktree (cluster_down); kept for the report and stats."""
    now = time.time()
    return RunState(
        run_id, request, "", "", "", "", "", "", None, None, notes, None, (), (), (), (),
        "done", status, None, None, now, now,
    )


def create_run(run_id: str, request: RunRequest, scope: Scope, notes: tuple[str, ...],
               base: str | None = None, copy_read: bool = True) -> RunState:
    """Worktree, branch, --read copies and the first baseline; roles are assigned once a slot is held.
    `auto` tasks pass copy_read=False: their --read files come from the integration branch (base)."""
    repo = Path(request.repo)
    wt = worktrees_dir() / run_id
    base_commit = gitops.rev_parse(repo, base or "HEAD")
    base_ref = base or gitops.current_branch(repo) or base_commit
    branch = f"local-ai/{run_id}"
    gitops.worktree_add(repo, wt, branch, base_commit)
    # On top of a previous step (base given) the branch's own version of a --read file wins over the main worktree's;
    # only files the base lacks (a step map in the repo, not committed) are copied in.
    keep = base is not None
    read_hashes = (copy_read_files(repo, wt, scope.read, keep_existing=keep) if copy_read
                   else {r: marker(wt / r) for r in scope.read})
    state = RunState(
        run_id, request, branch, str(wt), base_commit, base_ref, base_commit, gitops.read_gitfile(wt),
        None, None, notes, None, (), (), tuple(sorted(read_hashes.items())),
        tuple(sorted(snapshot(wt, scope.artifacts).items())), "running", None, None, None, time.time(), None,
    )
    save_state(state)
    return state


def assign_roles(state: RunState, worker: Probe, reviewer: Probe | None, notes: tuple[str, ...]) -> RunState:
    assigned = replace(state, worker=_target(worker), reviewer=_target(reviewer), notes=(*state.notes, *notes))
    save_state(assigned)
    return assigned


def _backend(cfg: ClusterConfig, target: Target | None, role: str) -> Backend | None:
    if target is None:
        return None
    backend = cfg.get(target.backend)
    if backend is None:
        raise DelegateError(f"{role} {target.backend} больше нет в cluster.env")
    return backend


def open_context(cfg: ClusterConfig, state: RunState, env: Mapping[str, str]) -> RunContext:
    worker = _backend(cfg, state.worker, "исполнителя")
    reviewer = _backend(cfg, state.reviewer, "ревьюера")
    if worker is None:
        raise DelegateError(f"у запуска {state.run_id} нет исполнителя")
    scope = Scope(state.request.scope, state.request.read, state.request.artifacts)
    git_dir = gitops.common_dir(Path(state.request.repo))
    config_dir = worker_config_root() / state.run_id
    config_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = tmp_dir(state.run_id)
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = run_dir(state.run_id)
    wrapper = _test_wrapper(cfg, state, folder)
    settings = write_settings(config_dir / "settings.json", worker_settings(
        Path(state.worktree), git_dir, scope, tmp, Path(state.request.repo), wrapper))
    return RunContext(
        cfg.backends, find_claude(cfg.claude_bin), worker, load_key(worker.key_file), reviewer,
        load_key(reviewer.key_file) if reviewer else None, dict(env), scope, folder,
        config_dir, settings, git_dir, wrapper,
    )


def _test_wrapper(cfg: ClusterConfig, state: RunState, folder: Path) -> Path | None:
    if not state.request.test or cfg.env_file is None or sandbox_kind() is None:
        return None
    return write_wrapper(folder, state.run_id, cfg.env_file)


def claude_context(cfg: ClusterConfig, state: RunState, settings: Path, env: Mapping[str, str]) -> RunContext:
    """A run without a cluster worker or reviewer: scope checks, commits and tests still apply."""
    scope = Scope(state.request.scope, state.request.read, state.request.artifacts)
    tmp_dir(state.run_id).mkdir(mode=0o700, parents=True, exist_ok=True)
    folder = run_dir(state.run_id)
    return RunContext(
        cfg.backends, find_claude(cfg.claude_bin), None, None, None, None, dict(env), scope, folder, folder,
        settings, gitops.common_dir(Path(state.request.repo)),
    )
