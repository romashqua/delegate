"""flutter_sdk in isolation: a fake Flutter SDK in a temp dir (real cp, no real Flutter).
No test drives the real run_tests: a nested sandbox does not start inside the node's sandbox;
the main checks the whole chain with a real Flutter at acceptance."""
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from localai import flutter_sdk
from localai.errors import DelegateError


def _fake_sdk(tmp_path: Path, name: str = "sdk") -> Path:
    """The root of a fake Flutter SDK: an executable bin/flutter that prints its environment,
    a bin/dart, and an empty bin/cache/dart-sdk (the marker flutter_sdk checks)."""
    root = tmp_path / name
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True)
    (root / "bin" / "cache" / "dart-sdk").mkdir(parents=True)
    flutter = bin_dir / "flutter"
    flutter.write_text("#!/bin/sh\necho \"$HOME $PUB_CACHE $@\"\n")
    flutter.chmod(0o755)
    dart = bin_dir / "dart"
    dart.write_text("#!/bin/sh\necho dart\n")
    dart.chmod(0o755)
    (bin_dir / "flutter-version").write_text("3.9.0\n")
    return root


def _with_sdk(tmp_path: Path, monkeypatch, name: str = "sdk") -> Path:
    """The fake SDK's bin at the front of the PATH flutter_sdk searches."""
    root = _fake_sdk(tmp_path, name)
    monkeypatch.setenv("PATH", f"{root / 'bin'}:/usr/bin:/bin")
    return root


def _wt_with_project(tmp_path: Path, project_dir: str | None = None) -> Path:
    wt = tmp_path / "wt"
    base = wt / project_dir if project_dir else wt
    base.mkdir(parents=True)
    (base / "pubspec.yaml").write_text("name: app\n")
    return wt


def test_no_pubspec_means_no_flutter_env(tmp_path, monkeypatch):
    _with_sdk(tmp_path, monkeypatch)

    assert flutter_sdk.flutter_env(tmp_path / "repo", tmp_path / "wt", tmp_path / "tmp", os.environ["PATH"]) == {}


def test_no_flutter_on_path_means_no_env(tmp_path, monkeypatch):
    _wt_with_project(tmp_path)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    assert flutter_sdk.flutter_env(tmp_path / "repo", tmp_path / "wt", tmp_path / "tmp", "/usr/bin:/bin") == {}


def test_sdk_without_dart_sdk_cache_is_not_used(tmp_path, monkeypatch):
    """A `flutter` that is not a real SDK checkout must not produce a broken wrapper."""
    root = _with_sdk(tmp_path, monkeypatch)
    shutil.rmtree(root / "bin" / "cache")

    assert flutter_sdk.flutter_env(tmp_path / "repo", _wt_with_project(tmp_path), tmp_path / "tmp",
                                   os.environ["PATH"]) == {}


def test_project_in_a_subdirectory_gets_a_clone(tmp_path, monkeypatch):
    """Regression: the main's 21.10 probe had the project in a direct subdirectory of the worktree."""
    root = _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")

    env = flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp_path / "tmp", os.environ["PATH"])

    sdk = tmp_path / "tmp" / "flutter-sdk"
    assert env == {"PATH": f"{tmp_path / 'tmp' / 'flutter-bin'}{os.pathsep}{os.environ['PATH']}"}
    assert sdk.exists() and (sdk / "bin" / "flutter").exists()
    assert not (tmp_path / "tmp" / "flutter-sdk.partial").exists()
    assert (sdk / "bin" / "cache" / "dart-sdk").is_dir()


