import fcntl
import json
from itertools import count

import pytest

from localai import cli
from conftest import git
from localai.batch import Hooks, load_queue, run_batch
from localai.errors import DelegateError, Interrupted
from localai.review import FORMAT_ISSUE


@pytest.fixture
def repo(tmp_path):
    path = tmp_path / "repo"
    (path / "specs").mkdir(parents=True)
    return path


def step(sid, base=None, **extra):
    return {"id": sid, "spec": f"specs/{sid}.md", "scope": [f"{sid}.go"], "test": "go test ./...", "base": base, **extra}


def write_queue(tmp_path, repo, steps, defaults=None):
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"repo": str(repo), "defaults": defaults or {}, "steps": steps}), encoding="utf-8")
    return path


class Fake:
    """Replaces the real `run` path: records (id, base) and answers with a canned report."""

    def __init__(self, outcomes=None):
        self.outcomes = dict(outcomes or {})
        self.calls, self.sent, self.seen = [], [], []
        self.extra_hooks = {}
        self.ticks = count(1000.0, 5.0)

    def hooks(self, queue_file):
        state = queue_file.with_name("queue.state.json")

        def run_step(step_, base, repo_):
            self.calls.append((step_.id, base))
            self.seen.append((step_, json.loads(state.read_text())))  # state is on disk before the step starts
            outcome = self.outcomes.get(step_.id, "ok")
            if isinstance(outcome, BaseException):
                raise outcome
            return {"status": outcome, "run_id": f"run-{step_.id}", "branch": f"local-ai/{step_.id}"}

        return Hooks(run_step=run_step, notify=lambda title, body, env: self.sent.append((title, body)),
                     clock=lambda: next(self.ticks), **self.extra_hooks)


def go(queue_file, fake, **kwargs):
    return run_batch(queue_file, fake.hooks(queue_file), {}, default_repo=lambda: kwargs.get("repo"))


def saved(queue_file):
    return {s["id"]: s for s in json.loads(queue_file.with_name("queue.state.json").read_text())["steps"]}


def test_load_applies_defaults_and_step_overrides(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", size="big", fix_rounds=0)],
                       defaults={"size": "small", "worker": "gpu", "fix_rounds": 2, "timeout": 100})

    queue = load_queue(path, lambda: repo)

    a, b = queue.steps
    assert (a.size, a.worker, a.fix_rounds, a.timeout) == ("small", "gpu", 2, 100)
    assert (b.size, b.fix_rounds) == ("big", 0)
    assert a.spec == str(repo / "specs/A.md") and queue.repo == repo


