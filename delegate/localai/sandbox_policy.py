"""What sandboxed commands (delegate's tests and the worker's Bash) may read, and the tool env they get.

Reads under HOME are least-privilege: only toolchains, the main repo's dependency dirs (.venv,
node_modules), the worktree and the run's TMP. Credential files are denied even inside those.
"""
from __future__ import annotations

from pathlib import Path
from typing import Iterable
from urllib.parse import urlsplit

from .config import Backend
from .listeners import listening_ports
from .paths import runs_dir, worker_config_root

SECRET_PATHS = (
    ".ssh", ".aws", ".gnupg", ".netrc", ".git-credentials", ".gitconfig", ".config/git/credentials",
    ".config/local-ai", ".config/gh", ".config/gcloud", ".config/op", ".azure", ".docker", ".kube", ".npmrc",
    ".pypirc", ".pgpass", ".my.cnf", ".vault-token", ".terraformrc", ".terraform.d", ".gradle/gradle.properties",
    ".m2/settings.xml", ".cargo/credentials", ".cargo/credentials.toml", ".zsh_history", ".bash_history",
    ".python_history", ".claude.json", ".claude", "Library/Keychains", "Library/Cookies",
    ".pub-cache/credentials.json", ".local/share/uv/credentials",
)
TOOLCHAIN_READ = (
    ".pyenv", ".local/bin", ".local/lib", ".local/share/uv", ".cache/uv", ".cargo/bin", ".cargo/registry",
    ".cargo/git", ".rustup", ".nvm", ".volta", ".bun", ".deno", "go", ".sdkman", ".asdf", ".local/share/mise",
    ".rbenv", ".nodenv", ".jenv", "miniconda3", "miniforge3", "anaconda3", ".conda", ".local/share/virtualenvs",
    ".npm", ".local/share/pnpm", "Library/pnpm", ".m2/repository", ".gradle/caches", ".gradle/wrapper",
    ".pub-cache", "fvm", ".fvm",  # fvm SDKs: package_config points flutter/flutter_test there
)
REPO_DEPENDENCY_DIRS = (".venv", "node_modules")  # e.g. `<repo>/.venv/bin/python -m pytest`
DASHBOARD_PORT = 8765
LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def secret_paths() -> tuple[Path, ...]:
    home = Path.home()
    private_state = (runs_dir(), worker_config_root())  # logs and transcripts of other runs
    return tuple(home / rel for rel in SECRET_PATHS) + private_state


def readable_paths(repo: Path) -> tuple[Path, ...]:
    home = Path.home()
    return tuple(home / rel for rel in TOOLCHAIN_READ) + tuple(repo / name for name in REPO_DEPENDENCY_DIRS)


def local_ports(backends: Iterable[Backend]) -> tuple[int, ...]:
    """Cluster endpoints on this machine (llama-server, the LiteLLM gateway) and the `delegate ui` port:
    tests must not reach them. The dashboard token is printed where sandboxed code may read it."""
    ports = [DASHBOARD_PORT]
    for backend in backends:
        parts = urlsplit(backend.base_url)
        if parts.hostname in LOCAL_HOSTS and parts.port:
            ports.append(parts.port)
    return tuple(sorted(set(ports)))



def blocked_ports(backends: Iterable[Backend]) -> tuple[int, ...]:
    """Ports a test sandbox denies: the cluster's own and every loopback listener open before the tests.
    Servers the tests start get new ports and stay reachable. DelegateError when the scan fails."""
    return tuple(sorted({*local_ports(backends), *listening_ports()}))


def tool_env(tmp: Path) -> dict[str, str]:
    """Writable caches and build dirs inside the run's TMP, so tools work in the sandbox and leave
    nothing in the worktree. Never trust an old .pyc: rounds can rewrite a file at the same size."""
    cache = tmp / "cache"
    return {
        "PYTHONDONTWRITEBYTECODE": "1", "PYTHONPYCACHEPREFIX": str(tmp / "no-pycache"),
        "XDG_CACHE_HOME": str(cache), "UV_CACHE_DIR": str(cache / "uv"), "PIP_CACHE_DIR": str(cache / "pip"),
        "UV_PROJECT_ENVIRONMENT": str(tmp / "venv"), "MYPY_CACHE_DIR": str(cache / "mypy"),
        "RUFF_CACHE_DIR": str(cache / "ruff"), "npm_config_cache": str(cache / "npm"),
        "GOCACHE": str(cache / "go-build"), "CARGO_TARGET_DIR": str(tmp / "cargo-target"),
        "GOLANGCI_LINT_CACHE": str(cache / "golangci-lint"),
    }