def test_second_call_does_not_recopy(tmp_path, monkeypatch):
    """One clone per run: a marker inside the clone must survive the second call."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path)
    tmp = tmp_path / "tmp"

    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])
    marker = tmp / "flutter-sdk" / "survives.txt"
    marker.write_text("still here\n")

    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])

    assert marker.read_text() == "still here\n"


def test_wrapper_overrides_home_and_pub_cache_for_flutter_only(tmp_path, monkeypatch):
    """The wrapper must give the SDK a HOME inside the run's TMP (dart state) and the project's
    pub cache, and pass the arguments through — this is what let `flutter test --no-pub` pass."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path)
    tmp = tmp_path / "tmp"
    env = flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])

    assert env["PATH"].startswith(str(tmp / "flutter-bin"))
    for name in ("flutter", "dart"):
        wrapper = tmp / "flutter-bin" / name
        assert stat.S_IMODE(wrapper.stat().st_mode) == 0o755
    home = tmp_path / "home" / ".pub-cache"
    monkeypatch.setenv("PUB_CACHE", str(home))
    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])
    out = subprocess.run([str(tmp / "flutter-bin" / "flutter"), "--no-pub"], capture_output=True, text=True)

    assert out.returncode == 0
    assert out.stdout.split() == [str(tmp / "flutter-home"), str(home), "--no-pub"]
    assert (tmp / "flutter-home").is_dir()


def test_package_config_is_copied_from_the_main_tree(tmp_path, monkeypatch):
    """.dart_tool is not in git, so a fresh worktree has no package_config; the paths inside are
    absolute (SDK and .pub-cache) and valid as is, never overwritten if the worktree already has one."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")
    repo = tmp_path / "repo"
    (repo / "app" / ".dart_tool").mkdir(parents=True)
    (repo / "app" / ".dart_tool" / "package_config.json").write_text("{'packages': []}\n")
    (repo / "app" / ".dart_tool" / "package_graph.json").write_text("{'roots': []}\n")

    flutter_sdk.flutter_env(repo, wt, tmp_path / "tmp", os.environ["PATH"])

    assert (wt / "app" / ".dart_tool" / "package_config.json").read_text() == "{'packages': []}\n"
    assert (wt / "app" / ".dart_tool" / "package_graph.json").read_text() == "{'roots': []}\n"


def test_existing_package_config_is_never_overwritten(tmp_path, monkeypatch):
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")
    repo = tmp_path / "repo"
    (wt / "app" / ".dart_tool").mkdir(parents=True)
    (wt / "app" / ".dart_tool" / "package_config.json").write_text("{'packages': ['mine']}\n")
    (repo / "app" / ".dart_tool").mkdir(parents=True)
    (repo / "app" / ".dart_tool" / "package_config.json").write_text("{'packages': []}\n")

    flutter_sdk.flutter_env(repo, wt, tmp_path / "tmp", os.environ["PATH"])

    assert (wt / "app" / ".dart_tool" / "package_config.json").read_text() == "{'packages': ['mine']}\n"


def test_lost_package_graph_is_restored_when_package_config_stays(tmp_path, monkeypatch):
    """build_runner in a worker round dropped .dart_tool/package_graph.json but kept package_config (E1, s316-16):
    flutter test then crashed with PathNotFoundException. The graph comes back from the main tree on the next run."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")
    repo = tmp_path / "repo"
    (wt / "app" / ".dart_tool").mkdir(parents=True)
    (wt / "app" / ".dart_tool" / "package_config.json").write_text("{'packages': ['mine']}\n")
    (repo / "app" / ".dart_tool").mkdir(parents=True)
    (repo / "app" / ".dart_tool" / "package_config.json").write_text("{'packages': []}\n")
    (repo / "app" / ".dart_tool" / "package_graph.json").write_text("{'roots': []}\n")

    flutter_sdk.flutter_env(repo, wt, tmp_path / "tmp", os.environ["PATH"])

    assert (wt / "app" / ".dart_tool" / "package_config.json").read_text() == "{'packages': ['mine']}\n"
    assert (wt / "app" / ".dart_tool" / "package_graph.json").read_text() == "{'roots': []}\n"


