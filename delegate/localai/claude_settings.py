"""settings.json for every `claude -p` delegate starts (passed with --restricted --settings).

Verified against Claude Code 2.1.280 and https://code.claude.com/docs/en/settings-reference:
sandbox.{enabled, failIfUnavailable, autoAllowBashIfSandboxed, allowUnsandboxedCommands,
filesystem.{denyWrite,denyRead,allowRead}, network.{allowedDomains,strictAllowlist},
credentials.envVars[{name,mode:"deny"}]}, permissions.{defaultMode:"dontAsk", allow, deny,
blockReadsOutsideWorkingDirectories, disableBypassPermissionsMode:"disable"}, disableAllHooks,
autoMemoryEnabled. Read/Edit rules use //absolute paths; sandbox paths are plain absolute paths.
A probe run of the real binary confirmed: Bash cannot write outside the worktree and TMPDIR, has
no network, cannot read ~/.ssh, cannot touch the main .git, and does not see ANTHROPIC_AUTH_TOKEN.
"""
from __future__ import annotations

import json
import os
import threading
from pathlib import Path

from .procs import write_private
from .sandbox_policy import readable_paths, secret_paths
from .scope_rules import Scope

READ_RULES = ["Read", "Glob", "Grep"]
DENIED_ENV = ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY")


def _real(path: Path) -> str:
    return os.path.realpath(path)


def edit_rules(root: Path, scope: Scope) -> list[str]:
    base = _real(root)
    return [f"Edit(/{base}/{entry}**)" if entry.endswith("/") else f"Edit(/{base}/{entry})" for entry in scope.entries]


def _permissions(allow: list[str], deny: list[str]) -> dict:
    return {
        "defaultMode": "dontAsk",
        "allow": allow,
        "deny": deny,
        "blockReadsOutsideWorkingDirectories": True,
        "disableBypassPermissionsMode": "disable",
    }


def _sandbox(deny_write: list[str], extra_dirs: tuple[str, ...] = (), repo: Path | None = None) -> dict:
    """blockReadsOutsideWorkingDirectories closes HOME; toolchains (and the repo's .venv) reopen."""
    readable = [str(p) for p in readable_paths(repo or Path("/nonexistent"))]
    return {
        "enabled": True,
        "failIfUnavailable": True,
        "autoAllowBashIfSandboxed": True,
        "allowUnsandboxedCommands": False,
        "filesystem": {
            "allowWrite": list(extra_dirs),
            "denyWrite": deny_write,
            "denyRead": [str(p) for p in secret_paths()],
            "allowRead": [*readable, *extra_dirs],
        },
        # Bash needs no network: Claude Code itself (outside the sandbox) talks to the backend, and on
        # macOS reaching 127.0.0.1 from the sandbox would need allowLocalBinding, i.e. every local port.
        "network": {"allowedDomains": [], "strictAllowlist": True},
        "credentials": {"envVars": [{"name": name, "mode": "deny"} for name in DENIED_ENV]},
    }


def _base(permissions: dict) -> dict:
    return {"disableAllHooks": True, "autoMemoryEnabled": False, "permissions": permissions}


def worker_settings(wt: Path, git_dir: Path, scope: Scope, tmp: Path, repo: Path,
                    test_wrapper: Path | None = None) -> dict:
    """tmp holds the tool caches (sandbox_policy.tool_env), so it is writable and readable for Bash.
    test_wrapper (worker_test.py) is the one command that leaves this sandbox: matched as exact text, so
    arguments, prefixes and compound commands stay sandboxed, and it runs the tests in delegate's own sandbox."""
    base = _real(wt)
    deny = [f"Edit(/{base}/{path})" for path in scope.read]
    deny_write = [_real(git_dir), f"{base}/.git", *(f"{base}/{path}" for path in scope.read)]
    sandbox = _sandbox(deny_write, (_real(tmp),), repo)
    allow = READ_RULES + edit_rules(wt, scope)
    if test_wrapper is not None:
        sandbox = {**sandbox, "excludedCommands": [str(test_wrapper)]}
        allow = [*allow, f"Bash({test_wrapper})"]
    return {**_base(_permissions(allow, deny)), "sandbox": sandbox}


def ask_settings() -> dict:
    return {**_base(_permissions(list(READ_RULES), [])), "sandbox": _sandbox([])}


def architect_settings(cwd: Path, edit_scope: Scope | None) -> dict:
    """Claude on the subscription: no Bash at all, edits (arbiter only) limited to the run's scope."""
    edits = edit_rules(cwd, edit_scope) if edit_scope is not None else []
    return _base(_permissions(READ_RULES + edits, []))



def takeover_settings(cwd: Path, scope: Scope) -> dict:
    """Claude writing a task itself: Edit rules also govern Write; context files stay read-only."""
    base = _real(cwd)
    deny = [f"Edit(/{base}/{path})" for path in scope.read]
    return _base(_permissions(READ_RULES + edit_rules(cwd, scope), deny))

def write_settings(path: Path, settings: dict) -> Path:
    """Atomic, so a concurrent `claude` never reads a half-written file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    write_private(tmp, json.dumps(settings, indent=1, ensure_ascii=False))
    os.replace(tmp, path)
    return path
