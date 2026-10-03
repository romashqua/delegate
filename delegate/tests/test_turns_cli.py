"""Acceptance tests for `delegate turns --log FILE`: per-turn speed report of a llama-server log."""
import json

import pytest

from localai import cli
from localai.turns import MAX_LOG_CHARS, turns_report


def _prompt(task, ms, tokens, slot=1):
    return (f"2.32.550.304 I slot print_timing: id  {slot} | task {task} | prompt eval time = "
            f"{ms:10.2f} ms / {tokens:5d} tokens (    7.81 ms per token,   127.96 tokens per second)")


def _gen(task, ms, tokens, slot=1):
    return (f"2.32.550.306 I slot print_timing: id  {slot} | task {task} |        eval time = "
            f"{ms:10.2f} ms / {tokens:5d} tokens (  142.13 ms per token,     7.04 tokens per second)")


def _release(task, n_tokens, slot=1):
    return f"2.32.550.833 I slot      release: id  {slot} | task {task} | stop processing: n_tokens = {n_tokens}, truncated = 0"


LOG = "\n".join([
    _prompt(1, 10_000, 1000, slot=0), _gen(1, 20_000, 100, slot=0), _release(1, 1100, slot=0),
    _prompt(2, 1_000, 100, slot=1), _gen(2, 200_000, 1000, slot=1), _release(2, 2100, slot=1),
    _prompt(3, 5_000, 500, slot=0), _gen(3, 5_000, 50, slot=0), _release(3, 1650, slot=0),
]) + "\n"


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / "cluster.env"
    path.write_text("")
    return path


def test_report_has_summary_slowest_turns_and_per_slot_summaries():
    report = turns_report(LOG, top=2)

    assert report["summary"]["turns"] == 3
    assert report["summary"]["gen_tokens"] == 1150
    assert [t["task"] for t in report["slowest"]] == [2, 1]
    assert report["slowest"][0] == {"task": 2, "slot": 1, "context_tokens": 2100, "prefill_tokens": 100,
                                    "prefill_s": 1.0, "gen_tokens": 1000, "gen_s": 200.0, "gen_tps": 5.0,
                                    "total_s": 201.0}
    assert sorted(report["by_slot"]) == ["0", "1"]
    assert report["by_slot"]["0"]["turns"] == 2 and report["by_slot"]["0"]["gen_tokens"] == 150
    assert report["by_slot"]["1"]["max_context"] == 2100


def test_report_of_a_log_without_turns_is_empty_not_an_error():
    report = turns_report("nothing here\n", top=5)

    assert report["summary"]["turns"] == 0
    assert report["slowest"] == [] and report["by_slot"] == {}


def test_slowest_ties_keep_log_order():
    log = "\n".join([_prompt(7, 1000, 10), _gen(7, 1000, 10), _prompt(8, 1000, 10), _gen(8, 1000, 10)])
    assert [t["task"] for t in turns_report(log, top=5)["slowest"]] == [7, 8]


def test_cli_prints_the_report_for_a_log_file(capsys, env_file, tmp_path):
    log = tmp_path / "node.log"
    log.write_text(LOG)

    code, out = _main(capsys, "--env-file", str(env_file), "turns", "--log", str(log), "--top", "1")

    assert code == 0
    assert out["status"] == "ok"
    assert out["log"] == str(log)
    assert [t["task"] for t in out["slowest"]] == [2]
    assert out["summary"]["turns"] == 3


def test_cli_default_top_is_five(capsys, env_file, tmp_path):
    log = tmp_path / "node.log"
    log.write_text("\n".join(f"{_prompt(i, 1000, 10)}\n{_gen(i, 1000 + i, 10)}" for i in range(8)))

    _, out = _main(capsys, "--env-file", str(env_file), "turns", "--log", str(log))

    assert len(out["slowest"]) == 5


def test_cli_missing_file_is_an_input_error(capsys, env_file, tmp_path):
    code, out = _main(capsys, "--env-file", str(env_file), "turns", "--log", str(tmp_path / "nope.log"))

    assert code == 2
    assert out["status"] == "error" and "--log" in out["error"]


@pytest.mark.parametrize("top", ["0", "51", "-3"])
def test_cli_rejects_top_out_of_range(capsys, env_file, tmp_path, top):
    log = tmp_path / "node.log"
    log.write_text(LOG)

    code, out = _main(capsys, "--env-file", str(env_file), "turns", "--log", str(log), "--top", top)

    assert code == 2 and "--top" in out["error"]


def test_cli_tolerates_binary_junk_and_reads_only_the_head(capsys, env_file, tmp_path):
    log = tmp_path / "node.log"
    head = (LOG + "\n").encode() + b"\xff\xfe\x00junk\n"
    tail = ("\n" + _prompt(99, 1000, 10) + "\n" + _gen(99, 1000, 10) + "\n").encode()
    log.write_bytes(head + b"x" * MAX_LOG_CHARS + tail)

    code, out = _main(capsys, "--env-file", str(env_file), "turns", "--log", str(log))

    assert code == 0
    assert out["summary"]["turns"] == 3