def _pub_is_fresh(project: Path) -> bool:
    """Flutter's own rule for skipping `pub get` (flutter_tools/lib/src/dart/pub.dart, checkUpToDate):
    pubspec.lock exists, pubspec.yaml is older than both pubspec.lock and package_config.json,
    and .dart_tool/version exists (its content is the SDK version, the same in the clone)."""
    yaml, lock = project / "pubspec.yaml", project / "pubspec.lock"
    config, version = project / ".dart_tool" / "package_config.json", project / ".dart_tool" / "version"
    return (lock.is_file() and config.is_file() and version.is_file()
            and yaml.stat().st_mtime_ns < lock.stat().st_mtime_ns and yaml.stat().st_mtime_ns < config.stat().st_mtime_ns)


def _main_tree_project(repo: Path, lock: str = "packages: {}\n") -> Path:
    """A main-tree project where pub get ran after the pubspec was written (yaml < lock == config)."""
    app = repo / "app"
    (app / ".dart_tool").mkdir(parents=True)
    (app / "pubspec.yaml").write_text("name: app\n")
    (app / "pubspec.lock").write_text(lock)
    (app / ".dart_tool" / "package_config.json").write_text("{'packages': []}\n")
    (app / ".dart_tool" / "version").write_text("3.9.0")
    os.utime(app / "pubspec.yaml", ns=(1_000_000_000_000_000_000,) * 2)
    for later in (app / "pubspec.lock", app / ".dart_tool" / "package_config.json"):
        os.utime(later, ns=(1_000_000_100_000_000_000,) * 2)
    return app


def test_fresh_worktree_with_the_same_lock_makes_pub_get_unnecessary(tmp_path, monkeypatch):
    """git checkout stamps yaml and lock with the checkout time and the copied package_config keeps the
    old one, and .dart_tool/version is absent: Flutter then runs pub get (the network) for a command without
    --no-pub. The worktree must look exactly as up to date as the main tree whose lock it shares."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")
    repo = tmp_path / "repo"
    _main_tree_project(repo)
    (wt / "app" / "pubspec.lock").write_text("packages: {}\n")  # a checkout: lock after yaml, both newer than the config
    assert not _pub_is_fresh(wt / "app")

    flutter_sdk.flutter_env(repo, wt, tmp_path / "tmp", os.environ["PATH"])

    assert _pub_is_fresh(wt / "app")
    assert (wt / "app" / ".dart_tool" / "version").read_text() == "3.9.0"
    assert (wt / "app" / "pubspec.yaml").read_text() == "name: app\n"  # only the mtime is touched


def test_worktree_with_another_lock_is_not_declared_up_to_date(tmp_path, monkeypatch):
    """The base's lock differs from the main tree's: the copied package_config does not describe it,
    so pub get must stay Flutter's call (an honest red), not be hidden by stamps."""
    _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path, "app")
    repo = tmp_path / "repo"
    _main_tree_project(repo)
    (wt / "app" / "pubspec.lock").write_text("packages: {new_dep: {}}\n")

    flutter_sdk.flutter_env(repo, wt, tmp_path / "tmp", os.environ["PATH"])

    assert not _pub_is_fresh(wt / "app")
    assert not (wt / "app" / ".dart_tool" / "version").exists()


def test_failing_cp_is_a_delegate_error(tmp_path, monkeypatch):
    """A broken clone must be reported as DelegateError (run_tests turns it into a
    'could not run' outcome), not as an exception or a half-cloned SDK."""
    root = _with_sdk(tmp_path, monkeypatch)
    wt = _wt_with_project(tmp_path)
    fake_bin = tmp_path / "cpbin"
    fake_bin.mkdir()
    failing = fake_bin / "cp"
    failing.write_text(f"#!/bin/sh\necho 'cp: no space left' >&2\nexit 1\n")
    failing.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{root / 'bin'}{os.pathsep}/usr/bin:/bin")

    with pytest.raises(DelegateError, match="Flutter SDK"):
        flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp_path / "tmp", os.environ["PATH"])

    assert not (tmp_path / "tmp" / "flutter-sdk").exists()
    assert not (tmp_path / "tmp" / "flutter-sdk.partial").exists()


