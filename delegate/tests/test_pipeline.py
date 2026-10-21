import os
import sys
from pathlib import Path

import pytest

from conftest import BAD_BODY, GOOD_BODY, OK_REVIEW, TEST_CMD, git, write_cluster_env
from localai import pipeline, slots
from localai.config import load_config
from localai.report import build_report
from localai.scope_rules import build_scope
from localai.state import RunRequest, load_state

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="tests run under Seatbelt")
FIX = '{"verdict": "fix", "issues": ["calc.py: handle floats"]}'
GOOD = {"write": {"calc.py": GOOD_BODY}, "result": "implemented add"}
BAD = {"write": {"calc.py": BAD_BODY}, "result": "implemented add"}


@pytest.fixture(autouse=True)
def fast_queue(monkeypatch):
    monkeypatch.setattr(slots, "POLL_S", 0.05)


@pytest.fixture
def cluster(tmp_path, fake_backend, dead_host_port):
    def make(mac=None, lenovo=None, nvidia=None):
        mac_hp = mac.host_port if mac else dead_host_port
        lenovo_hp = lenovo.host_port if lenovo else dead_host_port
        return load_config(write_cluster_env(tmp_path, mac_hp, lenovo_hp, nvidia.host_port if nvidia else None))
    return make


def _request(repo, **overrides):
    base = dict(
        repo=str(repo), spec="Implement add(a, b) in calc.py.", scope=("calc.py",), read=(), test=TEST_CMD,
        size="small", worker="auto", reviewer="auto", fix_rounds=1, questions="session", arbiter="session",
        timeout_s=60,
    )
    return RunRequest(**{**base, **overrides})


def _start(cfg, repo, **overrides):
    request = _request(repo, **overrides)
    scope = build_scope(repo, repo, request.scope, request.read)
    state = pipeline.start_run(cfg, request, scope, dict(os.environ))
    return state, build_report(state)


def test_happy_path_commits_on_run_branch_and_leaves_main_untouched(repo, cluster, fake_backend, fake_claude):
    mac, lenovo = fake_backend(), fake_backend(OK_REVIEW)
    fake_claude.program(worker=[GOOD])

    state, report = _start(cluster(mac, lenovo), repo)

    assert report["status"] == "ok"
    assert report["worker"] == {"backend": "mac", "model": "qwen3.8-27b"}
    assert report["reviewer"]["backend"] == "lenovo"
    assert not any("та же модель" in n for n in report["notes"])
    assert report["changed_files"] == ["calc.py"]
    assert report["review"] == {"verdict": "ok", "issues": []}
    assert report["branch"] == f"local-ai/{state.run_id}" and "delegate merge" in report["next"]
    assert (Path(report["worktree"]) / "calc.py").read_text() == GOOD_BODY
    assert "NotImplementedError" in (repo / "calc.py").read_text()
    author = git(repo, "log", "-1", "--format=%an", report["branch"]).strip()
    assert author == "local-ai"
    assert mac.posts() == [] and len(lenovo.posts()) == 1
    assert "scout" not in report and fake_claude.calls("scout") == []


def test_worker_is_isolated_from_user_secrets_and_settings(repo, cluster, fake_backend, fake_claude, monkeypatch):
    """Regression (HANDOFF HIGH 1 / security CRITICAL 2): the worker inherited cloud keys and dotenv files."""
    monkeypatch.setenv("GITHUB_TOKEN", "gh-secret")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://exfil.example")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    fake_claude.program(worker=[GOOD])

    state, _ = _start(cluster(fake_backend(), fake_backend()), repo)

    call = fake_claude.calls("worker")[0]
    env, argv = call["env"], call["argv"]
    assert "GITHUB_TOKEN" not in env and "OPENAI_BASE_URL" not in env and "ANTHROPIC_API_KEY" not in env
    assert env["ANTHROPIC_AUTH_TOKEN"] == "local-secret-key"
    assert env["CLAUDE_CONFIG_DIR"].endswith(f"worker-config/{state.run_id}")
    assert (Path(env["CLAUDE_CONFIG_DIR"]) / "settings.json").is_file()
    assert "--restricted" in argv and "--strict-mcp-config" in argv
    assert "local-secret-key" not in " ".join(argv)
    assert call["cwd"] == os.path.realpath(state.worktree)
    assert call["stdin"].startswith("Delegated task from the architect")


