import stat

import pytest

from conftest import git
from localai import gitops
from localai.errors import DelegateError


def _hook_script(path, marker):
    path.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return path


def test_repo_root_and_errors(repo, tmp_path):
    (repo / "docs" / "sub").mkdir()

    assert gitops.repo_root(repo / "docs" / "sub") == repo
    with pytest.raises(DelegateError, match="git"):
        gitops.repo_root(tmp_path)


def test_worktree_add_creates_branch_at_base(repo, tmp_path):
    base = gitops.rev_parse(repo)
    wt = tmp_path / "wt"

    gitops.worktree_add(repo, wt, "local-ai/x", base)

    assert (wt / "calc.py").is_file()
    assert gitops.current_branch(wt) == "local-ai/x"
    assert gitops.rev_parse(wt) == base
    assert gitops.common_dir(wt) == (repo / ".git").resolve()


def test_commit_uses_local_ai_identity_and_skips_repo_hooks(repo, tmp_path):
    marker = tmp_path / "hook-ran"
    _hook_script(repo / ".git" / "hooks" / "pre-commit", marker)
    (repo / "calc.py").write_text("x = 1\n")
    (repo / "new.py").write_text("y = 2\n")

    sha = gitops.commit_paths(repo, ("calc.py", "new.py"), "local-ai test")

    assert sha == gitops.rev_parse(repo)
    assert git(repo, "log", "-1", "--format=%an <%ae>").strip() == "local-ai <local-ai@localhost>"
    assert not marker.exists()
    assert gitops.changed_files(repo, f"{sha}~1", sha) == ("calc.py", "new.py")


def test_commit_without_staged_changes_returns_none(repo):
    assert gitops.commit_paths(repo, ("calc.py",), "nothing") is None


def test_commit_records_deletions(repo):
    (repo / "README.md").unlink()

    sha = gitops.commit_paths(repo, ("README.md",), "rm")

    assert "README.md" in gitops.changed_files(repo, f"{sha}~1", sha)


def test_fsmonitor_from_repo_config_is_never_executed(repo, tmp_path):
    """Regression (security HIGH 3): core.fsmonitor in .git/config ran during our git status."""
    marker = tmp_path / "fsmonitor-ran"
    script = _hook_script(tmp_path / "fsmon.sh", marker)
    git(repo, "config", "core.fsmonitor", str(script))
    (repo / "calc.py").write_text("changed\n")

    assert gitops.status_entries(repo)
    assert not marker.exists()


def test_diff_ignores_external_diff_drivers(repo, tmp_path):
    marker = tmp_path / "extdiff-ran"
    script = _hook_script(tmp_path / "ext.sh", marker)
    git(repo, "config", "diff.external", str(script))
    base = gitops.rev_parse(repo)
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n")
    head = gitops.commit_paths(repo, ("calc.py",), "c")

    text = gitops.diff(repo, base, head, limit=10_000)

    assert "+    return a + b" in text
    assert not marker.exists()
    assert "calc.py" in gitops.diffstat(repo, base, head)


def test_diff_is_truncated_to_limit(repo):
    base = gitops.rev_parse(repo)
    (repo / "calc.py").write_text("x = 1\n" * 2000)
    head = gitops.commit_paths(repo, ("calc.py",), "big")

    text = gitops.diff(repo, base, head, limit=300)

    assert len(text) < 400 and text.endswith("(дифф обрезан)")


def test_status_entries_lists_untracked_and_ignored(repo):
    (repo / "calc.py").write_text("changed\n")
    (repo / "pkg").mkdir()
    (repo / "pkg" / "n.py").write_text("N = 1\n")
    (repo / "secret.txt").write_text("ignored\n")

    assert set(gitops.status_entries(repo)) == {"calc.py", "pkg/n.py", "secret.txt"}


def test_gitfile_tampering_is_detected(repo, tmp_path):
    wt = tmp_path / "wt"
    gitops.worktree_add(repo, wt, "local-ai/y", gitops.rev_parse(repo))
    original = gitops.read_gitfile(wt)

    gitops.verify_gitfile(wt, original)
    (wt / ".git").write_text(f"gitdir: {tmp_path}/evil\n")

    with pytest.raises(DelegateError, match=".git"):
        gitops.verify_gitfile(wt, original)


def test_worktree_remove_and_branch_delete_tolerate_missing(repo, tmp_path):
    wt = tmp_path / "wt"
    gitops.worktree_add(repo, wt, "local-ai/z", gitops.rev_parse(repo))

    gitops.worktree_remove(repo, wt)
    gitops.branch_delete(repo, "local-ai/z")
    gitops.worktree_remove(repo, wt)
    gitops.branch_delete(repo, "local-ai/z")

    assert not wt.exists()
    assert "local-ai/z" not in git(repo, "branch", "--list")


def test_cloud_flag_round_trip(repo):
    assert gitops.cloud_enabled(repo) is False

    gitops.set_cloud(repo, True)
    assert gitops.cloud_enabled(repo) is True
    assert git(repo, "config", "--local", "--get", "local-ai.cloud").strip() == "true"

    gitops.set_cloud(repo, False)
    assert gitops.cloud_enabled(repo) is False


def _branch_with_change(repo, tmp_path, name, body):
    wt = tmp_path / name
    gitops.worktree_add(repo, wt, f"local-ai/{name}", gitops.rev_parse(repo))
    (wt / "calc.py").write_text(body)
    gitops.commit_paths(wt, ("calc.py",), name)
    return f"local-ai/{name}"


def test_merge_squash_and_conflict(repo, tmp_path):
    first = _branch_with_change(repo, tmp_path, "one", "A = 1\n")
    second = _branch_with_change(repo, tmp_path, "two", "A = 2\n")

    sha = gitops.merge_into_current(repo, first, squash=True, message="merge one")
    assert (repo / "calc.py").read_text() == "A = 1\n"
    assert gitops.rev_parse(repo) == sha

    with pytest.raises(DelegateError, match="конфликт"):
        gitops.merge_into_current(repo, second, squash=False, message="merge two")
    assert (repo / "calc.py").read_text() == "A = 1\n"
    assert not gitops.has_tracked_changes(repo)


def test_is_ancestor(repo, tmp_path):
    branch = _branch_with_change(repo, tmp_path, "three", "A = 3\n")

    assert gitops.is_ancestor(repo, "main", branch)
    assert not gitops.is_ancestor(repo, branch, "main")



def test_repo_artifacts_from_git_config(repo):
    assert gitops.repo_artifacts(repo) == ()

    git(repo, "config", "--local", "--add", "local-ai.artifact", ".venv")
    git(repo, "config", "--local", "--add", "local-ai.artifact", "uv.lock")

    assert gitops.repo_artifacts(repo) == (".venv", "uv.lock")


def test_squash_rejected_by_user_hook_leaves_nothing_staged(repo, tmp_path):
    """Regression (review M4)."""
    branch = _branch_with_change(repo, tmp_path, "hooked", "A = 9\n")
    _hook_script(repo / ".git" / "hooks" / "pre-commit", tmp_path / "ran")

    with pytest.raises(gitops.MergeConflict, match="отклонён"):
        gitops.merge_into_current(repo, branch, squash=True, message="m")

    assert not gitops.has_tracked_changes(repo)
    assert (tmp_path / "ran").exists()