def test_run_tests_env_merges_flutter_path_and_reported_errors(tmp_path, monkeypatch):
    """Additive change in run_tests: the flutter PATH reaches the sandbox env, and a DelegateError
    of flutter_env becomes a 'could not run' outcome like the no-sandbox branch."""
    from localai import sandbox

    wt, git_dir, tmp = tmp_path / "wt", tmp_path / "maingit", tmp_path / "runtmp"
    for path in (wt, git_dir, tmp):
        path.mkdir()
    box = sandbox.SandboxSpec(wt, git_dir, tmp, tmp_path / "repo", ())
    fake_root = tmp_path / "fakeroot"
    (fake_root / "bin").mkdir(parents=True)
    monkeypatch.setattr(sandbox, "sandbox_kind", lambda: "seatbelt")
    monkeypatch.setattr(sandbox, "_seatbelt_argv", lambda cmd, real, log_dir: ("sandbox-exec", cmd))
    calls = []
    monkeypatch.setattr(sandbox, "run_process",
                        lambda argv, **kw: calls.append(kw["env"]) or type("R", (), {
                            "exit_code": 0, "stdout": "", "stderr": "",
                            "tail": lambda self, n=40: ""})())
    monkeypatch.setattr(sandbox, "flutter_env",
                        lambda repo, w, t, path_env: {"PATH": f"{t / 'flutter-bin'}{os.pathsep}{path_env}"})

    outcome = sandbox.run_tests("true", box, 30, tmp_path / "logs" / "t.log")

    env = calls[0]
    assert env["PATH"].startswith(str(tmp / "flutter-bin"))
    assert env["TMPDIR"] == str(tmp) and env["UV_CACHE_DIR"] == str(tmp / "cache" / "uv")
    assert outcome.passed is True and outcome.error is None

    monkeypatch.setattr(sandbox, "flutter_env",
                        lambda *a, **k: (_ for _ in ()).throw(DelegateError("клон Flutter SDK не удался: boom")))
    broken = sandbox.run_tests("true", box, 30, tmp_path / "logs" / "t2.log")

    assert (broken.passed, broken.error) == (None, "клон Flutter SDK не удался: boom")
    assert len(calls) == 1


def _slang_setup(tmp_path: Path, monkeypatch, has_slang: bool = True):
    """The fake SDK with a dart that prints one line per argument, a worktree with a mobile project,
    and the main tree's package_config (with or without a slang package). Returns (wt, slang.dart or None)."""
    root = _with_sdk(tmp_path, monkeypatch)
    dart = root / "bin" / "dart"  # before flutter_env: the clone is taken from this file
    dart.write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
    dart.chmod(0o755)
    wt = _wt_with_project(tmp_path, "mobile")
    repo = tmp_path / "repo"
    if has_slang:  # a space in the pub cache path exercises the wrapper's quoting
        slang_root = tmp_path / "pub cache" / "slang-4.18.0"
        (slang_root / "bin").mkdir(parents=True)
        (slang_root / "bin" / "slang.dart").write_text("// fake slang\n")
        package = {"name": "slang", "rootUri": slang_root.as_uri(), "packageUri": "lib/"}
    else:
        package = {"name": "other", "rootUri": (tmp_path / "pub" / "other-1.0.0").as_uri(), "packageUri": "lib/"}
    (repo / "mobile" / ".dart_tool").mkdir(parents=True)
    (repo / "mobile" / ".dart_tool" / "package_config.json").write_text(json.dumps({"packages": [package]}))
    return wt, (slang_root / "bin" / "slang.dart" if has_slang else None)