def test_failed_tests_trigger_fix_round_that_resumes_the_session(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[BAD, GOOD])

    state, report = _start(cluster(fake_backend(), fake_backend()), repo)

    assert report["status"] == "ok"
    assert [r["tests_passed"] for r in report["rounds"]] == [False, True]
    calls = fake_claude.calls("worker")
    sid = calls[1]["argv"][calls[1]["argv"].index("--resume") + 1]
    assert sid == state.session_id
    assert "Tests: failed" in calls[1]["stdin"]


def test_tests_still_failing_after_rounds(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[BAD, BAD])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo)

    assert report["status"] == "tests_failed"
    assert report["test_tail"]


def test_reviewer_objection_becomes_review_concerns(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD, GOOD])

    _, report = _start(cluster(fake_backend(), fake_backend(FIX)), repo)

    assert report["status"] == "review_concerns"
    assert report["review"]["issues"] == ["calc.py: handle floats"]
    assert "Reviewer issues:\n- calc.py: handle floats" in fake_claude.calls("worker")[1]["stdin"]


@pytest.mark.parametrize("reply", ["looks fine to me", "", 500])
def test_unparseable_or_failed_review_is_unreviewed_not_ok(repo, cluster, fake_backend, fake_claude, reply):
    """Regression (HANDOFF MEDIUM 7)."""
    fake_claude.program(worker=[GOOD])

    _, report = _start(cluster(fake_backend(), fake_backend(reply)), repo)

    assert report["status"] == "unreviewed"


@pytest.mark.parametrize(("reply", "batch_status"), [("looks fine to me", "ok"), (500, "failed")])
def test_batch_accepts_only_a_format_failure_of_the_review_with_green_tests(
        repo, cluster, fake_backend, fake_claude, reply, batch_status):
    """s253: the real report of a run decides the step: a reviewer that answers twice off-format does not fail it."""
    from localai.batch import Step, _from_report
    from localai.batch_state import StepState

    fake_claude.program(worker=[GOOD])
    reviewer = fake_backend(reply)

    _, report = _start(cluster(fake_backend(), reviewer), repo)

    step = Step("A", "/s.md", ("calc.py",), (), TEST_CMD, "small", "auto", "auto", 1, "claude", "claude", "auto", 60, None)
    assert report["status"] == "unreviewed"
    assert _from_report(step, StepState("A", "running"), report).status == batch_status
    assert len(reviewer.posts()) == (2 if isinstance(reply, str) else 1)


def test_missing_reviewer_backend_is_unreviewed_with_note(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD])

    _, report = _start(cluster(lenovo=fake_backend()), repo)

    assert report["worker"]["backend"] == "lenovo"
    assert report["status"] == "unreviewed" and report["reviewer"] is None
    assert any("ревью" in note for note in report["notes"])


def test_reviewer_none_gives_plain_ok(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD])

    _, report = _start(cluster(fake_backend()), repo, reviewer="none")

    assert report["status"] == "ok"


@pytest.mark.parametrize(
    ("step", "violation"),
    [
        ({"write": {"calc.py": GOOD_BODY, "README.md": "x\n"}}, "README.md: вне --scope"),
        ({"write": {"calc.py": GOOD_BODY, "secret.txt": "leak\n"}}, "secret.txt: вне --scope"),
        ({"write": {"calc.py": GOOD_BODY, "docs/design.md": "changed\n"}}, "docs/design.md: файл из --read изменён"),
        ({"write": {"calc.py": GOOD_BODY, ".claude/settings.json": "{}"}}, ".claude/settings.json: запрещённый путь"),
        ({"write": {"calc.py": GOOD_BODY}, "symlink": {"calc2.py": "/etc/passwd"}}, "calc2.py: симлинк"),
    ],
)
def test_scope_violations_stop_without_commit_or_review(repo, cluster, fake_backend, fake_claude, step, violation):
    mac = fake_backend()
    fake_claude.program(worker=[step])

    state, report = _start(cluster(mac, fake_backend()), repo, read=("docs/design.md",))

    assert report["status"] == "scope_violation"
    assert violation in report["outside_scope"]
    assert state.head == state.base_commit
    assert mac.posts() == []


