"""Flutter in the test sandbox: a per-run clone of the SDK and flutter/dart wrappers.

The SDK writes into its own bin/cache (engine.stamp, lockfile, downloads/) and the dart
state dir in HOME, and its git reads ~/.gitconfig — all write-denied or secret inside the
sandbox. So the SDK is cloned into the run's TMP (one clonefile copy, dies with the run)
and flutter/dart are wrapped: HOME and PUB_CACHE are overridden only for those two commands
(a HOME override for the whole command would break Go's GOPATH). pub get is not run: the
step's commands go with --no-pub and the dependencies come from the main tree's
.dart_tool/package_config.json (absolute paths, valid as is). `dart run slang` goes around
pub altogether — a direct run of bin/slang.dart with --packages from the main tree, because
the SDK clone makes pub's resolution "stale" and pub would go to the network.
A command written without --no-pub must not go to pub either: Flutter skips pub get only when
pubspec.yaml is older than pubspec.lock and package_config.json and .dart_tool/version exists, so a
fresh worktree is stamped like the main tree (see _stamp_pub_state) when it shares its pubspec and lock.
"""
from __future__ import annotations

import filecmp
import json
import os
import shlex
import shutil
import subprocess
import sys
import urllib.parse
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


def _slang_script(repo: Path, dirs: list[str]) -> Path | None:
    """bin/slang.dart of the slang package from the first project's package_config (the main tree),
    or None if no project has it: `dart run slang` then just goes through pub as before.

    Broken JSON, a file of an unexpected shape or a missing slang package is normal, never an exception outward.
    """
    for d in dirs:
        config = repo / d / ".dart_tool" / "package_config.json"
        try:
            data = json.loads(config.read_text())
        except (OSError, ValueError):
            continue
        packages = data.get("packages") if isinstance(data, dict) else None
        if not isinstance(packages, list):
            continue
        pkg = next((p for p in packages if isinstance(p, dict) and p.get("name") == "slang"), None)
        uri = pkg.get("rootUri") if pkg is not None else None
        if not isinstance(uri, str):
            continue
        try:
            if uri.startswith("file://"):
                root = Path(urllib.parse.unquote(urllib.parse.urlparse(uri).path))
            else:  # relative rootUri: relative to this file's .dart_tool dir
                root = (config.parent / uri).resolve()
        except (OSError, ValueError):
            continue
        script = root / "bin" / "slang.dart"
        if script.is_file():
            return script
    return None


def _write_wrappers(sdk: Path, tmp: Path, pub_cache: Path, slang: Path | None = None) -> Path:
    """flutter/dart wrappers that give the SDK a HOME and a pub cache inside the run's TMP.

    With slang, the dart wrapper also runs `dart run slang[:slang]` directly against the
    project's package_config (pub would go to the network for a cloned SDK)."""
    bin_dir = tmp / BIN_DIR
    bin_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    home = tmp / "flutter-home"
    env_prefix = (
        f"HOME={shlex.quote(str(home))} PUB_CACHE={shlex.quote(str(pub_cache))} "
        f"FLUTTER_SUPPRESS_ANALYTICS=true GIT_CONFIG_NOSYSTEM=1 "
    )
    for name in WRAPPER_NAMES:
        script = f"#!/bin/sh\nmkdir -p {shlex.quote(str(home))}\n"
        if name == "dart" and slang is not None:
            script += (
                "if [ \"$1\" = run ] && { [ \"$2\" = slang ] || [ \"$2\" = slang:slang ]; }; then\n"
                "  shift 2\n"
                f"  {env_prefix}exec {shlex.quote(str(sdk / 'bin' / 'dart'))} "
                f"--packages=.dart_tool/package_config.json {shlex.quote(str(slang))} \"$@\"\n"
                "fi\n"
            )
        script += f"{env_prefix}exec {shlex.quote(str(sdk / 'bin' / name))} \"$@\"\n"
        path = bin_dir / name
        path.write_text(script)
        path.chmod(0o755)
    return bin_dir


def _same_content(a: Path, b: Path) -> bool:
    return a.is_file() and b.is_file() and filecmp.cmp(a, b, shallow=False)


def _stamp_pub_state(source: Path, target: Path) -> None:
    """Make the worktree project look as pub-fresh as the main tree's, so Flutter does not run pub get.

    A checkout stamps pubspec.yaml and pubspec.lock with its own time and has no .dart_tool/version, while
    the copied package_config keeps the old time: Flutter decides "stale" and goes to pub.dev. Only when the
    pubspec and the lock equal the main tree's — then its package_config describes this worktree too;
    otherwise the decision stays Flutter's (an honest red, not a hidden one)."""
    version = source / ".dart_tool" / "version"
    names = ("pubspec.yaml", "pubspec.lock")
    if not version.is_file() or not all(_same_content(source / n, target / n) for n in names):
        return
    shutil.copy2(version, target / ".dart_tool" / "version")
    for name in names:
        stat = (source / name).stat()
        os.utime(target / name, ns=(stat.st_atime_ns, stat.st_mtime_ns))


def _copy_package_configs(repo: Path, wt: Path, dirs: list[str]) -> None:
    """Fresh worktrees have no .dart_tool; copy the main tree's package_config (never overwrite).
    package_graph.json is restored on its own when missing: build_runner in a worker round can drop it
    while package_config stays, and flutter test then crashes (PathNotFoundException)."""
    for d in dirs:
        source = repo / d / ".dart_tool" / "package_config.json"
        target = wt / d / ".dart_tool" / "package_config.json"
        if not source.is_file():
            continue
        graph, graph_target = repo / d / ".dart_tool" / "package_graph.json", target.parent / "package_graph.json"
        if target.is_file():
            if graph.is_file() and not graph_target.is_file():
                shutil.copy2(graph, graph_target)
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        if graph.is_file():
            shutil.copy2(graph, graph_target)
        _stamp_pub_state(repo / d, wt / d)


def flutter_env(repo: Path, wt: Path, tmp: Path, path_env: str) -> dict[str, str]:
    """{} if the worktree has no Flutter project or no Flutter SDK is installed; else {"PATH": ...}."""
    dirs = _project_dirs(wt)
    root = _sdk_root(path_env) if dirs else None
    if root is None:
        return {}
    sdk = _copy_sdk(root, tmp)
    pub_cache = Path(os.environ["PUB_CACHE"]) if os.environ.get("PUB_CACHE") else Path.home() / ".pub-cache"
    slang = _slang_script(repo, dirs)
    _write_wrappers(sdk, tmp, pub_cache, slang)
    _copy_package_configs(repo, wt, dirs)
    return {"PATH": f"{tmp}/{BIN_DIR}{os.pathsep}{path_env}"}
