import os

from conftest import git
from localai import gitops
from localai.scope import check_scope, copy_read_files, marker, snapshot
from localai.scope_rules import Scope

SCOPE = Scope(("calc.py", "src/"), ("docs/design.md",))


def _check(repo, baseline=None, read_hashes=None):
    hashes = read_hashes if read_hashes is not None else {"docs/design.md": marker(repo / "docs" / "design.md")}
    return check_scope(SCOPE, repo, baseline or {}, hashes)


def test_marker_kinds(repo, tmp_path):
    os.symlink("calc.py", repo / "link")

    assert marker(repo / "calc.py").startswith("sha256:")
    assert marker(repo / "link") == "link:calc.py"
    assert marker(repo / "docs") == "dir"
    assert marker(repo / "absent") == "missing"


def test_in_scope_change_is_listed_for_commit(repo):
    (repo / "calc.py").write_text("x = 1\n")
    (repo / "src").mkdir()
    (repo / "src" / "new.py").write_text("y = 2\n")

    result, _ = _check(repo)

    assert result.changed == ("calc.py", "src/new.py")
    assert result.violations == ()


def test_out_of_scope_change_is_a_violation(repo):
    (repo / "README.md").write_text("clobbered\n")

    result, _ = _check(repo)

    assert result.violations == ("README.md: вне --scope",)


def test_write_into_gitignored_file_outside_scope_is_caught(repo):
    """Regression (security HIGH 3): git status without --ignored missed gitignored writes."""
    (repo / "secret.txt").write_text("exfil\n")

    result, _ = _check(repo)

    assert result.violations == ("secret.txt: вне --scope",)


def test_gitignored_file_inside_scope_is_not_committed(repo):
    (repo / "src").mkdir()
    (repo / "src" / "debug.log").write_text("noise\n")

    result, _ = _check(repo)

    assert result.changed == ()
    assert result.ignored == ("src/debug.log",)


def test_exact_artifacts_are_ignored_but_lookalikes_are_not(repo):
    (repo / "src" / "__pycache__").mkdir(parents=True)
    (repo / "src" / "__pycache__" / "m.pyc").write_bytes(b"\0")
    (repo / ".coverage").write_text("x")
    (repo / ".coveragerc").write_text("[run]\n")

    result, _ = _check(repo)

    assert result.violations == (".coveragerc: вне --scope",)


def test_new_symlink_is_a_violation_even_inside_scope(repo):
    (repo / "src").mkdir()
    os.symlink("/etc/passwd", repo / "src" / "p.py")

    result, _ = _check(repo)

    assert result.violations == ("src/p.py: симлинк",)
    assert result.changed == ()


def test_read_file_change_is_a_violation(repo):
    hashes = {"docs/design.md": marker(repo / "docs" / "design.md")}
    (repo / "docs" / "design.md").write_text("rewritten\n")

    result, _ = _check(repo, read_hashes=hashes)

    assert result.violations == ("docs/design.md: файл из --read изменён",)


def test_forbidden_file_inside_scope_dir_is_a_violation(repo):
    (repo / "src").mkdir()
    (repo / "src" / ".env").write_text("TOKEN=x\n")

    result, _ = _check(repo)

    assert result.violations == ("src/.env: запрещённый путь",)


def test_unchanged_baseline_dirt_is_not_attributed_to_worker(repo):
    (repo / "README.md").write_text("user edit\n")
    _, baseline = _check(repo)

    result, _ = _check(repo, baseline=baseline)
    (repo / "README.md").write_text("worker edit\n")
    later, _ = _check(repo, baseline=baseline)

    assert result.violations == ()
    assert later.violations == ("README.md: вне --scope",)


def test_tracked_deletion_in_scope_is_committed(repo):
    (repo / "calc.py").unlink()

    result, _ = _check(repo)

    assert result.changed == ("calc.py",)


def test_snapshot_excludes_artifacts(repo):
    (repo / ".pytest_cache").mkdir()
    (repo / ".pytest_cache" / "x").write_text("1")
    (repo / "calc.py").write_text("x = 1\n")

    assert set(snapshot(repo)) == {"calc.py"}


def test_copy_read_files_brings_uncommitted_versions_into_worktree(repo, tmp_path):
    (repo / "docs" / "design.md").write_text("uncommitted design\n")
    (repo / "notes.md").write_text("untracked notes\n")
    wt = tmp_path / "wt"
    gitops.worktree_add(repo, wt, "local-ai/r", gitops.rev_parse(repo))

    hashes = copy_read_files(repo, wt, ("docs/design.md", "notes.md", "README.md"))

    assert (wt / "docs" / "design.md").read_text() == "uncommitted design\n"
    assert (wt / "notes.md").read_text() == "untracked notes\n"
    assert hashes == {p: marker(wt / p) for p in ("docs/design.md", "notes.md", "README.md")}
    assert git(wt, "status", "--porcelain").strip() != ""



def test_vanished_ignored_file_is_not_committed(repo):
    """Regression (review M1): a deleted baseline-only path made `git add` fail and lost the run."""
    (repo / "src").mkdir()
    (repo / "src" / "out.log").write_text("ignored\n")
    _, baseline = _check(repo)
    (repo / "src" / "out.log").unlink()
    (repo / "calc.py").write_text("x = 2\n")

    result, _ = _check(repo, baseline=baseline)

    assert result.changed == ("calc.py",) and result.violations == ()


def test_configured_artifacts_are_skipped(repo):
    (repo / ".venv").mkdir()
    (repo / ".venv" / "pyvenv.cfg").write_text("x")
    scope = Scope(("calc.py",), (), (".venv",))

    result, _ = check_scope(scope, repo, {}, {})

    assert result.violations == ()
