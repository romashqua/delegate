"""Acceptance tests for the bench history: every measured `delegate bench` appends a short record to
bench.jsonl (owner-only), `bench_history` reads it newest first, and the panel serves it at /api/bench."""
import json
import stat
from types import SimpleNamespace

import pytest

from conftest import write_cluster_env
from localai import bench, cli, commands
from localai.bench import HISTORY_LIMIT, MAX_HISTORY_BYTES, bench_history, record_bench
from localai.paths import bench_log, state_root
from test_bench import MTP_TIMINGS, idle, llama  # noqa: F401  (fixtures)
from test_webui import _get, server  # noqa: F401  (fixture)

REPORT = {
    "status": "ok", "gen": 256, "runs": 2,
    "nodes": [
        {"node": "mac", "model": "qwen3.8-27b", "results": [{"gen_tps": 10.5}], "runs": 2, "gen_tps": 10.47,
         "prefill_tps": 105.61, "draft_rate": 0.901},
        {"node": "lenovo", "model": "qwen3.8-flash-next", "skipped": "занят"},
        {"node": "x", "model": "m", "error": "timed out"},
    ],
}


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def test_bench_log_lives_in_state_root():
    assert bench_log() == state_root() / "bench.jsonl"


def test_constants():
    assert (HISTORY_LIMIT, MAX_HISTORY_BYTES) == (50, 1_000_000)


def test_record_bench_appends_one_short_owner_only_line():
    record_bench(REPORT, 1791070000.5)

    lines = bench_log().read_text().splitlines()
    assert len(lines) == 1
    assert json.loads(lines[0]) == {
        "at": 1791070000.5, "gen": 256, "runs": 2,
        "nodes": [
            {"node": "mac", "model": "qwen3.8-27b", "gen_tps": 10.47, "prefill_tps": 105.61, "draft_rate": 0.901},
            {"node": "lenovo", "model": "qwen3.8-flash-next", "skipped": "занят"},
            {"node": "x", "model": "m", "error": "timed out"},
        ],
    }
    assert stat.S_IMODE(bench_log().stat().st_mode) == 0o600


def test_record_bench_does_not_mutate_report():
    before = json.dumps(REPORT, sort_keys=True)

    record_bench(REPORT, 1.0)

    assert json.dumps(REPORT, sort_keys=True) == before


def test_history_is_newest_first_and_limited():
    for at in range(5):
        record_bench(REPORT, float(at))

    assert [r["at"] for r in bench_history(3)] == [4.0, 3.0, 2.0]
    assert [r["at"] for r in bench_history()] == [4.0, 3.0, 2.0, 1.0, 0.0]


def test_history_without_file_is_empty():
    assert bench_history() == []


def test_history_skips_corrupt_and_non_object_lines():
    record_bench(REPORT, 1.0)
    with bench_log().open("a") as log:
        log.write("{not json\n[1, 2]\n\"text\"\n\n")
    record_bench(REPORT, 2.0)

    assert [r["at"] for r in bench_history()] == [2.0, 1.0]


def test_history_reads_only_the_tail_of_a_huge_file():
    record_bench(REPORT, 1.0)
    with bench_log().open("a") as log:
        log.write(("x" * 999 + "\n") * (MAX_HISTORY_BYTES // 1000 + 10))
    record_bench(REPORT, 2.0)

    assert [r["at"] for r in bench_history()] == [2.0]


def test_cli_bench_records_a_measured_run(tmp_path, capsys, llama, idle):  # noqa: F811
    mac = llama(reply={"timings": MTP_TIMINGS})
    env = write_cluster_env(tmp_path, mac.host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--runs", "1")

    assert code == 0 and "history_error" not in out
    [record] = bench_history()
    assert record["nodes"][0]["node"] == "mac" and record["nodes"][0]["draft_rate"] == 0.963
    assert record["gen"] == 256 and record["runs"] == 1


def test_cli_bench_does_not_record_when_nothing_was_measured(tmp_path, capsys, llama, idle):  # noqa: F811
    env = write_cluster_env(tmp_path, llama(reply=500).host_port)

    code, _ = _main(capsys, "--env-file", str(env), "bench", "--runs", "1")

    assert code == 1 and bench_history() == []


def test_cli_bench_survives_a_history_write_error(tmp_path, capsys, llama, idle, monkeypatch):  # noqa: F811
    env = write_cluster_env(tmp_path, llama().host_port)

    def broken(report, now):
        raise OSError("disk full")
    monkeypatch.setattr(commands, "record_bench", broken)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--runs", "1")

    assert code == 0 and out["status"] == "ok" and "disk full" in out["history_error"]


def test_panel_serves_history_newest_first(server):  # noqa: F811
    record_bench(REPORT, 1.0)
    record_bench(REPORT, 2.0)

    response, body = _get(server, "/api/bench")

    payload = json.loads(body)
    assert response.status == 200
    assert [r["at"] for r in payload["history"]] == [2.0, 1.0]


def test_panel_history_needs_the_token(server):  # noqa: F811
    response, _ = _get(server, "/api/bench", token=None)

    assert response.status in (401, 403)


def test_panel_history_is_capped(server, monkeypatch):  # noqa: F811
    monkeypatch.setattr(bench, "HISTORY_LIMIT", 2)
    for at in range(4):
        record_bench(REPORT, float(at))

    _, body = _get(server, "/api/bench")

    assert [r["at"] for r in json.loads(body)["history"]] == [3.0, 2.0]
