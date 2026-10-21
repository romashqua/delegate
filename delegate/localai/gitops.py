"""Git plumbing for runs: worktrees, commits as local-ai, diffs, merges and the per-repo cloud flag.

Every git call inside a run worktree goes through `git()`, which forces core.fsmonitor=false and
core.hooksPath=/dev/null, so neither the repository config nor a model can make our own git
commands execute code. Diffs use --no-ext-diff/--no-textconv for the same reason.
"""
from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path

from .errors import DelegateError
from .procs import allowlisted_env

SAFETY = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null", "-c", "core.untrackedCache=false")
IDENTITY = ("-c", "user.name=local-ai", "-c", "user.email=local-ai@localhost", "-c", "commit.gpgsign=false")
GIT_TIMEOUT_S = 300
TRUNCATED = "\n… (дифф обрезан)"
class MergeConflict(DelegateError):
    """A merge stopped on conflicts and was rolled back."""


# Worktree creation, branch deletion and merges touch shared refs: serialize them across threads.
REPO_LOCK = threading.RLock()


def _env() -> dict[str, str]:
    return allowlisted_env(os.environ, {"GIT_TERMINAL_PROMPT": "0", "GIT_OPTIONAL_LOCKS": "0"})


def _run(cwd: Path, args: tuple[str, ...], safe: bool) -> subprocess.CompletedProcess:
    argv = ["git", "-C", str(cwd), *(SAFETY if safe else ()), *args]
    try:
        return subprocess.run(argv, capture_output=True, env=_env(), timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise DelegateError(f"git {args[0]}: {exc}") from exc


def git_bytes(cwd: Path, *args: str, safe: bool = True) -> bytes:
    done = _run(cwd, args, safe)
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", errors="replace").strip()
        raise DelegateError(f"git {' '.join(args[:2])}: {stderr or f'код {done.returncode}'}")
    return done.stdout


def git(cwd: Path, *args: str, safe: bool = True) -> str:
    return git_bytes(cwd, *args, safe=safe).decode("utf-8", errors="replace")


def _exit_code(cwd: Path, *args: str, safe: bool = True) -> int:
    return _run(cwd, args, safe).returncode


def repo_root(path: Path) -> Path:
    try:
        return Path(git(path, "rev-parse", "--show-toplevel").strip()).resolve()
    except DelegateError as exc:
        raise DelegateError(f"{path} не внутри git-репозитория ({exc})") from exc


def rev_parse(cwd: Path, rev: str = "HEAD") -> str:
    return git(cwd, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}").strip()


def show_file(cwd: Path, rev: str, rel: str) -> bytes | None:
    """Contents of the regular file `rel` in commit `rev`; None if `rev` has no such path or it is not a blob."""
    if rev.startswith("-") or rel.startswith("-"):
        raise DelegateError(f"git show {rev}:{rel}: rev и rel не могут начинаться с '-'")
    ref = f"{rev}:{rel}"
    code = _exit_code(cwd, "cat-file", "-e", ref)
    if code not in (0, 128):
        raise DelegateError(f"git cat-file {ref}: код {code}")
    if code != 0:
        return None
    if git(cwd, "cat-file", "-t", ref).strip() != "blob":
        return None  # каталог (tree) и другие объекты — не файл
    done = _run(cwd, ("show", "--quiet", ref), True)
    if done.returncode != 0:
        stderr = done.stderr.decode("utf-8", errors="replace").strip()
        raise DelegateError(f"git show {ref}: {stderr or f'код {done.returncode}'}")
    return done.stdout


def current_branch(cwd: Path) -> str | None:
    done = _run(cwd, ("symbolic-ref", "--quiet", "--short", "HEAD"), True)
    if done.returncode != 0:
        return None  # detached HEAD
    return done.stdout.decode("utf-8", errors="replace").strip() or None


def common_dir(cwd: Path) -> Path:
    raw = git(cwd, "rev-parse", "--git-common-dir").strip()
    path = Path(raw) if Path(raw).is_absolute() else cwd / raw
    return path.resolve()


def status_entries(cwd: Path) -> dict[str, str]:
    """Changed, untracked and ignored paths -> porcelain XY code (renames list both names)."""
    raw = git_bytes(cwd, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--ignored")
    fields = iter(raw.split(b"\0"))
    entries: dict[str, str] = {}
    for field in fields:
        if len(field) < 4:
            continue
        code = field[:2].decode("ascii", errors="replace")
        entries[os.fsdecode(field[3:])] = code
        if "R" in code or "C" in code:
            entries[os.fsdecode(next(fields, b""))] = code
    entries.pop("", None)
    return entries


def worktree_add(repo: Path, path: Path, branch: str, base: str) -> None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with REPO_LOCK:
        git(repo, "worktree", "add", "--quiet", "-b", branch, str(path), base)


def worktree_add_detached(repo: Path, path: Path, commit: str) -> None:
    """A throwaway checkout of `commit` with no branch: nothing to delete afterwards but the worktree."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    with REPO_LOCK:
        git(repo, "worktree", "add", "--quiet", "--detach", str(path), commit)


def submodule_paths(repo: Path) -> tuple[str, ...]:
    """Submodules (index entries of mode 160000) under `repo`, relative to it; none outside a git work tree."""
    if _exit_code(repo, "rev-parse", "--is-inside-work-tree") != 0:
        return ()
    entries = git_bytes(repo, "ls-files", "--stage", "-z").split(b"\0")
    return tuple(os.fsdecode(path) for meta, _, path in (e.partition(b"\t") for e in entries)
                 if meta.startswith(b"160000 "))


def worktree_remove(repo: Path, path: Path) -> None:
    with REPO_LOCK:
        if _exit_code(repo, "worktree", "remove", "--force", "--force", str(path)) != 0:
            _exit_code(repo, "worktree", "prune")


def branch_delete(repo: Path, branch: str) -> None:
    with REPO_LOCK:
        _exit_code(repo, "branch", "-D", "--", branch)


def read_gitfile(wt: Path) -> str:
    gitfile = wt / ".git"
    if gitfile.is_symlink() or not gitfile.is_file():
        raise DelegateError(f"{gitfile}: ожидался файл-ссылка linked worktree")
    return gitfile.read_text(encoding="utf-8", errors="replace")


def verify_gitfile(wt: Path, expected: str) -> None:
    """A rewritten .git file would point our git commands at a foreign repository and its config."""
    try:
        actual = read_gitfile(wt)
    except (DelegateError, OSError) as exc:
        raise DelegateError(f"{wt}/.git подменён или удалён: {exc}") from exc
    if actual != expected:
        raise DelegateError(f"{wt}/.git подменён: worktree указывает на чужой репозиторий")


def commit_paths(wt: Path, paths: tuple[str, ...], message: str) -> str | None:
    """Stage exactly these paths (deletions included) and commit them as local-ai; None if nothing changed."""
    if not paths:
        return None
    git(wt, "add", "-A", "--", *paths)
    if _exit_code(wt, "diff", "--cached", "--quiet") == 0:
        return None
    git(wt, *IDENTITY, "commit", "--quiet", "--no-verify", "-m", message)
    return rev_parse(wt)


def diff(cwd: Path, base: str, head: str, limit: int) -> str:
    text = git(cwd, "diff", "--no-ext-diff", "--no-textconv", "--no-color", base, head, "--")
    return text if len(text) <= limit else text[:limit] + TRUNCATED


def diffstat(cwd: Path, base: str, head: str) -> str:
    return git(cwd, "diff", "--stat", "--no-ext-diff", "--no-color", base, head, "--").strip()


def changed_files(cwd: Path, base: str, head: str) -> tuple[str, ...]:
    raw = git_bytes(cwd, "diff", "--name-only", "-z", "--no-ext-diff", base, head, "--")
    return tuple(sorted(os.fsdecode(name) for name in raw.split(b"\0") if name))


def branch_exists(repo: Path, branch: str) -> bool:
    code = _exit_code(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}")
    if code not in (0, 1):
        raise DelegateError(f"git show-ref {branch}: код {code}")
    return code == 0


def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    code = _exit_code(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    if code not in (0, 1):
        raise DelegateError(f"git merge-base {ancestor} {descendant}: код {code}")
    return code == 0


def has_tracked_changes(repo: Path) -> bool:
    return bool(git(repo, "status", "--porcelain", "--untracked-files=no").strip())


def merge_into_current(repo: Path, branch: str, squash: bool, message: str) -> str:
    """Merge in the user's own worktree with the user's own git config; a conflict is rolled back."""
    with REPO_LOCK:
        args = ("merge", "--squash", branch) if squash else ("merge", "--no-ff", "--no-edit", "-m", message, branch)
        done = _run(repo, args, safe=False)
        if done.returncode != 0:
            _run(repo, ("reset", "--merge") if squash else ("merge", "--abort"), safe=False)
            detail = (done.stdout + done.stderr).decode("utf-8", errors="replace").strip()[-500:]
            raise MergeConflict(f"конфликт при слиянии {branch}, слияние отменено: {detail}")
        if squash:
            _commit_squash(repo, branch, message)
        return rev_parse(repo)


def _commit_squash(repo: Path, branch: str, message: str) -> None:
    """The user's own hooks may reject the model's code: then nothing stays staged in their worktree."""
    if _exit_code(repo, "diff", "--cached", "--quiet", safe=False) == 0:
        raise DelegateError(f"в {branch} нет изменений относительно текущей ветки")
    done = _run(repo, ("commit", "--quiet", "-m", message), safe=False)
    if done.returncode != 0:
        _run(repo, ("reset", "--merge"), safe=False)
        detail = (done.stdout + done.stderr).decode("utf-8", errors="replace").strip()[-500:]
        raise MergeConflict(f"коммит слияния {branch} отклонён (хук?), изменения откачены: {detail}")


def merge_branch(wt: Path, branch: str, message: str) -> str:
    """Merge a task branch into the auto integration worktree as local-ai; a conflict is aborted."""
    with REPO_LOCK:
        done = _run(wt, (*IDENTITY, "merge", "--no-ff", "--no-edit", "-m", message, branch), True)
        if done.returncode != 0:
            _run(wt, ("merge", "--abort"), True)
            raise MergeConflict(f"конфликт при слиянии {branch} в интеграционную ветку")
        return rev_parse(wt)


def repo_artifacts(repo: Path) -> tuple[str, ...]:
    """Extra artifact names from `git config --local --get-all local-ai.artifact` (validated by the caller)."""
    done = _run(repo, ("config", "--local", "--get-all", "local-ai.artifact"), True)
    if done.returncode not in (0, 1):
        raise DelegateError(f"git config local-ai.artifact: код {done.returncode}")
    return tuple(line.strip() for line in done.stdout.decode("utf-8", errors="replace").splitlines() if line.strip())


def cloud_enabled(repo: Path) -> bool:
    done = _run(repo, ("config", "--local", "--get", "local-ai.cloud"), True)
    return done.returncode == 0 and done.stdout.decode("utf-8", errors="replace").strip() == "true"


def set_cloud(repo: Path, enabled: bool) -> None:
    git(repo, "config", "--local", "local-ai.cloud", "true" if enabled else "false")
