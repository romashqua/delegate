"""--read files may live only in the base branch (the step's worktree keeps the base's version)."""
import os

import pytest

from conftest import git
from localai import gitops
from localai.errors import DelegateError
from localai.scope_rules import build_scope


def _branch_b(repo):
    """Branch b with a file and a directory that do not exist on main."""
    git(repo, "checkout", "-q", "-b", "b")
    (repo / "notes").mkdir()
    (repo / "notes" / "only_b.md").write_text("only in b\n")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "add notes/")
    git(repo, "checkout", "-q", "main")


def test_read_file_only_in_base_is_accepted(repo):
    _branch_b(repo)

    scope = build_scope(repo, repo, ["calc.py"], ["notes/only_b.md"], base="b")

    assert scope.read == ("notes/only_b.md",)

    with pytest.raises(DelegateError, match="нет файла в репозитории"):
        build_scope(repo, repo, ["calc.py"], ["notes/only_b.md"])


def test_read_file_missing_everywhere_names_the_base(repo):
    _branch_b(repo)

    with pytest.raises(DelegateError, match="нет файла ни в репозитории, ни в b"):
        build_scope(repo, repo, ["calc.py"], ["missing.md"], base="b")


def test_show_file_returns_bytes_none_for_missing_and_dir(repo):
    _branch_b(repo)

    assert gitops.show_file(repo, "b", "notes/only_b.md") == b"only in b\n"
    assert gitops.show_file(repo, "main", "calc.py") == (repo / "calc.py").read_bytes()
    assert gitops.show_file(repo, "b", "missing.md") is None
    assert gitops.show_file(repo, "main", "docs") is None  # каталог — не файл
    assert gitops.show_file(repo, "b", "notes") is None


@pytest.mark.parametrize("rev, rel", [("main", "-evil"), ("-evil", "calc.py")])
def test_show_file_rejects_leading_dash(repo, rev, rel):
    with pytest.raises(DelegateError, match="-'"):
        gitops.show_file(repo, rev, rel)


def test_read_file_in_main_tree_is_still_checked_first(repo):
    _branch_b(repo)
    (repo / "calc.py").write_text("changed\n")  # dirty main tree: the base version is not consulted

    assert build_scope(repo, repo, ["docs/"], ["calc.py"], base="b").read == ("calc.py",)


def test_symlink_in_main_tree_still_rejected_with_base(repo):
    _branch_b(repo)
    os.symlink("README.md", repo / "link.md")

    with pytest.raises(DelegateError, match="симлинк"):
        build_scope(repo, repo, ["calc.py"], ["link.md"], base="b")
