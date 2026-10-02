import json
import os
import stat
from pathlib import Path

from localai.claude_settings import architect_settings, ask_settings, worker_settings, write_settings
from localai.scope_rules import Scope


def _real(path):
    return Path(os.path.realpath(path))


def test_worker_settings_enable_strict_sandbox(tmp_path):
    wt, git_dir = tmp_path / "wt", tmp_path / "repo" / ".git"

    settings = worker_settings(wt, git_dir, Scope(("src/", "calc.py"), ("docs/design.md",)), tmp_path / "tmp",
                               tmp_path / "repo")

    box = settings["sandbox"]
    assert box["filesystem"]["allowWrite"] == [str(_real(tmp_path / "tmp"))]
    assert str(_real(tmp_path / "tmp")) in box["filesystem"]["allowRead"]
    assert box["enabled"] and box["failIfUnavailable"] and box["autoAllowBashIfSandboxed"]
    assert box["allowUnsandboxedCommands"] is False
    assert box["network"] == {"allowedDomains": [], "strictAllowlist": True}
    assert {"name": "ANTHROPIC_AUTH_TOKEN", "mode": "deny"} in box["credentials"]["envVars"]
    assert str(_real(git_dir)) in box["filesystem"]["denyWrite"]
    assert f"{_real(wt)}/.git" in box["filesystem"]["denyWrite"]
    assert any(p.endswith("/.ssh") for p in box["filesystem"]["denyRead"])
    assert str(tmp_path / "repo" / ".venv") in box["filesystem"]["allowRead"]
    assert any(p.endswith("/.pyenv") for p in box["filesystem"]["allowRead"])
    assert settings["disableAllHooks"] is True


def test_worker_may_edit_only_scope_and_never_read_files(tmp_path):
    wt = _real(tmp_path)
    settings = worker_settings(tmp_path, tmp_path / ".git", Scope(("src/", "calc.py"), ("docs/design.md",)),
                               tmp_path / "t", tmp_path / "repo")
    perms = settings["permissions"]

    assert perms["defaultMode"] == "dontAsk"
    assert f"Edit(/{wt}/src/**)" in perms["allow"] and f"Edit(/{wt}/calc.py)" in perms["allow"]
    assert not any(rule == "Edit" or rule.startswith("Bash") for rule in perms["allow"])
    assert f"Edit(/{wt}/docs/design.md)" in perms["deny"]
    assert perms["blockReadsOutsideWorkingDirectories"] is True
    assert perms["disableBypassPermissionsMode"] == "disable"


def test_ask_settings_are_read_only():
    perms = ask_settings()["permissions"]

    assert perms["allow"] == ["Read", "Glob", "Grep"]
    assert not any("Edit" in rule for rule in perms["allow"])


def test_architect_settings_without_and_with_edit_scope(tmp_path):
    read_only = architect_settings(tmp_path, None)
    arbiter = architect_settings(tmp_path, Scope(("calc.py",), ()))

    assert read_only["permissions"]["allow"] == ["Read", "Glob", "Grep"]
    assert f"Edit(/{_real(tmp_path)}/calc.py)" in arbiter["permissions"]["allow"]
    assert arbiter["disableAllHooks"] is True and "sandbox" not in arbiter


def test_write_settings_is_private_json(tmp_path):
    path = tmp_path / "cfg" / "settings.json"

    write_settings(path, {"a": 1})

    assert json.loads(path.read_text()) == {"a": 1}
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