def test_dart_run_slang_runs_the_script_directly_with_the_projects_package_config(tmp_path, monkeypatch):
    """`dart run slang --watch` goes around pub: a direct run of bin/slang.dart with the
    project's package_config (relative to the cwd = project root), arguments passed through."""
    wt, slang = _slang_setup(tmp_path, monkeypatch)
    tmp = tmp_path / "tmp"
    env = flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])

    assert env["PATH"].startswith(str(tmp / "flutter-bin"))
    out = subprocess.run([str(tmp / "flutter-bin" / "dart"), "run", "slang", "--watch", "a b"],
                         cwd=wt / "mobile", capture_output=True, text=True)

    assert out.returncode == 0
    # one line per argument: the spaced slang path and the spaced "a b" argument each stay one line
    assert out.stdout.splitlines() == ["--packages=.dart_tool/package_config.json", str(slang), "--watch", "a b"]


def test_dart_run_slang_colon_slang_is_intercepted_too(tmp_path, monkeypatch):
    wt, slang = _slang_setup(tmp_path, monkeypatch)
    tmp = tmp_path / "tmp"
    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])
    out = subprocess.run([str(tmp / "flutter-bin" / "dart"), "run", "slang:slang"],
                         cwd=wt / "mobile", capture_output=True, text=True)

    assert out.returncode == 0
    assert out.stdout.splitlines() == ["--packages=.dart_tool/package_config.json", str(slang)]


def test_other_dart_commands_pass_through(tmp_path, monkeypatch):
    """Only `run slang[:slang]` is intercepted; any other dart call goes through pub as before."""
    wt, _ = _slang_setup(tmp_path, monkeypatch)
    tmp = tmp_path / "tmp"
    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])
    out = subprocess.run([str(tmp / "flutter-bin" / "dart"), "run", "build_runner", "build"],
                         cwd=wt / "mobile", capture_output=True, text=True)

    assert out.returncode == 0
    assert out.stdout.split() == ["run", "build_runner", "build"]


def test_no_slang_in_package_config_leaves_dart_run_slang_to_pub(tmp_path, monkeypatch):
    """No slang in any project's package_config — no interception, the wrapper is as it was."""
    wt, slang = _slang_setup(tmp_path, monkeypatch, has_slang=False)
    tmp = tmp_path / "tmp"
    flutter_sdk.flutter_env(tmp_path / "repo", wt, tmp, os.environ["PATH"])
    out = subprocess.run([str(tmp / "flutter-bin" / "dart"), "run", "slang"],
                         cwd=wt / "mobile", capture_output=True, text=True)

    assert slang is None
    assert out.returncode == 0
    assert out.stdout.split() == ["run", "slang"]


def test_slang_script_reads_a_relative_root_uri_and_skips_broken_configs(tmp_path):
    """_slang_script directly: a broken config is skipped, a relative rootUri is resolved from
    that file's .dart_tool dir, and the first project with a real bin/slang.dart wins."""
    repo = tmp_path / "repo"
    (repo / "a" / ".dart_tool").mkdir(parents=True)
    (repo / "a" / ".dart_tool" / "package_config.json").write_text("{ not json")
    (repo / "b" / ".dart_tool").mkdir(parents=True)
    (repo / "b" / ".dart_tool" / "package_config.json").write_text(json.dumps(
        {"packages": [{"name": "slang", "rootUri": "../../pkgs/slang", "packageUri": "lib/"}]}))
    script = repo / "pkgs" / "slang" / "bin" / "slang.dart"
    script.parent.mkdir(parents=True)
    script.write_text("// fake slang\n")

    assert flutter_sdk._slang_script(repo, ["a", "b"]) == script.resolve()


@pytest.mark.parametrize("config_text", [
    "[]",
    '{"packages": [1]}',
    '{"packages": [{"name": "slang", "rootUri": 42}]}',
], ids=["top_level_list", "package_not_an_object", "root_uri_not_a_string"])
def test_slang_script_treats_valid_json_of_the_wrong_shape_as_no_slang(tmp_path, config_text):
    """Valid JSON of an unexpected shape is a project without slang, not an exception out of flutter_env."""
    repo = tmp_path / "repo"
    (repo / "app" / ".dart_tool").mkdir(parents=True)
    (repo / "app" / ".dart_tool" / "package_config.json").write_text(config_text)

    assert flutter_sdk._slang_script(repo, ["app"]) is None
