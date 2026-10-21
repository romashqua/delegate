"""Scope check of a run worktree: what changed since the baseline and whether it was allowed.

Every path git reports (modified, untracked and gitignored) gets a content marker; a path is a
change when its marker differs from the baseline taken before the worker ran. Exact test
artifacts are skipped, symlinks and --read edits are always violations.
"""
from __future__ import annotations

import hashlib
import shutil
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .gitops import status_entries
from .scope_rules import Scope, is_artifact, is_forbidden

CLEAN = "clean"  # not reported by git status: identical to HEAD
IGNORED_CODE = "!!"
CHUNK = 1 << 20


@dataclass(frozen=True)
class ScopeCheck:
    changed: tuple[str, ...]  # allowed changes to commit
    ignored: tuple[str, ...]  # allowed but gitignored: left uncommitted
    violations: tuple[str, ...]  # "path: reason"


def marker(path: Path) -> str:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return "missing"
    except OSError as exc:
        return f"error:{exc.errno}"
    if stat.S_ISLNK(info.st_mode):
        try:
            return f"link:{path.readlink()}"
        except OSError as exc:
            return f"link-error:{exc.errno}"
    if stat.S_ISDIR(info.st_mode):
        return "dir"
    return _digest(path)


def _digest(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(CHUNK), b""):
                digest.update(chunk)
    except OSError as exc:  # PermissionError included (HANDOFF MEDIUM 8)
        return f"error:{exc.errno}"
    return f"sha256:{digest.hexdigest()}"


def _entries(wt: Path, artifacts: tuple[str, ...]) -> dict[str, str]:
    return {path: code for path, code in status_entries(wt).items() if not is_artifact(path, artifacts)}


def snapshot(wt: Path, artifacts: tuple[str, ...] = ()) -> dict[str, str]:
    """Marker of every path git reports, artifacts excluded."""
    return {path: marker(wt / path) for path in _entries(wt, artifacts)}


def _reason(scope: Scope, path: str, now: str, before: str) -> str | None:
    if now.startswith("link") or before.startswith("link"):
        return "симлинк"
    if now == "dir":
        return "каталог или подмодуль"
    if path in scope.read:
        return "файл из --read изменён"
    if is_forbidden(path) and not scope.allows(path):
        return "запрещённый путь"
    if not scope.allows(path):
        return "вне --scope"
    return None


def check_scope(
    scope: Scope, wt: Path, baseline: Mapping[str, str], read_hashes: Mapping[str, str]
) -> tuple[ScopeCheck, dict[str, str]]:
    """Returns the verdict and the current snapshot (the next baseline once changes are handled)."""
    codes = _entries(wt, scope.artifacts)
    current = {path: marker(wt / path) for path in codes}
    touched = sorted(p for p in current.keys() | baseline.keys() if current.get(p, CLEAN) != baseline.get(p, CLEAN))
    reasons = {p: _reason(scope, p, current.get(p, CLEAN), baseline.get(p, CLEAN)) for p in touched}
    for path, expected in read_hashes.items():
        if path not in reasons and marker(wt / path) != expected:
            reasons[path] = "файл из --read изменён"
    violations = tuple(f"{p}: {r}" for p, r in sorted(reasons.items()) if r)
    allowed = [p for p in touched if reasons.get(p) is None and p in codes]  # vanished: identical to HEAD now
    changed = tuple(p for p in allowed if codes[p] != IGNORED_CODE)
    ignored = tuple(p for p in allowed if codes[p] == IGNORED_CODE)
    return ScopeCheck(changed, ignored, violations), current


def copy_read_files(repo: Path, wt: Path, read: tuple[str, ...], keep_existing: bool = False) -> dict[str, str]:
    """Bring the main worktree's version of each --read file into the run worktree; return their markers.
    keep_existing: a file already in the run worktree (from its base branch) is left as is."""
    for rel in read:
        source, target = repo / rel, wt / rel
        if keep_existing and (target.exists() or target.is_symlink()):
            continue
        if marker(target) != marker(source):
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target, follow_symlinks=False)
    return {rel: marker(wt / rel) for rel in read}
