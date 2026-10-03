import pytest
"""Tests for localai.usage: result-JSON parsing of run logs, per-backend totals and the economy metric."""
import json
import time

from localai.auto_state import AutoState, load_auto, save_auto
from localai.procs import write_private
from localai.state import RunRequest, RunState, ScoutView, Target, load_state, run_dir, save_state
from localai.usage import CLAUDE_KEY, Usage, auto_usage, parse_result_usage, run_usage, usage_report

NOW = time.time()


def _result_line(input_tokens=0, cache_creation=0, cache_read=0, output=0, duration_ms=0, **overrides):
    usage = {"input_tokens": input_tokens, "cache_creation_input_tokens": cache_creation,
             "cache_read_input_tokens": cache_read, "output_tokens": output}
    payload = {"type": "result", "subtype": "success", "duration_api_ms": duration_ms, "usage": usage, **overrides}
    return json.dumps(payload, default=str)


def _log(text):
    return f"$ claude -p --output-format json\n[exit 0]\n{text}\n"


def _write_log(run_id, name, payload_line=None, extra=""):
    body = payload_line if payload_line is not None else _result_line()
    write_private(run_dir(run_id) / "logs" / name, _log(f"{body}\n{extra}".strip()))


def _run(index, worker=None, scout=None):
    run_id = f"20261002-12{index:04d}-abcdef"
    request = RunRequest("/repo", "spec", ("a.py",), (), "t", "big", "auto", "auto", 1, "session", "session", 60)
    save_state(RunState(
        run_id=run_id, request=request, branch="b", worktree="/wt", base_commit="base", base_ref="main",
        head="head", gitfile="g", worker=Target(worker, "m") if worker else None, reviewer=None, notes=(),
        session_id=None, questions=(), rounds=(), read_hashes=(), baseline=(), phase="done", status="ok",
        error=None, arbiter=None, started_at=NOW - 100, ended_at=NOW, scout=scout,
    ))
    return run_id


def _auto(index, scout=None):
    auto_id = f"auto-20261002-13{index:04d}-abcdef"
    save_auto(AutoState(auto_id, "/repo", "goal", None, "b", "/wt", "base", "main", (), "done", "ok", None, "",
                        None, "", (), scout, NOW - 10, NOW))
    return auto_id


def _state(run_id):
    return load_state(run_id)


def _auto_state(auto_id):
    return load_auto(auto_id)


def test_parse_result_usage_finds_the_json_between_log_noise():
    noise = "warning: slow\n{broken json\n" + _result_line(14718, 0, 83336, 1927, 406076)
    noise += '\n{"type":"system","subtype":"init"}\n[таймаут 60 с]\nraw text after\n'
    assert parse_result_usage(_log(noise)) == Usage(14718, 0, 83336, 1927, 406.076, 1)


def test_parse_result_usage_returns_none_when_no_result_json():
    assert parse_result_usage(_log("no json here\n{not valid\n")) is None
    assert parse_result_usage(_log('{"type":"assistant","usage":{"output_tokens":5}}')) is None
    assert parse_result_usage(_log('{"type":"result"}')) is None  # result without a usage dict
    assert parse_result_usage("") is None


def test_parse_result_usage_treats_missing_or_non_numeric_fields_as_zero():
    line = _result_line(output=7, **{"duration_api_ms": "nope"})
    line = line.replace('"input_tokens": 0', '"input_tokens": "NaN"')
    usage = parse_result_usage(_log(line))
    assert usage == Usage(0, 0, 0, 7, 0.0, 1)


def test_run_usage_sums_worker_logs_maps_scout_and_puts_claude_logs_under_one_key():
    run_id = _run(1, worker="lenovo", scout=ScoutView("mac", "m", 12.0, True, None))
    _write_log(run_id, "worker-0.log", _result_line(1000, 10, 200, 400, 20000))
    _write_log(run_id, "worker-a1.log", _result_line(500, 0, 100, 600, 10000))
    _write_log(run_id, "scout.log", _result_line(70, 0, 0, 30, 5000))
    _write_log(run_id, "arbiter.log", _result_line(1000, 0, 2000, 200, 15000))
    _write_log(run_id, "architect-q0.log", _result_line(800, 0, 0, 50, 5000))
    _write_log(run_id, "tests-1.log", _result_line(99999, 0, 0, 99999, 1000))  # test runs are never token usage

    usage = run_usage(_state(run_id))

    assert usage == {
        "lenovo": Usage(1500, 10, 300, 1000, 30.0, 2),
        "mac": Usage(70, 0, 0, 30, 5.0, 1),
        CLAUDE_KEY: Usage(1800, 0, 2000, 250, 20.0, 2),
    }


