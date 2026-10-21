"""What a run may touch: --scope/--read normalization, always-forbidden paths and exact test artifacts."""
from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

from .errors import DelegateError
from . import gitops

MAX_ENTRIES = 100
UNSAFE_CHARS = frozenset('*?[]{}()\\"\'`$!;|&<>')
# Config that tools execute or that steers future agents: never changed unless named in --scope.
FORBIDDEN_COMPONENT_PREFIXES = (".git", ".aider")
FORBIDDEN_COMPONENTS = frozenset({".claude", ".circleci", ".buildkite", ".devcontainer", ".vscode", ".idea", ".husky"})
FORBIDDEN_NAME_PREFIXES = (".env",)
FORBIDDEN_NAMES = frozenset({
    ".mcp.json", "CLAUDE.md", "CLAUDE.local.md", "AGENTS.md", "Jenkinsfile", ".travis.yml", "azure-pipelines.yml",
    "bitbucket-pipelines.yml", ".pre-commit-config.yaml", ".npmrc", ".yarnrc", ".yarnrc.yml",
})
# Test by-products that are never reported or committed. Exact names only, no prefixes.
ARTIFACT_DIRS = frozenset({"__pycache__", ".pytest_cache"})
ARTIFACT_NAME_PATTERNS = (".coverage", ".coverage.*")
ARTIFACT_DIR_PAIRS = (("node_modules", ".cache"),)
# Extra exact names per repository: git config --local --add local-ai.artifact .venv
ARTIFACT_NAME = re.compile(r"[A-Za-z0-9._\-]{1,64}")
MAX_ARTIFACTS = 20


@dataclass(frozen=True)
class Scope:
    entries: tuple[str, ...]  # repo-relative; directories end with "/"
    read: tuple[str, ...]  # repo-relative files the worker may read but not change
    artifacts: tuple[str, ...] = ()  # extra exact artifact names configured for the repository

    def covers(self, path: str) -> bool:
        return any(_covers(entry, path) for entry in self.entries)

    def allows(self, path: str) -> bool:
        """Inside --scope and either an ordinary path or a forbidden one the architect named explicitly."""
        covering = [entry for entry in self.entries if _covers(entry, path)]
        if not covering:
            return False
        return not is_forbidden(path) or any(is_forbidden(entry.rstrip("/")) for entry in covering)


def _covers(entry: str, path: str) -> bool:
    return path == entry or (entry.endswith("/") and path.startswith(entry))


def is_forbidden(path: str) -> bool:
    parts = [part for part in path.split("/") if part]
    if any(part.startswith(FORBIDDEN_COMPONENT_PREFIXES) or part in FORBIDDEN_COMPONENTS for part in parts):
        return True
    name = parts[-1] if parts else ""
    return name in FORBIDDEN_NAMES or name.startswith(FORBIDDEN_NAME_PREFIXES)


def is_artifact(path: str, extra: tuple[str, ...] = ()) -> bool:
    parts = [part for part in path.split("/") if part]
    if ARTIFACT_DIRS.intersection(parts[:-1]) or set(extra).intersection(parts):
        return True
    dirs = parts[:-1]
    if any(pair in zip(dirs, dirs[1:]) for pair in ARTIFACT_DIR_PAIRS):
        return True
    return any(fnmatch.fnmatchcase(parts[-1], pattern) for pattern in ARTIFACT_NAME_PATTERNS)


def _candidate(repo: Path, cwd: Path, raw: str) -> Path:
    path = Path(raw)
    if path.is_absolute():
        return path
    from_cwd, from_repo = cwd / path, repo / path
    if os.path.lexists(from_cwd) or not os.path.lexists(from_repo):
        return from_cwd
    return from_repo


def _check_chars(raw: str, flag: str) -> None:
    if not raw.strip() or any(ch in UNSAFE_CHARS or ord(ch) < 32 for ch in raw):
        raise DelegateError(f"{flag} {raw!r}: пустой путь или недопустимые символы (глоб, кавычки, управляющие)")


def _normalize(repo: Path, cwd: Path, raw: str, flag: str) -> tuple[str, Path]:
    _check_chars(raw, flag)
    candidate = _candidate(repo, cwd, raw)
    resolved = Path(os.path.realpath(candidate))
    if not resolved.is_relative_to(repo):
        raise DelegateError(f"{flag} {raw}: путь вне репозитория {repo}")
    rel = resolved.relative_to(repo).as_posix()
    if rel == ".":
        raise DelegateError(f"{flag} {raw}: весь репозиторий — слишком широко, перечисли файлы или каталоги")
    if ".git" in rel.split("/"):
        raise DelegateError(f"{flag} {raw}: внутрь .git нельзя")
    is_dir = resolved.is_dir() or raw.endswith("/")
    return (f"{rel}/" if is_dir else rel), candidate


def _normalize_read(repo: Path, cwd: Path, raw: str, base: str | None = None) -> str:
    rel, candidate = _normalize(repo, cwd, raw, "--read")
    if os.path.islink(candidate):
        raise DelegateError(f"--read {raw}: симлинк не допускается, укажи сам файл")
    if rel.endswith("/"):
        raise DelegateError(f"--read {raw}: это каталог, нужен файл")
    if not (repo / rel).is_file():
        # С base worktree берёт версию файла из ветки base (keep_existing), поэтому файл там годится.
        if base is not None and gitops.show_file(repo, base, rel) is not None:
            return rel
        if base is None:
            raise DelegateError(f"--read {raw}: нет файла в репозитории")
        raise DelegateError(f"--read {raw}: нет файла ни в репозитории, ни в {base}")
    return rel


def validate_artifacts(names: Iterable[str]) -> tuple[str, ...]:
    """A configured artifact name can never cover a forbidden path such as .env or .claude."""
    found = tuple(dict.fromkeys(names))
    bad = [n for n in found if not ARTIFACT_NAME.fullmatch(n) or n in (".", "..") or is_forbidden(n)]
    if bad or len(found) > MAX_ARTIFACTS:
        shown = bad or list(found[MAX_ARTIFACTS:])
        raise DelegateError(f"local-ai.artifact: недопустимые имена {shown} (нужны точные имена, не .git*/.env*/.claude)")
    return found


def build_scope(repo: Path, cwd: Path, scope_raw: Iterable[str], read_raw: Iterable[str],
                artifacts: Iterable[str] = (), base: str | None = None) -> Scope:
    scope_list, read_list = list(scope_raw), list(read_raw)
    if not scope_list:
        raise DelegateError("--scope: нужен хотя бы один файл или каталог")
    if len(scope_list) > MAX_ENTRIES or len(read_list) > MAX_ENTRIES:
        raise DelegateError(f"--scope и --read: не больше {MAX_ENTRIES} путей")
    entries = tuple(dict.fromkeys(_normalize(repo, cwd, raw, "--scope")[0] for raw in scope_list))
    read = tuple(dict.fromkeys(_normalize_read(repo, cwd, raw, base) for raw in read_list))
    scope = Scope(entries, read, validate_artifacts(artifacts))
    both = [path for path in read if scope.covers(path)]
    if both:
        raise DelegateError(f"файл не может быть и в --scope, и в --read: {', '.join(both)}")
    return scope
