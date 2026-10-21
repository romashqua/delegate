"""Flutter in the test sandbox: a per-run clone of the SDK and flutter/dart wrappers.

The SDK writes into its own bin/cache (engine.stamp, lockfile, downloads/) and the dart
state dir in HOME, and its git reads ~/.gitconfig — all write-denied or secret inside the
sandbox. So the SDK is cloned into the run's TMP (one clonefile copy, dies with the run)
and flutter/dart are wrapped: HOME and PUB_CACHE are overridden only for those two commands
(a HOME override for the whole command would break Go's GOPATH). pub get is not run: the
step's commands go with --no-pub and the dependencies come from the main tree's
.dart_tool/package_config.json (absolute paths, valid as is).
"""
from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from .errors import DelegateError

SDK_DIR = "flutter-sdk"
BIN_DIR = "flutter-bin"
WRAPPER_NAMES = ("flutter", "dart")


def _project_dirs(wt: Path) -> list[str]:
    """'' for the worktree root plus each direct subdirectory with a pubspec.yaml (no deeper)."""
    if not wt.is_dir():
        return []
    dirs = [""] if (wt / "pubspec.yaml").is_file() else []
    dirs.extend(child.name for child in wt.iterdir() if child.is_dir() and (child / "pubspec.yaml").is_file())
    return sorted(dirs)


def _sdk_root(path_env: str) -> Path | None:
    """The root of the Flutter SDK on path_env (.. of the bin dir), or None if it looks broken."""
    found = shutil.which("flutter", path=path_env)
    if not found:
        return None
    root = Path(os.path.realpath(found)).parent.parent
    return root if (root / "bin" / "cache" / "dart-sdk").is_dir() else None


def _copy_sdk(root: Path, tmp: Path) -> Path:
    """A clonefile copy of the SDK in tmp/flutter-sdk (tmp/flutter-sdk.partial while copying)."""
    sdk = tmp / SDK_DIR
    if sdk.exists():  # one clone per run: the second call must not re-copy
        return sdk
    tmp.mkdir(mode=0o700, parents=True, exist_ok=True)  # run_tests creates it, but not in isolation
    partial = tmp / (SDK_DIR + ".partial")
    if partial.exists():  # a leftover of an interrupted copy would swallow the new one (cp -R into a dir)
        shutil.rmtree(partial)
    argv = ["cp", "-c" if sys.platform == "darwin" else "--reflink=auto", "-R", str(root), str(partial)]
    result = subprocess.run(argv, capture_output=True)
    if result.returncode != 0:
        raise DelegateError(f"клон Flutter SDK не удался: {result.stderr.decode().strip()}")
    os.replace(partial, sdk)
    return sdk


def _write_wrappers(sdk: Path, tmp: Path, pub_cache: Path) -> Path:
    """flutter/dart wrappers that give the SDK a HOME and a pub cache inside the run's TMP."""
    bin_dir = tmp / BIN_DIR
    bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = tmp / "flutter-home"
    for name in WRAPPER_NAMES:
        script = (
            "#!/bin/sh\n"
            f"mkdir -p {shlex.quote(str(home))}\n"
            f"HOME={shlex.quote(str(home))} PUB_CACHE={shlex.quote(str(pub_cache))} "
            f"FLUTTER_SUPPRESS_ANALYTICS=true GIT_CONFIG_NOSYSTEM=1 "
            f"exec {shlex.quote(str(sdk / 'bin' / name))} \"$@\"\n"
        )
        path = bin_dir / name
        path.write_text(script)
        path.chmod(0o755)
    return bin_dir


def _copy_package_configs(repo: Path, wt: Path, dirs: list[str]) -> None:
    """Fresh worktrees have no .dart_tool; copy the main tree's package_config (never overwrite)."""
    for d in dirs:
        source = repo / d / ".dart_tool" / "package_config.json"
        target = wt / d / ".dart_tool" / "package_config.json"
        if not source.is_file() or target.is_file():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        graph = repo / d / ".dart_tool" / "package_graph.json"
        if graph.is_file():
            shutil.copy2(graph, target.parent / "package_graph.json")


def flutter_env(repo: Path, wt: Path, tmp: Path, path_env: str) -> dict[str, str]:
    """{} if the worktree has no Flutter project or no Flutter SDK is installed; else {"PATH": ...}."""
    dirs = _project_dirs(wt)
    root = _sdk_root(path_env) if dirs else None
    if root is None:
        return {}
    sdk = _copy_sdk(root, tmp)
    pub_cache = Path(os.environ["PUB_CACHE"]) if os.environ.get("PUB_CACHE") else Path.home() / ".pub-cache"
    _write_wrappers(sdk, tmp, pub_cache)
    _copy_package_configs(repo, wt, dirs)
    return {"PATH": f"{tmp}/{BIN_DIR}{os.pathsep}{path_env}"}