def test_run_usage_skips_logs_of_absent_worker_and_scout_and_missing_logs_dir():
    worker_id = _run(1)  # cluster_down: no worker, no scout
    _write_log(worker_id, "worker-0.log", _result_line(1000, 0, 0, 1000, 1000))
    _write_log(worker_id, "scout.log", _result_line(1000, 0, 0, 1000, 1000))
    assert run_usage(_state(worker_id)) == {}

    assert run_usage(_state(_run(2, worker="mac"))) == {}  # no logs directory at all

    arbiter_id = _run(3)  # no worker, but Claude logs still count
    _write_log(arbiter_id, "arbiter.log", _result_line(100, 0, 0, 10, 1000))
    assert run_usage(_state(arbiter_id)) == {CLAUDE_KEY: Usage(100, 0, 0, 10, 1.0, 1)}


def test_run_usage_skips_unreadable_logs_without_failing():
    run_id = _run(1, worker="mac")
    (run_dir(run_id) / "logs").mkdir(mode=0o700, parents=True, exist_ok=True)
    (run_dir(run_id) / "logs" / "worker-0.log").mkdir()  # a directory where a log should be: OSError on open
    _write_log(run_id, "worker-1.log", _result_line(50, 0, 0, 5, 500))
    assert run_usage(_state(run_id)) == {"mac": Usage(50, 0, 0, 5, 0.5, 1)}


def test_auto_usage_counts_every_log_but_tests_as_claude():
    auto_id = _auto(1)
    _write_log(auto_id, "plan.log", _result_line(2000, 0, 0, 300, 30000))
    _write_log(auto_id, "final-review.log", _result_line(1000, 0, 5000, 200, 20000))
    _write_log(auto_id, "tests.log", _result_line(99999, 0, 0, 99999, 1000))
    assert auto_usage(_auto_state(auto_id)) == Usage(3000, 0, 5000, 500, 50.0, 2)

    assert auto_usage(_auto_state(_auto(2))) == Usage()  # no logs directory


def test_usage_report_backends_economy_and_tok_s_on_known_numbers():
    run_id = _run(1, worker="lenovo")
    _write_log(run_id, "worker-0.log", _result_line(1000, 0, 0, 1000, 20000))
    _write_log(run_id, "worker-a1.log", _result_line(0, 0, 0, 1000, 20000))
    _write_log(run_id, "arbiter.log", _result_line(3000, 0, 0, 1000, 10000))
    auto_id = _auto(1)
    _write_log(auto_id, "plan.log", _result_line(0, 0, 0, 0, 0))  # Claude call, zero tokens

    report = usage_report([_state(run_id)], [_auto_state(auto_id)])

    assert list(report["backends"]) == [CLAUDE_KEY, "lenovo"]  # keys sorted
    assert report["backends"]["lenovo"] == {
        "calls": 2, "input": 1000, "cache_creation": 0, "cache_read": 0, "output": 2000, "api_s": 40.0, "tok_s": 50.0,
    }
    assert report["backends"][CLAUDE_KEY] == {
        "calls": 2, "input": 3000, "cache_creation": 0, "cache_read": 0, "output": 1000, "api_s": 10.0, "tok_s": 100.0,
    }
    assert report["economy"] == {
        "local_output_tokens": 2000,
        "local_opus_usd": round((1000 * 4.0 + 2000 * 20.0) / 1e6, 2),
        "claude_opus_usd": round((3000 * 4.0 + 1000 * 20.0) / 1e6, 2),
        "local_share": round(0.044 / 0.076, 3),
    }


def test_usage_report_with_no_data_at_all():
    report = usage_report([], [])
    assert report == {
        "backends": {},
        "economy": {"local_output_tokens": 0, "local_opus_usd": 0.0, "claude_opus_usd": 0.0, "local_share": None},
    }