def test_load_lets_claude_answer_questions_and_arbitrate_by_default(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", questions="session")], defaults={})

    a, b = load_queue(path, lambda: repo).steps

    assert (a.questions, a.arbiter) == ("claude", "claude")
    assert b.questions == "session"


def test_load_uses_default_repo_when_file_has_none(tmp_path, repo):
    path = tmp_path / "queue.json"
    path.write_text(json.dumps({"steps": [step("A")]}), encoding="utf-8")

    assert load_queue(path, lambda: repo).repo == repo


@pytest.mark.parametrize("mutate, message", [
    (lambda s: s.append(step("A")), "повтор"),
    (lambda s: s.insert(0, step("B", base="A")), "выше"),
    (lambda s: s.__setitem__(0, step("A", base="A")), "выше"),
    (lambda s: s.__setitem__(0, step("a/b")), "id"),
    (lambda s: s.__setitem__(0, step("A", size="huge")), "size"),
    (lambda s: s.__setitem__(0, step("A", worker="fireworks")), "worker"),
    (lambda s: s.__setitem__(0, step("A", fix_rounds=9)), "fix_rounds"),
    (lambda s: s.__setitem__(0, step("A", fix_rounds=True)), "fix_rounds"),
    (lambda s: s.__setitem__(0, step("A", scope=[])), "scope"),
    (lambda s: s.__setitem__(0, {"id": "A", "scope": ["a.go"]}), "spec"),
    (lambda s: s.__setitem__(0, step("A", colour="red")), "colour"),
    (lambda s: s.clear(), "steps"),
])
def test_load_rejects_bad_queue_before_any_step(tmp_path, repo, mutate, message):
    steps = [step("A")]
    mutate(steps)
    path = write_queue(tmp_path, repo, steps)

    with pytest.raises(DelegateError, match=message):
        load_queue(path, lambda: repo)


def test_load_rejects_bad_defaults_and_broken_json(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")], defaults={"reviewer": "nobody"})
    with pytest.raises(DelegateError, match="reviewer"):
        load_queue(path, lambda: repo)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(DelegateError, match="JSON"):
        load_queue(path, lambda: repo)


def test_runs_in_order_and_passes_previous_branch_as_base(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A"), step("C", base="main"), step("D", base="B")])
    fake = Fake()

    report = go(path, fake)

    assert fake.calls == [("A", None), ("B", "local-ai/A"), ("C", "main"), ("D", "local-ai/B")]
    assert (report["ok"], report["failed"], report["skipped"]) == (4, 0, 0)
    assert report["steps"][1]["branch"] == "local-ai/B"


def test_failure_skips_transitive_dependents_and_independent_step_runs(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A"), step("C", base="B"), step("D")])
    fake = Fake({"A": "tests_failed"})

    report = go(path, fake)

    assert [c[0] for c in fake.calls] == ["A", "D"]
    states = saved(path)
    assert states["A"]["status"] == "failed" and states["A"]["report_status"] == "tests_failed"
    assert states["B"]["status"] == "skipped" and "база A не готова" in states["B"]["error"]
    assert states["C"]["status"] == "skipped" and "база B не готова" in states["C"]["error"]
    assert states["D"]["status"] == "ok"
    assert (report["ok"], report["failed"], report["skipped"]) == (1, 1, 2)


@pytest.mark.parametrize("status", ["question", "needs_human", "error", "unreviewed", "no_changes"])
def test_non_ok_report_status_is_failed(tmp_path, repo, status):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])
    fake = Fake({"A": status})

    go(path, fake)

    assert saved(path)["A"]["status"] == "failed" and saved(path)["B"]["status"] == "skipped"


def test_unverified_counts_as_ok(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])

    report = go(path, Fake({"A": "unverified"}))

    assert report["ok"] == 2


def test_ok_without_branch_is_failed_not_a_silent_head_base(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])
    fake = Fake()
    hooks = fake.hooks(path)
    quiet = Hooks(run_step=lambda s, b, r: {"status": "ok", "run_id": "r", "branch": None}, notify=hooks.notify,
                  clock=hooks.clock)

    run_batch(path, quiet, {}, default_repo=lambda: repo)

    assert saved(path)["A"]["status"] == "failed" and saved(path)["B"]["status"] == "skipped"


def test_exception_in_step_does_not_stop_the_queue(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B"), step("C")])
    fake = Fake({"A": DelegateError("узел занят"), "B": RuntimeError("boom")})

    report = go(path, fake)

    states = saved(path)
    assert states["A"]["error"] == "узел занят" and states["A"]["status"] == "failed"
    assert states["B"]["error"] == "RuntimeError: boom"
    assert states["C"]["status"] == "ok" and report["failed"] == 2


@pytest.mark.parametrize("exc", [KeyboardInterrupt(), Interrupted("SIGTERM")])
def test_interrupt_propagates_and_leaves_step_running(tmp_path, repo, exc):
    path = write_queue(tmp_path, repo, [step("A"), step("B")])

    with pytest.raises((KeyboardInterrupt, Interrupted)):
        go(path, Fake({"A": exc}))

    assert saved(path)["A"]["status"] == "running" and saved(path)["B"]["status"] == "pending"


def test_state_is_written_before_and_after_each_step(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])
    fake = Fake()

    go(path, fake)

    (_, before_a), (_, before_b) = fake.seen
    assert before_a["steps"][0]["status"] == "running" and before_a["steps"][1]["status"] == "pending"
    assert before_b["steps"][0]["status"] == "ok" and before_b["steps"][0]["run_id"] == "run-A"
    final = saved(path)["B"]
    assert final["status"] == "ok" and final["seconds"] > 0 and final["started_at"] and final["ended_at"]
    assert not list(tmp_path.glob("*.tmp*"))


