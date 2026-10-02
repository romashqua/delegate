"""`delegate merge` and `delegate clean` for runs and auto runs.

merge runs in the user's own worktree with the user's own git config and hooks, exactly like a
manual `git merge` (the merged content passed the scope check, but it was written by a model)."""
from __future__ import annotations

import shutil
from dataclasses import dataclass, replace
from pathlib import Path

from . import gitops
from .auto_state import iter_autos, load_auto, save_auto
from .errors import DelegateError
from .paths import tmp_dir, worker_config_root, worktrees_dir
from .state import iter_states, load_state, run_lock, save_state

NOT_MERGEABLE = frozenset({"scope_violation", "cluster_down", "question"})


@dataclass(frozen=True)
class Target:
    """What merge/clean need from a run or an auto run."""
    run_id: str
    repo: Path
    branch: str
    worktree: str
    base_commit: str
    status: str | None
    phase: str
    title: str
    merged: str | None


def _validated(target: Target) -> Target:
    """state.json is ours but on disk: never let it point branch -D or rmtree somewhere else."""
    wt_ok = not target.worktree or Path(target.worktree) == worktrees_dir() / target.run_id
    branch_ok = not target.branch or target.branch == f"local-ai/{target.run_id}"
    if not (wt_ok and branch_ok):
        raise DelegateError(f"{target.run_id}: в состоянии чужие ветка или worktree — не трогаю")
    return target


def _target(run_id: str) -> Target:
    if run_id.startswith("auto-"):
        auto = load_auto(run_id)
        title = auto.goal.strip().splitlines()[0] if auto.goal.strip() else run_id
        return _validated(Target(run_id, Path(auto.repo), auto.branch, auto.worktree, auto.base_commit, auto.status,
                                 auto.phase, title, auto.merged))
    state = load_state(run_id)
    title = state.request.spec.strip().splitlines()[0] if state.request.spec.strip() else run_id
    return _validated(Target(run_id, Path(state.request.repo), state.branch, state.worktree, state.base_commit,
                             state.status, state.phase, title, state.merged))


def _record(run_id: str, **changes: object) -> None:
    if run_id.startswith("auto-"):
        save_auto(replace(load_auto(run_id), **changes))
    else:
        save_state(replace(load_state(run_id), **changes))


def _check_mergeable(target: Target) -> str:
    if target.phase != "done" or target.status in NOT_MERGEABLE or not target.branch:
        raise DelegateError(f"{target.run_id}: статус {target.status}, фаза {target.phase} — мержить нельзя")
    current = gitops.current_branch(target.repo)
    if current is None or current == target.branch:
        raise DelegateError("в основном worktree нужна обычная ветка (не detached HEAD и не ветка запуска)")
    if gitops.has_tracked_changes(target.repo):
        raise DelegateError("в основном worktree есть незакоммиченные изменения: закоммить или спрячь их")
    wt = Path(target.worktree)
    if wt.is_dir() and gitops.has_tracked_changes(wt):
        raise DelegateError(f"в {wt} есть незакоммиченные правки: закоммить их в {target.branch} или откати")
    if gitops.rev_parse(target.repo, target.branch) == target.base_commit:
        raise DelegateError(f"в {target.branch} нет коммитов — нечего мержить")
    return current


def merge_run(run_id: str, squash: bool) -> dict:
    with run_lock(run_id):
        target = _target(run_id)
        current = _check_mergeable(target)
        message = f"local-ai {run_id}: {target.title}"[:120]
        try:
            sha = gitops.merge_into_current(target.repo, target.branch, squash, message)
        except gitops.MergeConflict as exc:
            return {"status": "conflict", "run_id": run_id, "error": str(exc),
                    "next": "Разреши конфликт вручную (git merge) или уточни задачу и запусти заново"}
        _record(run_id, merged=sha)
    return {"status": "ok", "run_id": run_id, "merged": target.branch, "into": current, "commit": sha,
            "squash": squash, "next": f"delegate clean {run_id}"}


def _remove_worktree(repo: Path, worktree: str) -> None:
    if not worktree:
        return
    wt, root = Path(worktree), Path(worktrees_dir()).resolve()
    gitops.worktree_remove(repo, wt)
    if wt.exists() and wt.resolve().is_relative_to(root):
        shutil.rmtree(wt)  # git refused (e.g. repo gone); the directory is ours


def clean_run(run_id: str) -> dict:
    with run_lock(run_id):  # a live run holds this lock, so 'running' here means its process died
        target = _target(run_id)
        _remove_worktree(target.repo, target.worktree)
        if target.branch:
            gitops.branch_delete(target.repo, target.branch)
        for private in (worker_config_root() / run_id, tmp_dir(run_id)):
            shutil.rmtree(private, ignore_errors=True)  # only ours: paths derived from the validated id
        _record(run_id, phase="cleaned")
    return {"status": "ok", "cleaned": [run_id]}


def _finished(target: Target) -> bool:
    """Merged by delegate or by hand, or nothing to lose (no commits beyond the base)."""
    if target.phase != "done":
        return False
    if not target.branch or target.merged or not gitops.branch_exists(target.repo, target.branch):
        return True
    tip = gitops.rev_parse(target.repo, target.branch)
    return tip == target.base_commit or gitops.is_ancestor(target.repo, tip, "HEAD")


def clean_done(repo: Path) -> dict:
    ids = [s.run_id for s in iter_states()[0]] + [a.auto_id for a in iter_autos()]
    cleaned, kept = [], []
    for run_id in ids:
        try:
            target = _target(run_id)
            finished = target.repo == repo and target.phase != "cleaned" and _finished(target)
        except DelegateError:
            kept.append(run_id)  # unreadable or suspicious state: leave it for a human
            continue
        if target.repo != repo or target.phase == "cleaned":
            continue
        if finished:
            try:
                cleaned += clean_run(run_id)["cleaned"]
            except DelegateError:
                kept.append(run_id)  # busy in another process
        else:
            kept.append(run_id)
    return {"status": "ok", "cleaned": cleaned, "kept": kept}