def test_usage_plus_and_opus_usd():
    a = Usage(1_000_000, 1_000_000, 1_000_000, 1_000_000, 1.0, 1)
    b = Usage(1, 1, 1, 1, 0.5, 2)
    assert a.plus(b) == Usage(1_000_001, 1_000_001, 1_000_001, 1_000_001, 1.5, 3)
    assert Usage().plus(Usage()) == Usage()
    assert a.opus_usd() == 4.0 + 5.0 + 0.2 + 20.0  # one million tokens at list prices
    assert Usage(output_tokens=1).opus_usd() == 0.0  # $0.00002: below the 4-digit rounding the spec asks for
    assert Usage(output_tokens=50).opus_usd() == 0.001
    assert Usage().opus_usd() == 0.0


def test_parse_result_usage_treats_nan_infinity_and_negative_counts_as_zero():
    line = ('{"type":"result","duration_api_ms":Infinity,"usage":{"input_tokens":NaN,'
            '"cache_creation_input_tokens":-Infinity,"cache_read_input_tokens":-5,"output_tokens":true}}')

    usage = parse_result_usage(_log(line))

    assert usage == Usage(0, 0, 0, 0, 0.0, 1)


def test_parse_result_usage_skips_a_pathologically_nested_line():
    nested = '{"a":' * 50_000 + "1" + "}" * 50_000

    usage = parse_result_usage(_log(_result_line(output=3) + "\n" + nested))

    assert usage == Usage(0, 0, 0, 3, 0.0, 1)


def test_run_usage_reads_only_the_tail_of_a_huge_log():
    early = _run(1, worker="mac")
    _write_log(early, "worker-0.log", _result_line(output=5), extra="x" * 1_100_000)
    late = _run(2, worker="mac")
    _write_log(late, "worker-0.log", "y" * 2_000_000 + "\n" + _result_line(output=7, duration_ms=1000))

    assert run_usage(_state(early)) == {}
    assert run_usage(_state(late)) == {"mac": Usage(0, 0, 0, 7, 1.0, 1)}


def test_usage_report_counts_the_auto_scout_log_for_its_local_backend():
    auto_id = _auto(1, scout=ScoutView("mac", "m", 12.0, True, None))
    _write_log(auto_id, "scout.log", _result_line(100, 0, 0, 50, 5000))
    _write_log(auto_id, "plan.log", _result_line(200, 0, 0, 20, 2000))

    report = usage_report([], [_auto_state(auto_id)])

    assert auto_usage(_auto_state(auto_id)) == Usage(200, 0, 0, 20, 2.0, 1)
    assert report["backends"]["mac"]["output"] == 50 and report["backends"][CLAUDE_KEY]["output"] == 20
    assert report["economy"]["local_output_tokens"] == 50


def test_usage_report_skips_an_auto_scout_log_without_a_scout_backend():
    auto_id = _auto(1, scout=ScoutView("", "", 0.0, False, "нет живого mac или lenovo для разведки"))
    _write_log(auto_id, "scout.log", _result_line(100, 0, 0, 50, 5000))

    assert usage_report([], [_auto_state(auto_id)])["backends"] == {}


def test_usage_report_prices_the_documented_log_example_at_opus_rates():
    run_id = _run(1, worker="lenovo")
    _write_log(run_id, "worker-0.log", _result_line(14718, 0, 83336, 1927, 406076))
    _write_log(run_id, "arbiter.log", _result_line(14718, 0, 83336, 1927, 406076))

    report = usage_report([_state(run_id)], [])

    # 14718 * $4 + 83336 * $0.20 + 1927 * $20 per million = $0.1140792
    assert Usage(14718, 0, 83336, 1927).opus_usd() == 0.1141
    assert report["backends"]["lenovo"]["tok_s"] == 4.7 and report["backends"]["lenovo"]["api_s"] == 406.1
    assert report["economy"] == {
        "local_output_tokens": 1927, "local_opus_usd": 0.11, "claude_opus_usd": 0.11, "local_share": 0.5,
    }


@pytest.mark.parametrize("raw", ["1" + "0" * 400, "1.7976931348623157e308", "-5"])
def test_absurd_token_counts_count_as_zero(raw):
    from localai.usage import parse_result_usage
    line = ('{"type": "result", "usage": {"input_tokens": 10, "output_tokens": ' + raw + '}, "duration_api_ms": 1000}')

    usage = parse_result_usage(line)

    assert usage is not None and usage.output_tokens == 0 and usage.input_tokens == 10
    assert usage.plus(usage).opus_usd() < 1