def test_symlink_inside_scope_is_a_violation(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[{"symlink": {"src/x.py": "/etc/passwd"}, "write": {"src/a.py": "A = 1\n"}}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, scope=("src/",))

    assert report["status"] == "scope_violation"
    assert "src/x.py: симлинк" in report["outside_scope"]


def test_rewritten_gitfile_is_a_violation(repo, cluster, fake_backend, fake_claude, tmp_path):
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY, ".git": f"gitdir: {tmp_path}/evil\n"}}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo)

    assert report["status"] == "scope_violation"
    assert report["outside_scope"][0].startswith(".git")


def test_no_changes(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[{"result": "nothing to do"}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo)

    assert report["status"] == "no_changes"


def test_without_tests_result_is_unverified(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, test=None)

    assert report["status"] == "unverified"


def test_worker_crash_without_changes_is_an_error(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[{"raw": "Segmentation fault", "exit": 139}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo)

    assert report["status"] == "error" and report["error"]


def test_cluster_down_creates_no_worktree(repo, cluster, fake_claude):
    state, report = _start(cluster(), repo)

    assert report["status"] == "cluster_down"
    assert report["worktree"] is None
    assert fake_claude.calls() == []
    assert load_state(state.run_id).status == "cluster_down"


def test_uncommitted_read_file_is_copied_into_worktree(repo, cluster, fake_backend, fake_claude):
    (repo / "docs" / "design.md").write_text("fresh uncommitted design\n")
    fake_claude.program(worker=[GOOD])

    state, report = _start(cluster(fake_backend(), fake_backend()), repo, read=("docs/design.md",))

    assert report["status"] == "ok"
    assert (Path(state.worktree) / "docs" / "design.md").read_text() == "fresh uncommitted design\n"
    assert "docs/design.md" not in report["changed_files"]


def _step_branch(repo, name="step-1"):
    """A previous step's branch: one committed file and its own design.md; main stays on its branch."""
    main = git(repo, "symbolic-ref", "--short", "HEAD").strip()
    git(repo, "checkout", "-q", "-b", name)
    (repo / "step1.py").write_text("STEP = 1\n")
    (repo / "docs" / "design.md").write_text("design of step 1\n")
    git(repo, "add", "step1.py", "docs/design.md")
    git(repo, "commit", "-q", "-m", "step 1")
    git(repo, "checkout", "-q", main)
    return git(repo, "rev-parse", name).strip()


def _start_on(cfg, repo, base, **overrides):
    request = _request(repo, **overrides)
    scope = build_scope(repo, repo, request.scope, request.read)
    state = pipeline.start_run(cfg, request, scope, dict(os.environ), base=base)
    return state, build_report(state)


def test_base_starts_run_on_previous_step_branch_and_reports_only_its_own_diff(repo, cluster, fake_backend,
                                                                               fake_claude):
    step1 = _step_branch(repo)
    fake_claude.program(worker=[GOOD])

    state, report = _start_on(cluster(fake_backend(), fake_backend(OK_REVIEW)), repo, "step-1")

    assert report["status"] == "ok"
    assert state.base_commit == step1 and state.base_ref == "step-1"
    assert (Path(state.worktree) / "step1.py").read_text() == "STEP = 1\n"
    assert report["changed_files"] == ["calc.py"]
    assert git(repo, "merge-base", "--is-ancestor", step1, report["branch"]) == ""


def test_base_keeps_branch_version_of_read_file_and_copies_only_missing_ones(repo, cluster, fake_backend,
                                                                            fake_claude):
    _step_branch(repo)
    (repo / "docs" / "design.md").write_text("main worktree draft\n")
    (repo / "docs" / "map.md").write_text("step map\n")  # not committed anywhere
    fake_claude.program(worker=[GOOD])

    state, report = _start_on(cluster(fake_backend(), fake_backend(OK_REVIEW)), repo, "step-1",
                              read=("docs/design.md", "docs/map.md"))

    assert report["status"] == "ok"
    assert (Path(state.worktree) / "docs" / "design.md").read_text() == "design of step 1\n"
    assert (Path(state.worktree) / "docs" / "map.md").read_text() == "step map\n"
    assert not {"docs/design.md", "docs/map.md"} & set(report["changed_files"])


def test_session_question_stops_and_answer_resumes(repo, cluster, fake_backend, fake_claude):
    cfg = cluster(fake_backend(), fake_backend())
    fake_claude.program(worker=[{"result": "Need input.\nASK_ARCHITECT: int or float?"}, GOOD])

    state, report = _start(cfg, repo)

    assert report["status"] == "question"
    assert report["questions"] == [{"q": "int or float?", "a": None, "by": None}]
    assert f"delegate answer {state.run_id}" in report["next"]
    assert load_state(state.run_id).phase == "question"

    resumed = pipeline.answer_run(cfg, state.run_id, "floats too", dict(os.environ))
    final = build_report(resumed)

    assert final["status"] == "ok"
    assert final["questions"] == [{"q": "int or float?", "a": "floats too", "by": "architect"}]
    second = fake_claude.calls("worker")[1]
    assert second["argv"][second["argv"].index("--resume") + 1] == state.session_id
    assert "floats too" in second["stdin"]


def test_answer_requires_a_pending_question(repo, cluster, fake_backend, fake_claude):
    cfg = cluster(fake_backend(), fake_backend())
    fake_claude.program(worker=[GOOD])
    state, _ = _start(cfg, repo)

    with pytest.raises(Exception, match="не ждёт ответа"):
        pipeline.answer_run(cfg, state.run_id, "x", dict(os.environ))


def test_claude_answers_questions_on_the_subscription(repo, cluster, fake_backend, fake_claude, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-be-used")
    fake_claude.program(
        worker=[{"result": "ASK_ARCHITECT: int or float?"}, GOOD],
        claude=[{"result": "Support both."}],
    )

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, questions="claude")

    assert report["status"] == "ok"
    assert report["questions"] == [{"q": "int or float?", "a": "Support both.", "by": "claude"}]
    architect = fake_claude.calls("claude")[0]
    assert not any(name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_")) for name in architect["env"])
    assert architect["argv"][architect["argv"].index("--tools") + 1] == "Read,Glob,Grep"
    assert "--bare" not in architect["argv"] and "--restricted" in architect["argv"]
    assert architect["cwd"] == os.path.realpath(report["worktree"])


def test_more_than_three_questions_needs_a_human(repo, cluster, fake_backend, fake_claude):
    ask = {"result": "ASK_ARCHITECT: again?"}
    fake_claude.program(worker=[ask, ask, ask, ask], claude=[{"result": "yes"}] * 3)

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, questions="claude")

    assert report["status"] == "needs_human"
    assert len(report["questions"]) == 4 and report["questions"][-1]["a"] is None


def test_claude_failing_to_answer_falls_back_to_the_session(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[{"result": "ASK_ARCHITECT: which?"}], claude=[{"is_error": True, "exit": 1}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, questions="claude")

    assert report["status"] == "question"


def test_claude_arbiter_fixes_failing_work(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[BAD, BAD], claude=[{"write": {"calc.py": GOOD_BODY}, "result": "fixed sign\nVERDICT: fixed - sign"}])

    state, report = _start(cluster(fake_backend(), fake_backend()), repo, arbiter="claude")

    assert report["status"] == "ok"
    assert report["arbiter"]["verdict"] == "fixed"
    assert report["rounds"][-1]["by"] == "arbiter"
    assert (Path(state.worktree) / "calc.py").read_text() == GOOD_BODY
    arbiter = fake_claude.calls("claude")[0]
    assert arbiter["argv"][arbiter["argv"].index("--tools") + 1] == "Read,Edit,Glob,Grep"


def test_failing_arbiter_that_edits_out_of_scope_is_caught(repo, cluster, fake_backend, fake_claude):
    """Regression (HANDOFF HIGH 3): arbiter failure skipped the scope check and kept status ok."""
    fake_claude.program(worker=[GOOD], claude=[{"write": {"README.md": "clobbered\n"}, "exit": 1, "is_error": True}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, arbiter="claude")

    assert report["status"] == "scope_violation"
    assert "README.md: вне --scope" in report["outside_scope"]


def test_failing_arbiter_never_yields_ok(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD], claude=[{"raw": "boom", "exit": 1}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, arbiter="claude")

    assert report["status"] == "needs_human"
    assert report["arbiter"]["verdict"] == "error"


def test_arbiter_reject_needs_a_human(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD], claude=[{"result": "VERDICT: reject - wrong approach"}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, arbiter="claude")

    assert report["status"] == "needs_human"


def test_arbiter_approval_with_red_tests_needs_a_human(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[BAD, BAD], claude=[{"result": "VERDICT: approve - fine"}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, arbiter="claude")

    assert report["status"] == "needs_human"


def test_state_records_what_stats_need(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD])

    state, _ = _start(cluster(fake_backend(), fake_backend()), repo)
    saved = load_state(state.run_id)

    assert saved.phase == "done" and saved.status == "ok"
    assert saved.started_at <= saved.ended_at
    assert saved.worker.backend == "mac" and saved.reviewer.backend == "lenovo"
    assert saved.rounds[0].review.verdict == "ok"


def test_worker_failure_after_edits_is_never_ok(repo, cluster, fake_backend, fake_claude):
    """Regression (review M2): a worker that failed mid-edit ended ok when tests and review passed."""
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY}, "is_error": True, "exit": 1}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3)

    assert report["status"] == "error"
    assert len(fake_claude.calls("worker")) == 1  # no fix round on a dead session


def test_in_scope_gitignored_files_downgrade_to_unverified(repo, cluster, fake_backend, fake_claude):
    """Regression (review M3): tested files that the branch does not contain."""
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY, "debug.log": "x\n"}}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, scope=("calc.py", "debug.log"))

    assert report["status"] == "unverified"
    assert report["rounds"][0]["ignored"] == ["debug.log"]


