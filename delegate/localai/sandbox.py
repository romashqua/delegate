"""Acceptance tests run by delegate itself, inside an OS sandbox.

Preferred: Anthropic's sandbox-runtime CLI `srt` (https://github.com/anthropics/sandbox-runtime),
called as `srt --settings FILE "<command>"`. Fallback on macOS: /usr/bin/sandbox-exec with a
generated Seatbelt profile (later rules win). Either way: writes only to the run worktree and a
per-run TMPDIR; the main .git and the worktree's .git file stay read-only; reads under HOME only
from toolchains, the main repo's .venv/node_modules, the worktree and TMP, never credentials;
network only to localhost (no DNS), minus the cluster's own ports; an allowlisted environment.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from .errors import DelegateError
from .flutter_sdk import flutter_env
from .paths import worktrees_dir
from .procs import allowlisted_env, run_process, write_private
from .sandbox_policy import readable_paths, secret_paths, tool_env

SANDBOX_EXEC = "/usr/bin/sandbox-exec"
TAIL_LINES = 60
# no output for this long kills the tests: a hung flutter_tester idled a node for 600 s (s316-18)
TEST_IDLE_S = 180
PROFILE_HEAD = """(version 1)
(allow default)
(deny file-write*)
(allow file-write* (subpath (param "WT")) (subpath (param "TMP"))
  (literal "/dev/null") (literal "/dev/zero") (literal "/dev/random") (literal "/dev/urandom")
  (literal "/dev/tty") (literal "/dev/dtracehelper") (regex #"^/dev/fd/") (regex #"^/dev/ttys[0-9]+$"))
(deny file-write* (subpath (param "GITDIR")) (literal (param "WTGIT")))
(deny network*)
(allow network-outbound (remote ip "localhost:*"))
(allow network-inbound (local ip "localhost:*"))
(allow network-bind (local ip "localhost:*"))
(allow network* (local unix-socket (subpath (param "TMP"))) (remote unix-socket (subpath (param "TMP"))))
"""


@dataclass(frozen=True)
class SandboxSpec:
    wt: Path
    git_dir: Path  # the main repository's common .git dir
    tmp: Path
    repo: Path  # the main worktree (only its .venv/node_modules are readable)
    deny_ports: tuple[int, ...] = ()  # localhost ports of the cluster itself


@dataclass(frozen=True)
class TestOutcome:
    passed: bool | None  # None: the command could not be run at all
    exit_code: int | None
    tail: str
    error: str | None


def sandbox_kind() -> str | None:
    if shutil.which("srt"):
        return "srt"
    if sys.platform == "darwin" and os.access(SANDBOX_EXEC, os.X_OK):
        return "seatbelt"
    return None


def _real(path: Path) -> Path:
    return Path(os.path.realpath(path))


def _quote(path: Path) -> str:
    return '"' + str(path).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _subpaths(paths: tuple[Path, ...]) -> str:
    return " ".join(f"(subpath {_quote(_real(p))})" for p in paths)


def _ancestors(box: SandboxSpec) -> str:
    """stat() of the denied directories above WT, TMP and the readable toolchain dirs (not their listings):
    without it the shell cannot resolve a path inside the worktree (`cd sub && ...` fails with 'Not a
    directory'), and `~/.local/bin/pytest` from `uv tool` dies in realpath under ~/.local/share/uv."""
    dirs = {parent for path in (box.wt, box.tmp) for parent in _real(path).parents}
    # Readable dirs' ancestors stop short of secrets and other runs' worktrees (the repo path comes from the user:
    # a repo under ~/.claude would otherwise make ~/.claude stat-able past its deny rule).
    blocked = tuple(_real(p) for p in (*secret_paths(), worktrees_dir()))
    for path in readable_paths(box.repo):
        dirs |= {d for d in _real(path).parents if not any(d == b or b in d.parents for b in blocked)}
    dirs = sorted(dirs)
    return " ".join(f"(literal {_quote(d)})" for d in dirs)


def seatbelt_profile(box: SandboxSpec, other_worktrees: Path | None = None) -> str:
    ports = "".join(f'(deny network-outbound (remote ip "localhost:{port}"))\n' for port in box.deny_ports)
    reads = (
        f"(deny file-read* (subpath {_quote(_real(Path.home()))}))\n"
        f"(allow file-read* {_subpaths(readable_paths(box.repo))})\n"
        f"(deny file-read* {_subpaths(secret_paths())})\n"
    )
    if other_worktrees is not None:  # sibling run worktrees are other tasks' code
        reads += f"(deny file-read* (subpath {_quote(other_worktrees)}))\n"
    reads += f"(allow file-read-metadata {_ancestors(box)})\n"
    return PROFILE_HEAD + ports + reads + '(allow file-read* (subpath (param "WT")) (subpath (param "TMP")))\n'


def srt_settings(box: SandboxSpec) -> dict:
    hosts = [f"{host}:{port}" for port in box.deny_ports for host in ("localhost", "127.0.0.1")]
    return {
        "network": {"allowedDomains": ["localhost", "127.0.0.1"], "deniedDomains": hosts, "allowLocalBinding": True},
        "filesystem": {
            "denyRead": [str(Path.home()), *(str(p) for p in secret_paths())],
            "allowRead": [str(box.wt), str(box.tmp), *(str(p) for p in readable_paths(box.repo))],
            "allowWrite": [str(box.wt), str(box.tmp)],
            "denyWrite": [str(box.git_dir), str(box.wt / ".git")],
        },
    }


def _seatbelt_argv(cmd: str, box: SandboxSpec, log_dir: Path) -> list[str]:
    root = _real(worktrees_dir())
    profile = log_dir / "sandbox.sb"
    write_private(profile, seatbelt_profile(box, root if box.wt.is_relative_to(root) else None))
    params = {"WT": box.wt, "TMP": box.tmp, "GITDIR": box.git_dir, "WTGIT": box.wt / ".git"}
    defines = [arg for name, value in params.items() for arg in ("-D", f"{name}={value}")]
    return [SANDBOX_EXEC, *defines, "-f", str(profile), "/bin/sh", "-c", cmd]


def _srt_argv(cmd: str, box: SandboxSpec, log_dir: Path) -> list[str]:
    settings = log_dir / "srt-settings.json"
    write_private(settings, json.dumps(srt_settings(box), indent=1))
    return [shutil.which("srt") or "srt", "--settings", str(settings), cmd]


def run_tests(cmd: str, box: SandboxSpec, timeout_s: float, log_path: Path) -> TestOutcome:
    if not cmd.strip() or cmd.lstrip().startswith("-") or "\0" in cmd:
        return TestOutcome(None, None, "", f"недопустимая команда тестов: {cmd!r}")
    kind = sandbox_kind()
    if kind is None:
        return TestOutcome(None, None, "", "нет песочницы для тестов: установи srt (npm i -g @anthropic-ai/sandbox-runtime)")
    box.tmp.mkdir(mode=0o700, parents=True, exist_ok=True)
    real = SandboxSpec(_real(box.wt), _real(box.git_dir), _real(box.tmp), _real(box.repo), box.deny_ports)
    try:  # the Flutter SDK clone and wrappers run here, outside the sandbox
        extra = {"TMPDIR": str(real.tmp), **tool_env(real.tmp)}
        extra.update(flutter_env(real.repo, real.wt, real.tmp, os.environ.get("PATH", "")))
    except DelegateError as exc:
        return TestOutcome(None, None, "", str(exc))
    argv = (_srt_argv if kind == "srt" else _seatbelt_argv)(cmd, real, log_path.parent)
    env = allowlisted_env(os.environ, extra)
    result = run_process(argv, cwd=real.wt, env=env, timeout_s=timeout_s, log_path=log_path, idle_s=TEST_IDLE_S)
    tail = result.tail(TAIL_LINES) or f"[код {result.exit_code}, вывода нет]"
    return TestOutcome(result.exit_code == 0, result.exit_code, tail, None)
