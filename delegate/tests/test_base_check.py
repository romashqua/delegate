import subprocess
import sys

import pytest

from conftest import GOOD_BODY, TEST_CMD, git
from localai.base_check import check_base
from localai.batch import Step

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")


def make_step(**overrides):
    fields = dict(id="A", spec="/s.md", scope=("calc.py",), read=(), test=TEST_CMD, size="small", worker="auto",
                  reviewer="auto", fix_rounds=1, questions="claude", arbiter="claude", scout="auto", timeout=60,
                  base=None, base_red_ok=False)
    return Step(**{**fields, **overrides})


def worktrees(repo):
    return [line for line in git(repo, "worktree", "list", "--porcelain").splitlines() if line.startswith("worktree ")]


def test_red_test_on_head_is_reported_and_the_worktree_is_removed(repo):
    error = check_base(make_step(), None, repo, ())

    assert error is not None and error.startswith("test красный на базе до шага")
    assert len(worktrees(repo)) == 1


def test_green_test_on_head_passes(repo):
    (repo / "calc.py").write_text(GOOD_BODY)
    git(repo, "commit", "-qam", "implement")

    assert check_base(make_step(), None, repo, ()) is None
    assert len(worktrees(repo)) == 1


def test_base_branch_is_tested_not_head(repo):
    git(repo, "branch", "red-base")
    (repo / "calc.py").write_text(GOOD_BODY)
    git(repo, "commit", "-qam", "implement")

    assert check_base(make_step(), "red-base", repo, ()).startswith("test красный на базе до шага")
    assert check_base(make_step(), "main", repo, ()) is None


def test_uncommitted_edits_of_the_main_tree_do_not_count(repo):
    (repo / "calc.py").write_text(GOOD_BODY)  # not committed: the step starts from the commit

    assert check_base(make_step(), None, repo, ()) is not None


def test_base_red_ok_skips_the_check(repo):
    assert check_base(make_step(base_red_ok=True), None, repo, ()) is None
    assert len(worktrees(repo)) == 1


def test_step_without_test_has_nothing_to_check(repo):
    assert check_base(make_step(test=None), None, repo, ()) is None


def test_test_longer_than_the_step_timeout_fails_the_step(repo):
    error = check_base(make_step(test=f'{sys.executable} -c "import time; time.sleep(30)"', timeout=1), None, repo, ())

    assert error is not None and "не уложился" in error and "1 с" in error
    assert len(worktrees(repo)) == 1


def test_unknown_base_is_an_error_not_a_pass(repo):
    from localai.errors import DelegateError

    with pytest.raises(DelegateError):
        check_base(make_step(), "no-such-branch", repo, ())
    assert len(worktrees(repo)) == 1
