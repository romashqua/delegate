import time
from dataclasses import replace

import pytest

from conftest import git
from localai import gitops
from localai.errors import DelegateError
from localai.housekeeping import clean_done, clean_run, merge_run
from localai.paths import tmp_dir, worktrees_dir
from localai.state import RunRequest, RunState, Target, load_state, run_dir, save_state

RUN = "20261002-120000-abcdef"


def _state(repo, run_id=RUN, phase="done", status="ok", **overrides):
    request = RunRequest(str(repo), "Add things\nmore", ("calc.py",), (), None, "small", "auto", "auto", 1,
                         "session", "session", 60)
    base = gitops.rev_parse(repo)
    state = RunState(
        run_id, request, f"local-ai/{run_id}", str(worktrees_dir() / run_id), base, "main", base, "g",
        Target("mac", "m"), None, (), None, (), (), (), (), phase, status, None, None, time.time(), time.time(),
    )
    return replace(state, **overrides)


def _with_worktree(repo, run_id=RUN, change=True, **overrides):
    wt = worktrees_dir() / run_id
    gitops.worktree_add(repo, wt, f"local-ai/{run_id}", gitops.rev_parse(repo))
    if change:
        (wt / "calc.py").write_text("X = 1\n")
        gitops.commit_paths(wt, ("calc.py",), "change")
    state = _state(repo, run_id, **overrides)
    save_state(state)
    tmp_dir(run_id).mkdir(parents=True)
    return wt


def test_stalled_running_run_can_be_cleaned(repo):
    """Regression (review H2): a run left 'running' by a dead process used to be unremovable."""
    wt = _with_worktree(repo, phase="running", status=None)

    assert clean_run(RUN)["cleaned"] == [RUN]
    assert not wt.exists() and not tmp_dir(RUN).exists()
    assert not gitops.branch_exists(repo, f"local-ai/{RUN}")
    assert load_state(RUN).phase == "cleaned"


@pytest.mark.parametrize("field,value", [("branch", "main"), ("worktree", "/Users")])
def test_tampered_branch_or_worktree_is_refused(repo, field, value):
    save_state(_state(repo, **{field: value}))

    with pytest.raises(DelegateError, match="чужие"):
        clean_run(RUN)
    assert gitops.branch_exists(repo, "main")


def test_clean_done_cleans_merged_and_empty_runs_but_keeps_unmerged(repo):
    _with_worktree(repo, "20261002-120000-aaaaaa")  # unmerged work: kept
    _with_worktree(repo, "20261002-120000-bbbbbb", change=False)  # nothing to lose
    _with_worktree(repo, "20261002-120000-cccccc", merged="deadbeef")  # merged by delegate
    save_state(_state(repo, "20261002-120000-dddddd"))  # branch already gone

    result = clean_done(repo)

    assert sorted(result["cleaned"]) == ["20261002-120000-bbbbbb", "20261002-120000-cccccc", "20261002-120000-dddddd"]
    assert result["kept"] == ["20261002-120000-aaaaaa"]


def test_clean_done_counts_a_branch_merged_by_hand(repo):
    _with_worktree(repo, "20261002-120000-eeeeee")
    git(repo, "merge", "-q", "--no-edit", "local-ai/20261002-120000-eeeeee")

    assert clean_done(repo)["cleaned"] == ["20261002-120000-eeeeee"]


def test_merge_refuses_runs_without_commits_or_in_progress(repo):
    _with_worktree(repo, change=False)
    with pytest.raises(DelegateError, match="нечего"):
        merge_run(RUN, squash=False)

    save_state(_state(repo, phase="question", status="question"))
    with pytest.raises(DelegateError, match="мержить нельзя"):
        merge_run(RUN, squash=False)


def test_merge_records_the_commit(repo):
    _with_worktree(repo)

    result = merge_run(RUN, squash=True)

    assert result["status"] == "ok" and load_state(RUN).merged == result["commit"]
    assert git(repo, "log", "-1", "--format=%s").strip() == f"local-ai {RUN}: Add things"
    assert run_dir(RUN).is_dir()