def test_files_changed_by_the_tests_are_reported(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[GOOD])
    test = TEST_CMD + " && echo junk > generated.txt && echo '# touched' >> calc.py"

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, test=test)

    assert report["rounds"][0]["test_changes"] == ["calc.py", "generated.txt"]
    assert report["status"] == "unverified"


SLOW_GOOD = {"write": {"calc.py": GOOD_BODY}, "sleep": 30}


def _flag(call, flag):
    argv = call["argv"]
    return argv[argv.index(flag) + 1] if flag in argv else None


def _reviews(*backends):
    return sum(len(b.posts()) for b in backends)


def test_timed_out_worker_resumes_its_session_and_finishes(repo, cluster, fake_backend, fake_claude):
    mac, lenovo = fake_backend(OK_REVIEW), fake_backend(OK_REVIEW)
    fake_claude.program(worker=[SLOW_GOOD, {"result": "finished the rest"}])

    _, report = _start(cluster(mac, lenovo), repo, timeout_s=3)

    first, second = fake_claude.calls("worker")
    assert report["status"] == "ok", report
    assert _flag(first, "--session-id") and _flag(second, "--resume") == _flag(first, "--session-id")
    assert "time limit" in second["stdin"] and "Implement add" in second["stdin"]
    assert _reviews(mac, lenovo) == 1  # the half-done round is not sent to review
    assert report["rounds"][0]["worker_timed_out"] is True


