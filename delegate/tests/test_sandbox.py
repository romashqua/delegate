import json
import os
import sys
from pathlib import Path

import pytest

from localai import sandbox
from localai.sandbox import SandboxSpec, run_tests, sandbox_kind

darwin_only = pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt is macOS-only")


@pytest.fixture
def box(tmp_path):
    wt = tmp_path / "wt"
    git_dir = tmp_path / "maingit"
    tmp = tmp_path / "runtmp"
    for path in (wt, git_dir, tmp):
        path.mkdir()
    (wt / ".git").write_text(f"gitdir: {git_dir}/worktrees/x\n")
    return wt, git_dir, tmp


def _run(box, cmd, timeout=30, repo=None, ports=()):
    wt, git_dir, tmp = box
    test_box = SandboxSpec(wt, git_dir, tmp, repo or wt.parent / "repo", tuple(ports))
    return run_tests(cmd, test_box, timeout, wt.parent / "logs" / "tests.log")


def _py(code):
    return f"{sys.executable} -c {json.dumps(code)}"


def test_sandbox_kind_prefers_srt(tmp_path, monkeypatch):
    (tmp_path / "srt").write_text("#!/bin/sh\n")
    (tmp_path / "srt").chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))

    assert sandbox_kind() == "srt"


@darwin_only
def test_sandbox_kind_falls_back_to_seatbelt(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")

    assert sandbox_kind() == "seatbelt"


def test_no_sandbox_means_tests_do_not_run(box, monkeypatch):
    monkeypatch.setattr(sandbox, "sandbox_kind", lambda: None)

    outcome = _run(box, "true")

    assert outcome.passed is None and "песочниц" in outcome.error


@darwin_only
def test_passing_and_failing_commands(box):
    assert _run(box, "true").passed is True
    failed = _run(box, "echo boom; exit 3")
    assert (failed.passed, failed.exit_code) == (False, 3)
    assert "boom" in failed.tail


@darwin_only
def test_writes_only_inside_worktree_and_tmp(box, home):
    wt, git_dir, tmp = box
    outcome = _run(box, f"touch {wt}/ok {tmp}/ok2 && touch {home}/escape")

    assert outcome.passed is False
    assert (wt / "ok").exists() and (tmp / "ok2").exists()
    assert not (home / "escape").exists()


@darwin_only
def test_main_git_dir_and_gitfile_are_read_only(box):
    wt, git_dir, _ = box
    before = (wt / ".git").read_text()

    outcome = _run(box, f"touch {git_dir}/hooks-x; echo evil > {wt}/.git")

    assert not (git_dir / "hooks-x").exists()
    assert (wt / ".git").read_text() == before
    assert outcome.passed is False


@darwin_only
def test_secrets_in_home_are_unreadable(box, home):
    (home / ".ssh").mkdir()
    (home / ".ssh" / "id_ed25519").write_text("PRIVATE")
    (home / ".config" / "local-ai").mkdir(parents=True)
    (home / ".config" / "local-ai" / "api_key").write_text("KEY")

    outcome = _run(box, f"cat {home}/.ssh/id_ed25519 || cat {home}/.config/local-ai/api_key")

    assert outcome.passed is False
    assert "PRIVATE" not in outcome.tail and "KEY" not in outcome.tail


@darwin_only
def test_network_only_to_localhost(box, fake_backend):
    server = fake_backend()
    local = _py(f"import urllib.request; urllib.request.urlopen('{server.url}/health', timeout=5)")
    remote = _py("import socket; s = socket.socket(); s.settimeout(3); s.connect(('192.0.2.1', 80))")

    assert _run(box, local).passed is True
    outcome = _run(box, remote)
    assert outcome.passed is False and "not permitted" in outcome.tail


@darwin_only
def test_environment_is_allowlisted(box, monkeypatch):
    monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-secret")

    outcome = _run(box, "env")

    assert "gh-secret" not in outcome.tail and "sk-secret" not in outcome.tail


@darwin_only
def test_tmpdir_points_to_run_tmp(box):
    _, _, tmp = box

    outcome = _run(box, 'test "$TMPDIR" = "' + str(tmp) + '"')

    assert outcome.passed is True


@darwin_only
def test_timeout_fails_tests(box):
    outcome = _run(box, "sleep 30", timeout=1)

    assert outcome.passed is False and outcome.exit_code is None


def test_srt_is_invoked_with_generated_settings(box, tmp_path, monkeypatch):
    bin_dir = tmp_path / "srtbin"
    bin_dir.mkdir()
    record = tmp_path / "srt-call.json"
    script = bin_dir / "srt"
    script.write_text(
        f"#!{sys.executable}\nimport json, sys\nargs = sys.argv[1:]\n"
        f"settings = json.load(open(args[args.index('--settings') + 1]))\n"
        f"json.dump({{'args': args, 'settings': settings}}, open({str(record)!r}, 'w'))\n"
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    wt, git_dir, tmp = box

    outcome = _run(box, "pytest -q")

    call = json.loads(record.read_text())
    assert outcome.passed is True
    assert call["args"][-1] == "pytest -q"
    fs, net = call["settings"]["filesystem"], call["settings"]["network"]
    assert set(fs["allowWrite"]) == {str(wt), str(tmp)}
    assert str(git_dir) in fs["denyWrite"] and str(wt / ".git") in fs["denyWrite"]
    assert any(path.endswith("/.ssh") for path in fs["denyRead"])
    assert net["allowedDomains"] == ["localhost", "127.0.0.1"]


def test_test_command_starting_with_dash_is_refused(box):
    outcome = _run(box, "--version")

    assert outcome.passed is None and outcome.error


def test_seatbelt_profile_escapes_paths(tmp_path):
    odd = tmp_path / 'we"ird'
    real = str(Path(os.path.realpath(odd))).replace('"', '\\"')

    profile = sandbox.seatbelt_profile(SandboxSpec(tmp_path, tmp_path, tmp_path, odd))

    assert f'(subpath "{real}/.venv")' in profile


@darwin_only
def test_unix_sockets_work_only_under_tmp(box):
    _, _, tmp = box
    code = (
        "import os, socket; os.chdir('" + str(tmp) + "'); s = socket.socket(socket.AF_UNIX); s.bind('t.sock');"
        "s.listen(1); c = socket.socket(socket.AF_UNIX); c.connect('t.sock')"
    )
    blocked = "import socket; socket.socket(socket.AF_UNIX).connect('/var/run/mDNSResponder')"

    assert _run(box, _py(code)).passed is True
    assert _run(box, _py(blocked)).passed is False



@darwin_only
def test_tests_can_read_back_their_tmp_files_in_the_real_layout(tmp_path):
    """Regression (review H1): TMP under runs/ was write-only because runs/ is read-denied."""
    from localai.paths import runs_dir, tmp_dir

    wt, git_dir = tmp_path / "wt", tmp_path / "maingit"
    wt.mkdir()
    git_dir.mkdir()
    (wt / ".git").write_text("gitdir: x\n")
    code = "import tempfile, os; f = tempfile.NamedTemporaryFile('w', delete=False); f.write('x'); f.close(); print(open(f.name).read())"
    for tmp in (tmp_dir("20261002-120000-abcdef"), runs_dir() / "20261002-120000-abcdef" / "tmp"):
        outcome = run_tests(_py(code), SandboxSpec(wt, git_dir, tmp, tmp_path), 30, tmp_path / "logs" / "t.log")
        assert outcome.passed is True, outcome.tail


@darwin_only
def test_tool_caches_point_into_tmp(box):
    _, _, tmp = box

    outcome = _run(box, 'test "$UV_CACHE_DIR" = "' + str(tmp) + '/cache/uv" && test "$CARGO_TARGET_DIR" = "' + str(tmp) + '/cargo-target"')

    assert outcome.passed is True



@darwin_only
def test_home_reads_are_least_privilege(box, home):
    """Security review M2: other projects and dotfiles in HOME are unreadable, toolchains are not."""
    (home / "other-project").mkdir()
    (home / "other-project" / ".env").write_text("OTHER_SECRET")
    (home / ".pgpass").write_text("PGPASS")
    (home / ".pyenv").mkdir()
    (home / ".pyenv" / "version").write_text("TOOLCHAIN")
    repo = home / "proj"
    (repo / ".venv").mkdir(parents=True)
    (repo / ".venv" / "pyvenv.cfg").write_text("VENV")
    (repo / ".env").write_text("REPO_SECRET")

    allowed = _run(box, f"cat {home}/.pyenv/version {repo}/.venv/pyvenv.cfg", repo=repo)
    denied = [_run(box, f"cat {path}", repo=repo) for path in
              (home / "other-project" / ".env", home / ".pgpass", repo / ".env")]

    assert allowed.passed is True and "TOOLCHAIN" in allowed.tail and "VENV" in allowed.tail
    for outcome in denied:
        assert outcome.passed is False and "SECRET" not in outcome.tail and "PGPASS" not in outcome.tail


@darwin_only
def test_cluster_ports_are_unreachable_from_tests(box, fake_backend):
    """Security review M3: a test must not reach the LiteLLM gateway or llama-server."""
    gateway, other = fake_backend(), fake_backend()
    probe = "import urllib.request; urllib.request.urlopen('{}/health', timeout=5)"

    blocked = _run(box, _py(probe.format(gateway.url)), ports=[gateway.server_address[1]])
    allowed = _run(box, _py(probe.format(other.url)), ports=[gateway.server_address[1]])

    assert blocked.passed is False and allowed.passed is True
    assert gateway.requests == []


def test_local_ports_lists_only_this_machine():
    from localai.config import Backend
    from localai.sandbox_policy import local_ports

    backends = [Backend("mac", "http://100.64.0.1:8080", "m", Path("/k"), False, "/health"),
                Backend("nvidia", "http://127.0.0.1:4000", "g", Path("/k"), True, "/health/liveliness"),
                Backend("lenovo", "http://localhost:8081", "l", Path("/k"), False, "/health")]

    assert local_ports(backends) == (4000, 8081, 8765)  # 8765: delegate ui


@darwin_only
def test_tests_can_cd_into_subdirectories_of_a_worktree_under_home(tmp_path):
    """Regression: `cd delegate && pytest` failed with 'Not a directory' because the shell could not
    stat the denied ancestors ($HOME, .local, ..., worktrees) of the run worktree."""
    from localai.paths import tmp_dir, worktrees_dir

    wt, git_dir = worktrees_dir() / "20261002-120000-abcdef", tmp_path / "maingit"
    (wt / "pkg").mkdir(parents=True)
    git_dir.mkdir()
    (wt / ".git").write_text("gitdir: x\n")
    (worktrees_dir() / "20261002-120000-bbbbbb").mkdir()
    spec = SandboxSpec(wt, git_dir, tmp_dir("20261002-120000-abcdef"), tmp_path)

    entered = run_tests("cd pkg && pwd", spec, 30, tmp_path / "logs" / "cd.log")
    listing = run_tests(f"ls {Path.home()} || ls {worktrees_dir()}", spec, 30, tmp_path / "logs" / "ls.log")

    assert entered.passed is True, entered.tail
    assert listing.passed is False, listing.tail  # ancestors are stat-able, not listable


@darwin_only
def test_tests_can_resolve_tools_installed_under_readable_home_dirs(tmp_path):
    """Regression (04 dec): `~/.local/bin/pytest` from `uv tool` failed with 'realpath: .../uv/tools/pytest/bin/:
    Operation not permitted' — .local/share/uv was readable, but its denied ancestors (.local, .local/share)
    could not be stat'ed, so the path never resolved."""
    from localai.paths import tmp_dir, worktrees_dir

    wt, git_dir = worktrees_dir() / "20261204-120000-abcdef", tmp_path / "maingit"
    wt.mkdir(parents=True)
    git_dir.mkdir()
    (wt / ".git").write_text("gitdir: x\n")
    tool_bin = Path.home() / ".local/share/uv/tools/fake/bin"
    tool_bin.mkdir(parents=True)
    spec = SandboxSpec(wt, git_dir, tmp_dir("20261204-120000-abcdef"), tmp_path)

    resolved = run_tests(f"cd {tool_bin} && pwd -P", spec, 30, tmp_path / "logs" / "tool.log")
    listing = run_tests(f"ls {Path.home() / '.local'}", spec, 30, tmp_path / "logs" / "ls.log")

    assert resolved.passed is True, resolved.tail
    assert listing.passed is False, listing.tail  # ancestors are stat-able, not listable


def test_readable_path_ancestors_never_reach_into_secret_dirs(tmp_path):
    """Security review L1: a repo under a secret dir (~/.claude/p) must not make that dir stat-able
    through the ancestors of its .venv/node_modules."""
    from localai.sandbox import seatbelt_profile

    repo = Path.home() / ".claude" / "p"
    spec = SandboxSpec(tmp_path / "wt", tmp_path / "git", tmp_path / "tmp", repo)

    profile = seatbelt_profile(spec)

    secret = str(Path(os.path.realpath(Path.home() / ".claude")))
    metadata = next(line for line in profile.splitlines() if "file-read-metadata" in line)
    assert f'(literal "{secret}")' not in metadata
    assert f'(literal "{secret}/p")' not in metadata
