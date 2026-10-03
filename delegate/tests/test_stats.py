import json
import time

from localai.auto_state import AutoState, save_auto
from localai.paths import ask_log
from localai.procs import append_private, write_private
from localai.review import Review
from localai.state import QA, Round, RunRequest, RunState, ScoutView, Target, run_dir, save_state
from localai.stats import recent_runs, spec_title, stats_report

NOW = time.time()


def _round(by="worker", verdict=None, reviewer="mac", violations=()):
    review = Review(verdict, (), reviewer, "m") if verdict else None
    return Round(0, by, True, None, ("a.py",), (), violations, "c" * 40, True, "", None, review, 1.0)


def _run(index, worker, status, seconds, rounds=(), questions=(), scout=None, repo="/repo", age_days=0.0,
         phase="done"):
    run_id = f"20261002-12{index:04d}-abcdef"
    request = RunRequest(repo, "spec", ("a.py",), (), "t", "big", "auto", "auto", 1, "session", "session", 60)
    started = NOW - age_days * 86400 - seconds
    state = RunState(
        run_id, request, "b", "/wt", "base", "main", "head", "g", Target(worker, f"model-{worker}") if worker else None,
        None, (), None, tuple(questions), tuple(rounds), (), (), phase, status, None, None, started,
        started + seconds if phase == "done" else None,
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


def test_stats_daily_counts_statuses_per_local_day():
    _run(1, "mac", "ok", 10)
    _run(2, "mac", "tests_failed", 10)
    _run(3, "mac", "ok", 10, age_days=2)

    daily = stats_report(since_days=30, repo=None, with_daily=True)["daily"]

    today = time.strftime("%Y-%m-%d", time.localtime(NOW - 10))
    two_days_ago = time.strftime("%Y-%m-%d", time.localtime(NOW - 2 * 86400 - 10))
    assert daily == [
        {"day": two_days_ago, "statuses": {"ok": 1}},
        {"day": today, "statuses": {"ok": 1, "tests_failed": 1}},
    ]


def test_recent_runs_lists_runs_and_autos_newest_first_with_titles():
    _run(1, "mac", "ok", 30, rounds=[_round(), _round(by="arbiter")], age_days=1)
    _run(2, None, "cluster_down", 0)
    _auto(1, "needs_human")

    report = recent_runs(since_days=30, repo=None, limit=10)

    assert report["total"] == 3 and report["repos"] == ["/repo"]
    assert [r["kind"] for r in report["runs"]] == ["run", "auto", "run"]
    oldest = report["runs"][-1]
    assert oldest == {
        "run_id": "20261002-120001-abcdef", "kind": "run", "repo": "/repo", "title": "spec", "worker": "mac",
        "reviewer": None, "status": "ok", "phase": "done", "started_at": oldest["started_at"], "seconds": 30.0,
        "rounds": 1, "merged": False,
    }
    auto = report["runs"][1]
    assert (auto["title"], auto["status"], auto["worker"], auto["rounds"]) == ("goal", "needs_human", None, 0)


def test_recent_runs_filters_repo_but_lists_every_repo_and_respects_limit():
    for index in range(1, 4):
        _run(index, "mac", "ok", 10, repo="/repo")
    _run(4, "mac", "ok", 10, repo="/other")

    report = recent_runs(since_days=30, repo="/repo", limit=2)

    assert report["repos"] == ["/other", "/repo"]
    assert report["total"] == 3 and len(report["runs"]) == 2
    assert {r["repo"] for r in report["runs"]} == {"/repo"}


def test_title_takes_first_non_empty_line_without_markdown_heading():
    assert spec_title("\n\n## Добавить   кэш \nподробности") == "Добавить   кэш"
    assert len(spec_title("x" * 500)) == 120
    assert spec_title("   \n") == ""


def test_cli_report_has_overall_median_but_no_daily_series():
    for index, seconds in enumerate((10, 20, 60), start=1):
        _run(index, "mac", "ok", seconds)

    report = stats_report(since_days=30, repo=None)

    assert report["median_s"] == 20 and "daily" not in report


def test_unfinished_run_without_live_process_is_stalled_everywhere():
    _run(1, "mac", None, 10, phase="running")  # no lock holder: its delegate process died
    _run(2, "mac", None, 10, phase="question")

    report = stats_report(since_days=30, repo=None, with_daily=True)
    rows = {r["run_id"][-13:-7]: r["status"] for r in recent_runs(30, None, 10)["runs"]}

    assert report["workers"]["mac"]["statuses"] == {"stalled": 1, "question": 1}
    assert report["daily"][0]["statuses"] == {"stalled": 1, "question": 1}
    assert sorted(rows.values()) == ["question", "stalled"]


def test_unfinished_run_held_by_a_live_process_is_running():
    from localai.state import run_lock

    _run(1, "mac", None, 10, phase="running")
    with run_lock("20261002-120001-abcdef"):
        report = stats_report(since_days=30, repo=None)

    assert report["workers"]["mac"]["statuses"] == {"running": 1}


def _usage_log(run_id, name, input_tokens, output_tokens, duration_ms):
    usage = {"input_tokens": input_tokens, "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0,
             "output_tokens": output_tokens}
    line = json.dumps({"type": "result", "duration_api_ms": duration_ms, "usage": usage})
    write_private(run_dir(run_id) / "logs" / name, f"$ claude -p\n[exit 0]\n{line}\n")


def test_stats_report_adds_tokens_and_economy_for_runs_and_autos_of_the_window():
    _run(1, "lenovo", "ok", 10)
    _usage_log("20261002-120001-abcdef", "worker-0.log", 1000, 2000, 40000)
    _usage_log("20261002-120001-abcdef", "arbiter.log", 3000, 500, 10000)
    _auto(1, "ok")
    _usage_log("auto-20261002-130001-abcdef", "plan.log", 0, 500, 5000)
    _run(2, "mac", "ok", 10, age_days=40)                             # outside the 30-day window
    _usage_log("20261002-120002-abcdef", "worker-0.log", 9999, 9999, 1000)

    report = stats_report(since_days=30, repo=None)

    assert report["tokens"] == {
        "claude": {"calls": 2, "input": 3000, "cache_creation": 0, "cache_read": 0, "output": 1000,
                   "api_s": 15.0, "tok_s": 66.7},
        "lenovo": {"calls": 1, "input": 1000, "cache_creation": 0, "cache_read": 0, "output": 2000,
                   "api_s": 40.0, "tok_s": 50.0},
    }
    # local: 1000 * $4 + 2000 * $20 per million = $0.044; Claude: 3000 * $4 + 1000 * $20 = $0.032
    assert report["economy"] == {
        "local_output_tokens": 2000, "local_opus_usd": 0.04, "claude_opus_usd": 0.03, "local_share": 0.579,
    }
    assert report["workers"]["lenovo"]["runs"] == 1                  # the existing sections are untouched


def test_stats_report_tokens_follow_the_repo_filter():
    _run(1, "mac", "ok", 10, repo="/repo")
    _usage_log("20261002-120001-abcdef", "worker-0.log", 0, 100, 1000)
    _run(2, "mac", "ok", 10, repo="/other")
    _usage_log("20261002-120002-abcdef", "worker-0.log", 0, 700, 1000)

    report = stats_report(since_days=30, repo="/repo")

    assert report["tokens"]["mac"]["output"] == 100 and report["economy"]["local_output_tokens"] == 100


def test_stats_report_without_logs_has_empty_tokens_and_no_local_share():
    _run(1, "mac", "ok", 10)

    report = stats_report(since_days=30, repo=None, with_daily=True)

    assert report["tokens"] == {}
    assert report["economy"] == {"local_output_tokens": 0, "local_opus_usd": 0.0, "claude_opus_usd": 0.0,
                                 "local_share": None}