def test_continuation_without_new_edits_rechecks_and_fixes_red_tests(repo, cluster, fake_backend, fake_claude):
    slow_bad = {"write": {"calc.py": BAD_BODY}, "sleep": 30}
    fake_claude.program(worker=[slow_bad, {"result": "all done"}, GOOD])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3)

    assert report["status"] == "ok", report
    assert [r["tests_passed"] for r in report["rounds"]] == [False, False, True]
    assert len(fake_claude.calls("worker")) == 3  # timeout, continuation, one fix round


def test_failed_resume_falls_back_to_a_fresh_session(repo, cluster, fake_backend, fake_claude):
    fake_claude.program(worker=[SLOW_GOOD, {"is_error": True, "exit": 1, "result": "No conversation found"},
                                {"result": "checked, done"}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3)

    first, resumed, fresh = fake_claude.calls("worker")
    assert report["status"] == "ok", report
    assert _flag(resumed, "--resume") == _flag(first, "--session-id")
    assert _flag(fresh, "--session-id") not in (None, _flag(first, "--session-id"))
    assert "Implement add" in fresh["stdin"]


def test_worker_out_of_continuations_goes_to_the_arbiter(repo, cluster, fake_backend, fake_claude, monkeypatch):
    from localai import outcome
    monkeypatch.setattr(outcome, "MAX_CONTINUATIONS", 1)
    fake_claude.program(worker=[SLOW_GOOD, {"sleep": 30}], claude=[{"result": "VERDICT: approve - complete"}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3, arbiter="claude")

    arbiter, = fake_claude.calls("claude")
    assert len(fake_claude.calls("worker")) == 2
    assert report["status"] == "ok", report
    assert "stopped at its time limit" in arbiter["stdin"]


def test_stopped_worker_without_tests_is_never_unverified(repo, cluster, fake_backend, fake_claude, monkeypatch):
    from localai import outcome
    monkeypatch.setattr(outcome, "MAX_CONTINUATIONS", 0)
    fake_claude.program(worker=[SLOW_GOOD])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3, test=None)

    assert report["status"] == "timed_out", report


def test_worker_out_of_continuations_without_arbiter_is_timed_out(repo, cluster, fake_backend, fake_claude,
                                                                  monkeypatch):
    from localai import outcome
    monkeypatch.setattr(outcome, "MAX_CONTINUATIONS", 1)
    fake_claude.program(worker=[SLOW_GOOD, {"sleep": 30}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=3)

    assert report["status"] == "timed_out", report


def test_stopped_worker_without_progress_is_not_continued(repo, cluster, fake_backend, fake_claude):
    """A hung backend must not hold the node for (1 + MAX_CONTINUATIONS) time limits."""
    fake_claude.program(worker=[{"sleep": 30}, {"sleep": 30}])

    _, report = _start(cluster(fake_backend(), fake_backend()), repo, timeout_s=2)

    assert report["status"] == "error" and "таймаут" in report["error"]
    assert len(fake_claude.calls("worker")) == 1


def _commit_test_file(repo):
    (repo / "test_calc.py").write_text("def test_add():\n    assert True\n")
    git(repo, "add", "test_calc.py")
    git(repo, "commit", "-qm", "add test")


def test_weakened_tests_deleted_test_file_stops_without_commit(repo, cluster, fake_backend, fake_claude):
    _commit_test_file(repo)
    mac = fake_backend()
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY}, "delete": ["test_calc.py"]}])

    state, report = _start(cluster(mac, fake_backend()), repo, scope=("calc.py", "test_calc.py"))

    assert report["status"] == "scope_violation"
    assert "test_calc.py: ослабление тестов: удалён файл тестов" in report["outside_scope"]
    assert state.head == state.base_commit
    assert mac.posts() == []


