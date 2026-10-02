import json
import time

from localai.auto_state import AutoState, save_auto
from localai.paths import ask_log
from localai.procs import append_private
from localai.review import Review
from localai.state import QA, Round, RunRequest, RunState, ScoutView, Target, save_state
from localai.stats import stats_report

NOW = time.time()


def _round(by="worker", verdict=None, reviewer="mac", violations=()):
    review = Review(verdict, (), reviewer, "m") if verdict else None
    return Round(0, by, True, None, ("a.py",), (), violations, "c" * 40, True, "", None, review, 1.0)


def _run(index, worker, status, seconds, rounds=(), questions=(), scout=None, repo="/repo", age_days=0.0):
    run_id = f"20261002-12{index:04d}-abcdef"
    request = RunRequest(repo, "spec", ("a.py",), (), "t", "big", "auto", "auto", 1, "session", "session", 60)
    started = NOW - age_days * 86400 - seconds
    state = RunState(
        run_id, request, "b", "/wt", "base", "main", "head", "g", Target(worker, f"model-{worker}") if worker else None,
        None, (), None, tuple(questions), tuple(rounds), (), (), "done", status, None, None, started, started + seconds,
        scout,
    )
    save_state(state)


def _auto(index, status):
    auto_id = f"auto-20261002-13{index:04d}-abcdef"
    save_auto(AutoState(auto_id, "/repo", "goal", None, "b", "/wt", "base", "main", (), "done", status, None, "",
                        None, "", (), None, NOW - 10, NOW))


def test_stats_aggregate_workers_reviewers_scouts_ask_and_auto():
    _run(1, "nvidia", "ok", 100, [_round(verdict="ok", reviewer="lenovo")],
         [QA("q", "a", "claude")], ScoutView("mac", "m", 12.0, True, None))
    _run(2, "nvidia", "tests_failed", 300, [_round(verdict="fix", reviewer="lenovo"), _round()],
         [QA("q", "a", "architect"), QA("q2", None, None)], ScoutView("mac", "m", 20.0, True, None))
    _run(3, "nvidia", "scope_violation", 50, [_round(violations=("x: вне --scope",))])
    _run(4, "lenovo", "unverified", 200, [_round(verdict="error", reviewer="nvidia")])
    _run(5, None, "cluster_down", 0)
    for backend, seconds, status in (("mac", 4.0, "ok"), ("mac", 8.0, "ok"), ("lenovo", 30.0, "error")):
        append_private(ask_log(), json.dumps({"ts": NOW, "repo": "/repo", "backend": backend, "seconds": seconds,
                                              "status": status}))
    _auto(1, "ok")
    _auto(2, "needs_human")

    report = stats_report(since_days=30, repo=None)

    nvidia = report["workers"]["nvidia"]
    assert nvidia["runs"] == 3
    assert nvidia["statuses"] == {"ok": 1, "tests_failed": 1, "scope_violation": 1}
    assert nvidia["ok_rate"] == round(1 / 3, 3)
    assert nvidia["median_s"] == 100 and nvidia["p90_s"] == 300
    assert nvidia["mean_rounds"] == round(4 / 3, 2)
    assert nvidia["questions_per_run"] == 1.0
    assert nvidia["questions_by"] == {"claude": 1, "session": 1, "unanswered": 1}
    assert nvidia["scope_violations"] == 1
    assert report["workers"]["lenovo"]["ok_rate"] == 1.0
    assert report["workers"]["none"]["statuses"] == {"cluster_down": 1}
    assert report["reviewers"]["lenovo"] == {"ok": 1, "fix": 1, "unreviewed": 0}
    assert report["reviewers"]["nvidia"] == {"ok": 0, "fix": 0, "unreviewed": 1}
    assert report["scouts"]["mac"] == {"runs": 2, "ok": 2, "median_s": 16.0}
    assert report["ask"]["mac"] == {"count": 2, "ok": 2, "median_s": 6.0}
    assert report["ask"]["lenovo"]["count"] == 1 and report["ask"]["lenovo"]["ok"] == 0
    assert report["auto"] == {"runs": 2, "statuses": {"ok": 1, "needs_human": 1}}


def test_stats_filter_by_age_and_repo():
    _run(1, "mac", "ok", 10, repo="/repo")
    _run(2, "mac", "ok", 10, repo="/other")
    _run(3, "mac", "ok", 10, repo="/repo", age_days=40)
    append_private(ask_log(), json.dumps({"ts": NOW - 40 * 86400, "repo": "/repo", "backend": "mac", "seconds": 1,
                                          "status": "ok"}))

    report = stats_report(since_days=30, repo="/repo")

    assert report["workers"]["mac"]["runs"] == 1
    assert report["ask"] == {}


def test_stats_with_no_data_and_broken_lines():
    append_private(ask_log(), "{not json")

    report = stats_report(since_days=7, repo=None)

    assert report["workers"] == {} and report["ask"] == {} and report["auto"] == {"runs": 0, "statuses": {}}