def test_rerun_skips_ok_steps_and_reuses_their_branch(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A"), step("C", base="B")])
    go(path, Fake({"B": "question"}))
    fake = Fake()

    report = go(path, fake)

    assert fake.calls == [("B", "local-ai/A"), ("C", "local-ai/B")]
    assert report["ok"] == 3 and saved(path)["A"]["run_id"] == "run-A"


def test_rerun_after_all_ok_runs_nothing(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")])
    go(path, Fake())
    fake = Fake()

    report = go(path, fake)

    assert fake.calls == [] and report["ok"] == 1


def test_log_lines_and_notification_without_paths(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B")])
    fake = Fake({"B": "needs_human"})

    go(path, fake)

    lines = path.with_name("queue.log").read_text().splitlines()
    assert lines[0].startswith("== A start ") and len(lines[0].split()[-1]) == 8
    assert lines[1].startswith("== A end ") and "status=ok" in lines[1] and "sec=5" in lines[1]
    assert "branch=local-ai/A" in lines[1] and "status=failed" in lines[3]
    (title, body), = fake.sent
    assert "1/2" in title and "A: ok" in body and "B: failed" in body
    assert str(repo) not in title + body and "needs_human" not in body


def test_second_run_on_locked_queue_is_refused(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")])
    fake = Fake()
    with open(path, encoding="utf-8") as holder:
        fcntl.flock(holder, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(DelegateError, match="уже"):
            go(path, fake)

    assert fake.calls == []
    assert go(path, fake)["ok"] == 1  # lock released with the holder


def test_corrupt_state_file_is_an_error_not_a_silent_restart(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")])
    path.with_name("queue.state.json").write_text("{oops", encoding="utf-8")

    with pytest.raises(DelegateError, match="state"):
        go(path, Fake())


def test_cli_batch_help_and_exit_codes(tmp_path, repo, capsys, monkeypatch):
    with pytest.raises(SystemExit) as exit_info:
        cli.build_parser().parse_args(["batch", "--help"])
    assert exit_info.value.code == 0
    assert "очеред" in capsys.readouterr().out
    assert cli.WORKERS == cli.batch.WORKERS


def test_cli_batch_reports_bad_queue_with_input_exit(tmp_path, capsys):
    bad = tmp_path / "q.json"
    bad.write_text("[]", encoding="utf-8")

    code = cli.main(["batch", str(bad)])

    out = json.loads(capsys.readouterr().out)
    assert code == 2 and out["status"] == "error"


# --- reviewer verdict not in the JSON format (s253) ---

def unreviewed_report(step_id="A", *, tests_passed=True, issue=FORMAT_ISSUE):
    return {"status": "unreviewed", "run_id": f"run-{step_id}", "branch": f"local-ai/{step_id}",
            "review": {"verdict": "error", "issues": [issue]},
            "rounds": [{"index": 0, "commit": "abc123", "rechecked": False, "tests_passed": tests_passed}]}


def run_with_reports(path, repo, reports):
    fake = Fake()
    hooks = fake.hooks(path)
    quiet = Hooks(run_step=lambda s, b, r: reports[s.id], notify=hooks.notify, clock=hooks.clock)
    return run_batch(path, quiet, {}, default_repo=lambda: repo)


def test_malformed_verdict_with_green_tests_is_ok_with_a_note(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])

    report = run_with_reports(path, repo, {"A": unreviewed_report("A"), "B": {"status": "ok", "branch": "b"}})

    a = saved(path)["A"]
    assert a["status"] == "ok" and a["report_status"] == "unreviewed"
    assert "вердикт не по формату, test зелёный" in a["error"]
    assert saved(path)["B"]["status"] == "ok" and report["ok"] == 2


def test_malformed_verdict_with_red_tests_stays_failed(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])

    run_with_reports(path, repo, {"A": unreviewed_report("A", tests_passed=False)})

    assert saved(path)["A"]["status"] == "failed" and saved(path)["B"]["status"] == "skipped"


def test_malformed_verdict_without_step_test_stays_failed(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", test=None)])

    run_with_reports(path, repo, {"A": unreviewed_report("A", tests_passed=None)})

    assert saved(path)["A"]["status"] == "failed"


def test_unreviewed_for_another_reason_stays_failed(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")])

    run_with_reports(path, repo, {"A": unreviewed_report("A", issue="ревьюер не ответил: URLError")})

    assert saved(path)["A"]["status"] == "failed"


# --- scope inside a git submodule is refused before the queue starts (s253) ---

@pytest.fixture
def repo_with_submodule(tmp_path):
    sub = tmp_path / "subsrc"
    sub.mkdir()
    git(sub, "init", "-q", "-b", "main")
    (sub / "lib.go").write_text("package lib\n")
    git(sub, "add", ".")
    git(sub, "commit", "-qm", "init")
    root = tmp_path / "main"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    (root / "specs").mkdir()
    (root / "specs" / "A.md").write_text("spec\n")
    git(root, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub), "services/web")
    git(root, "add", ".")
    git(root, "commit", "-qm", "with submodule")
    return root.resolve()


@pytest.mark.parametrize("scope", [["services/web/lib.go"], ["services/web/"], ["services/web"], ["./services/web/x/../lib.go"]])
def test_scope_inside_submodule_is_refused_with_a_hint(tmp_path, repo_with_submodule, scope):
    path = write_queue(tmp_path, repo_with_submodule, [step("A", scope=scope)])

    with pytest.raises(DelegateError) as raised:
        load_queue(path, lambda: repo_with_submodule)

    text = str(raised.value)
    assert "шаг A" in text and "в подмодуле services/web" in text
    assert f"укажи repo={repo_with_submodule}/services/web" in text


def test_scope_outside_submodule_is_accepted(tmp_path, repo_with_submodule):
    path = write_queue(tmp_path, repo_with_submodule,
                       [step("A", scope=["services/webish/x.go", "specs/A.md", "services/other/"])])

    assert len(load_queue(path, lambda: repo_with_submodule).steps) == 1


def test_scope_check_never_runs_a_step(tmp_path, repo_with_submodule):
    path = write_queue(tmp_path, repo_with_submodule, [step("A"), step("B", scope=["services/web/lib.go"])])
    fake = Fake()

    with pytest.raises(DelegateError, match="шаг B"):
        go(path, fake, repo=repo_with_submodule)

    assert fake.calls == []


# --- test on the base before the step starts (s253) ---

def test_load_reads_base_red_ok_and_defaults_to_false(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base_red_ok=True)])

    a, b = load_queue(path, lambda: repo).steps

    assert (a.base_red_ok, b.base_red_ok) == (False, True)


@pytest.mark.parametrize("value", ["yes", 1, None])
def test_load_rejects_non_boolean_base_red_ok(tmp_path, repo, value):
    path = write_queue(tmp_path, repo, [step("A", base_red_ok=value)])

    with pytest.raises(DelegateError, match="base_red_ok"):
        load_queue(path, lambda: repo)


def test_red_base_fails_the_step_without_running_the_executor(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A"), step("C")])
    fake = Fake()
    seen = []
    fake.extra_hooks["base_check"] = lambda s, base, r: (seen.append((s.id, base)) or
                                                          ("test красный на базе до шага" if s.id == "A" else None))

    report = go(path, fake)

    assert fake.calls == [("C", None)]
    assert seen == [("A", None), ("C", None)]
    a = saved(path)["A"]
    assert a["status"] == "failed" and a["error"] == "test красный на базе до шага" and a["run_id"] is None
    assert saved(path)["B"]["status"] == "skipped" and saved(path)["C"]["status"] == "ok"
    assert report["failed"] == 1


def test_base_check_gets_the_branch_of_the_step_it_builds_on(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A")])
    fake = Fake()
    seen = []
    fake.extra_hooks["base_check"] = lambda s, base, r: seen.append((s.id, base, r))

    go(path, fake)

    assert seen == [("A", None, repo), ("B", "local-ai/A", repo)]


def test_base_check_crash_fails_only_that_step(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B")])
    fake = Fake()

    def boom(s, base, r):
        if s.id == "A":
            raise DelegateError("git worktree: нет места")

    fake.extra_hooks["base_check"] = boom

    go(path, fake)

    assert saved(path)["A"]["status"] == "failed" and "нет места" in saved(path)["A"]["error"]
    assert saved(path)["B"]["status"] == "ok"


# --- integration: Go packages run on Docker after a green test ------------------------------------------------------

def test_load_takes_integration_packages_into_the_step(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", scope=["svc/a/x.go"], integration=["./svc/a"]),
                                        step("B", scope=["svc/b/x.go"])])

    a, b = load_queue(path, lambda: repo).steps

    assert a.integration == ("./svc/a",) and b.integration == ()


@pytest.mark.parametrize("extra, message", [
    ({"integration": ["./a/../b"]}, r"шаг A.*integration\[0\].*пакет"),
    ({"integration": ["./other"]}, r"шаг A.*не покрывает ни одного пути scope"),
    ({"integration": "./a"}, r"шаг A integration: ожидался список"),
    ({"integration": [""]}, r"шаг A integration: ожидался список"),
    ({"integration": ["./a"], "test": None}, r"шаг A.*integration требует test"),
])
def test_load_rejects_bad_integration(tmp_path, repo, extra, message):
    path = write_queue(tmp_path, repo, [step("A", scope=["a/x.go"], **extra)])

    with pytest.raises(DelegateError, match=message):
        load_queue(path, lambda: repo)


def test_load_refuses_integration_without_a_test_key(tmp_path, repo):
    raw = {"id": "A", "spec": "specs/A.md", "scope": ["a/x.go"], "integration": ["./a"]}
    path = write_queue(tmp_path, repo, [raw])

    with pytest.raises(DelegateError, match="integration требует test"):
        load_queue(path, lambda: repo)


def test_integration_is_a_step_field_not_a_default(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", scope=["a/x.go"])], defaults={"integration": ["./a"]})

    with pytest.raises(DelegateError, match="defaults"):
        load_queue(path, lambda: repo)


def test_empty_integration_list_means_none(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", integration=[], test=None)])

    assert load_queue(path, lambda: repo).steps[0].integration == ()


# --- @ok: base and needs (s260): one line of green steps, a failure does not cut the queue ---

def test_ok_base_follows_the_last_ok_step_above_and_skips_failed_ones(tmp_path, repo):
    steps = [step("A", base="@ok:main"), step("B", base="@ok:main"), step("C", base="@ok:main"),
             step("D", base="@ok:main")]
    path = write_queue(tmp_path, repo, steps)
    fake = Fake({"B": "tests_failed"})

    report = go(path, fake)

    assert fake.calls == [("A", "main"), ("B", "local-ai/A"), ("C", "local-ai/A"), ("D", "local-ai/C")]
    assert (report["ok"], report["failed"], report["skipped"]) == (3, 1, 0)


def test_ok_base_falls_back_to_the_given_branch_when_nothing_is_ok_above(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", base="@ok:s259/integration"), step("B", base="@ok:s259/integration")])
    fake = Fake({"A": "error"})

    go(path, fake)

    assert fake.calls == [("A", "s259/integration"), ("B", "s259/integration")]


def test_ok_base_sees_ok_steps_of_an_earlier_run(tmp_path, repo):
    steps = [step("A", base="@ok:main"), step("B", base="@ok:main"), step("C", base="@ok:main")]
    path = write_queue(tmp_path, repo, steps)
    go(path, Fake({"B": "question", "C": "question"}))
    fake = Fake()

    go(path, fake)

    assert fake.calls == [("B", "local-ai/A"), ("C", "local-ai/B")]


def test_queue_result_is_the_branch_of_the_last_ok_step(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", base="@ok:main"), step("B", base="@ok:main")])

    report = go(path, Fake({"B": "error"}))

    assert report["last_ok_branch"] == "local-ai/A"


def test_queue_result_is_null_when_nothing_is_ok(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")])

    assert go(path, Fake({"A": "error"}))["last_ok_branch"] is None


def test_base_check_gets_the_resolved_ok_branch(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A", base="@ok:main"), step("B", base="@ok:main")])
    fake = Fake()
    seen = []
    fake.extra_hooks["base_check"] = lambda step_, base, repo_: seen.append((step_.id, base))

    go(path, fake)

    assert seen == [("A", "main"), ("B", "local-ai/A")]


def test_needs_not_ok_skips_the_step_with_a_reason(tmp_path, repo):
    steps = [step("W1"), step("W2"), step("W3", needs=["W1", "W2"]), step("W4", needs=["W1"])]
    path = write_queue(tmp_path, repo, steps)
    fake = Fake({"W2": "tests_failed"})

    report = go(path, fake)

    assert [c[0] for c in fake.calls] == ["W1", "W2", "W4"]
    states = saved(path)
    assert states["W3"]["status"] == "skipped" and "needs W2" in states["W3"]["error"]
    assert "failed" in states["W3"]["error"]
    assert states["W4"]["status"] == "ok"
    assert (report["ok"], report["failed"], report["skipped"]) == (2, 1, 1)


def test_needs_skipped_step_makes_its_dependents_skipped_too(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", needs=["A"]), step("C", needs=["B"])])

    go(path, Fake({"A": "error"}))

    states = saved(path)
    assert states["B"]["status"] == "skipped" and states["C"]["status"] == "skipped"
    assert "needs B" in states["C"]["error"] and "skipped" in states["C"]["error"]


def test_needs_combines_with_ok_base(tmp_path, repo):
    steps = [step("A", base="@ok:main"), step("B", base="@ok:main"), step("C", base="@ok:main", needs=["A"]),
             step("D", base="@ok:main", needs=["B"])]
    path = write_queue(tmp_path, repo, steps)
    fake = Fake({"B": "error"})

    go(path, fake)

    assert fake.calls == [("A", "main"), ("B", "local-ai/A"), ("C", "local-ai/A")]
    assert saved(path)["D"]["status"] == "skipped"


def test_needs_is_checked_again_on_rerun(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", needs=["A"])])
    go(path, Fake({"A": "error"}))
    fake = Fake()

    report = go(path, fake)

    assert [c[0] for c in fake.calls] == ["A", "B"] and report["ok"] == 2


@pytest.mark.parametrize("steps, message", [
    ([step("A", needs=["Z"])], "Z"),
    ([step("A", needs=["B"]), step("B")], "выше"),
    ([step("A", needs=["A"])], "выше"),
    ([step("A"), step("B", needs="A")], "needs"),
    ([step("A"), step("B", needs=[""])], "needs"),
    ([step("A"), step("B", needs=[1])], "needs"),
    ([step("A", base="@ok:")], "@ok:"),
    ([step("A", base="@ok:  ")], "@ok:"),
])
def test_load_rejects_bad_needs_and_ok_base(tmp_path, repo, steps, message):
    path = write_queue(tmp_path, repo, steps)

    with pytest.raises(DelegateError, match=message):
        load_queue(path, lambda: repo)


def test_load_names_the_step_and_the_missing_need(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", needs=["A", "Z9"])])

    with pytest.raises(DelegateError, match=r"шаг B needs: Z9 .*очереди"):
        load_queue(path, lambda: repo)


def test_load_reads_needs_and_defaults_to_none(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", needs=["A"])])

    a, b = load_queue(path, lambda: repo).steps

    assert a.needs == () and b.needs == ("A",)


def test_needs_is_a_step_field_not_a_default(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A")], defaults={"needs": ["A"]})

    with pytest.raises(DelegateError, match="defaults"):
        load_queue(path, lambda: repo)


def test_legacy_base_step_id_and_branch_still_work(tmp_path, repo):
    path = write_queue(tmp_path, repo, [step("A"), step("B", base="A"), step("C", base="feature/x"), step("D", base="B")])
    fake = Fake({"B": "error"})

    report = go(path, fake)

    assert fake.calls == [("A", None), ("B", "local-ai/A"), ("C", "feature/x")]
    assert saved(path)["D"]["status"] == "skipped" and "база B не готова" in saved(path)["D"]["error"]
    assert report["last_ok_branch"] == "local-ai/C"