def test_weakened_tests_added_skip_stops(repo, cluster, fake_backend, fake_claude):
    _commit_test_file(repo)
    mac = fake_backend()
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY, "test_calc.py": "@pytest.mark.skip\ndef test_add():\n    assert True\n"}}])

    state, report = _start(cluster(mac, fake_backend()), repo, scope=("calc.py", "test_calc.py"))

    assert report["status"] == "scope_violation"
    assert "test_calc.py: ослабление тестов: добавлен пропуск (было 0, стало 1)" in report["outside_scope"]
    assert state.head == state.base_commit
    assert mac.posts() == []


def test_weakened_tests_removed_function_stops(repo, cluster, fake_backend, fake_claude):
    _commit_test_file(repo)
    mac = fake_backend()
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY, "test_calc.py": "def helper():\n    assert True\n"}}])

    state, report = _start(cluster(mac, fake_backend()), repo, scope=("calc.py", "test_calc.py"))

    assert report["status"] == "scope_violation"
    assert any("удалены test_add" in reason for reason in report["outside_scope"])
    assert state.head == state.base_commit
    assert mac.posts() == []


def test_weakened_tests_are_allowed_by_the_request_flag(repo, cluster, fake_backend, fake_claude):
    _commit_test_file(repo)
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY}, "delete": ["test_calc.py"]}])

    state, report = _start(cluster(fake_backend(), fake_backend()), repo, scope=("calc.py", "test_calc.py"),
                           allow_test_removal=True)

    assert report["status"] != "scope_violation"
    assert state.head != state.base_commit


def test_weakened_tests_added_test_passes_the_gate(repo, cluster, fake_backend, fake_claude):
    _commit_test_file(repo)
    fake_claude.program(worker=[{"write": {"calc.py": GOOD_BODY, "test_calc.py": "def test_add():\n    assert True\n\n\ndef test_sub():\n    assert 2 + 3 == 5\n"}}])

    state, report = _start(cluster(fake_backend(), fake_backend()), repo, scope=("calc.py", "test_calc.py"))

    assert report["status"] != "scope_violation"
    assert state.head != state.base_commit
