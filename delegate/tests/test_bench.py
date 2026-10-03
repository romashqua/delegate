"""Acceptance tests for `delegate bench`: the same code prompt to every local llama-server, its timings back."""
import json
import math
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pytest

from conftest import write_cluster_env
from localai import cli, commands
from localai.bench import BENCH_TIMEOUT_S, IM_END, IM_START, bench_node, bench_prompt, parse_timings, summarize_runs
from localai.config import Backend
from localai.errors import DelegateError

TIMINGS = {"prompt_n": 1747, "prompt_per_second": 111.734, "predicted_n": 512, "predicted_per_second": 10.613}
MTP_TIMINGS = {**TIMINGS, "draft_n": 349, "draft_n_accepted": 336}


class _Llama(BaseHTTPRequestHandler):
    def do_GET(self):
        self._send({"status": "ok"})

    def do_POST(self):
        server = self.server
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
        server.posts.append({"path": self.path, "headers": dict(self.headers), "body": body})
        reply = server.replies.pop(0) if server.replies else server.reply
        if isinstance(reply, int):
            self._send({"error": "boom"}, reply)
        else:
            self._send(reply)

    def _send(self, payload, code=200):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


@pytest.fixture
def llama():
    servers = []

    def start(reply=None, replies=()):
        server = ThreadingHTTPServer(("127.0.0.1", 0), _Llama)
        server.reply = reply if reply is not None else {"content": "def test(): pass", "timings": TIMINGS}
        server.replies = list(replies)
        server.posts = []
        server.host_port = f"127.0.0.1:{server.server_address[1]}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return server

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def idle(monkeypatch):
    def summary(backends):
        return {b.name: {"worker": {"busy": 0, "total": 1}, "review": {"busy": 0, "total": 1}} for b in backends}
    monkeypatch.setattr(commands, "occupancy", lambda cfg: SimpleNamespace(summary=summary))


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


def _backend(server, name="mac"):
    return Backend(name=name, base_url=f"http://{server.host_port}", model="qwen3.8-27b", key_file=None,
                   cloud=False, health_path="/health")


# --- bench_prompt ---------------------------------------------------------------------------------------------

def test_prompt_is_deterministic_qwen_chat_with_the_turns_module():
    prompt = bench_prompt()

    assert prompt == bench_prompt()
    assert (IM_START, IM_END) == ("<|im_" + "start|>", "<|im_" + "end|>")
    assert prompt.startswith(f"{IM_START}user\n")
    assert prompt.endswith(f"{IM_END}\n{IM_START}assistant\n<think>\n\n</think>\n\n")
    assert "def parse_turns" in prompt


# --- parse_timings ------------------------------------------------------------------------------------------

def test_parse_timings_without_draft():
    assert parse_timings({"timings": TIMINGS}) == {
        "prompt_n": 1747, "prefill_tps": 111.73, "gen_n": 512, "gen_tps": 10.61,
        "draft_n": None, "draft_accepted": None, "draft_rate": None,
    }


def test_parse_timings_with_mtp_draft():
    result = parse_timings({"timings": MTP_TIMINGS})

    assert (result["draft_n"], result["draft_accepted"], result["draft_rate"]) == (349, 336, 0.963)


def test_parse_timings_zero_drafts_have_no_rate():
    assert parse_timings({"timings": {**TIMINGS, "draft_n": 0, "draft_n_accepted": 0}})["draft_rate"] is None


def test_parse_timings_does_not_mutate_reply():
    reply = {"timings": dict(MTP_TIMINGS)}

    parse_timings(reply)

    assert reply == {"timings": MTP_TIMINGS}


@pytest.mark.parametrize("reply", [
    None, [], "text", {}, {"timings": None}, {"timings": []},
    {"timings": {k: v for k, v in TIMINGS.items() if k != "predicted_per_second"}},
    {"timings": {**TIMINGS, "predicted_per_second": "fast"}},
    {"timings": {**TIMINGS, "predicted_per_second": True}},
    {"timings": {**TIMINGS, "predicted_per_second": -1.0}},
    {"timings": {**TIMINGS, "prompt_per_second": math.inf}},
    {"timings": {**TIMINGS, "prompt_per_second": math.nan}},
    {"timings": {**TIMINGS, "draft_n": "many", "draft_n_accepted": 3}},
])
def test_parse_timings_rejects_malformed_replies(reply):
    with pytest.raises(DelegateError, match="timings"):
        parse_timings(reply)


# --- summarize_runs -----------------------------------------------------------------------------------------

def test_summarize_runs_takes_medians():
    runs = [parse_timings({"timings": {**MTP_TIMINGS, "predicted_per_second": v}}) for v in (10.0, 12.0, 8.0)]

    assert summarize_runs(runs) == {"runs": 3, "gen_tps": 10.0, "prefill_tps": 111.73, "draft_rate": 0.963}


def test_summarize_runs_without_drafts_has_no_rate():
    assert summarize_runs([parse_timings({"timings": TIMINGS})])["draft_rate"] is None


def test_summarize_runs_rejects_empty():
    with pytest.raises(ValueError):
        summarize_runs([])


# --- bench_node ---------------------------------------------------------------------------------------------

def test_bench_node_sends_fixed_prompt_with_key_and_collects_runs(llama):
    server = llama()

    result = bench_node(_backend(server), "secret-key", gen=64, runs=2, timeout=10)

    assert result["node"] == "mac" and result["model"] == "qwen3.8-27b"
    assert len(result["results"]) == 2 and result["runs"] == 2 and result["gen_tps"] == 10.61
    assert [p["path"] for p in server.posts] == ["/completion", "/completion"]
    post = server.posts[0]
    assert post["headers"]["Authorization"] == "Bearer secret-key"
    assert post["body"] == {"prompt": bench_prompt(), "n_predict": 64, "temperature": 0, "cache_prompt": False}


def test_bench_node_reports_http_error_without_raising_or_leaking_key(llama):
    server = llama(reply=500)

    result = bench_node(_backend(server), "secret-key", gen=64, runs=1, timeout=10)

    assert "error" in result and "gen_tps" not in result
    assert "secret-key" not in json.dumps(result)


def test_bench_node_reports_bad_timings_as_error(llama):
    server = llama(reply={"content": "x"})

    result = bench_node(_backend(server), "k", gen=64, runs=1, timeout=10)

    assert "timings" in result["error"]


def test_bench_node_reports_dead_node_as_error(dead_host_port):
    backend = Backend(name="lenovo", base_url=f"http://{dead_host_port}", model="m", key_file=None,
                      cloud=False, health_path="/health")

    assert "error" in bench_node(backend, "k", gen=64, runs=1, timeout=2)


def test_timeout_constant():
    assert BENCH_TIMEOUT_S == 900


# --- delegate bench -----------------------------------------------------------------------------------------

def test_cli_benches_every_local_node(tmp_path, capsys, llama, idle):
    mac, lenovo = llama(), llama(reply={"timings": MTP_TIMINGS})
    env = write_cluster_env(tmp_path, mac.host_port, lenovo.host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--gen", "32", "--runs", "1")

    assert code == 0 and out["status"] == "ok" and (out["gen"], out["runs"]) == (32, 1)
    assert [n["node"] for n in out["nodes"]] == ["mac", "lenovo"]
    assert out["nodes"][1]["draft_rate"] == 0.963
    assert mac.posts[0]["body"]["n_predict"] == 32
    assert "local-secret-key" not in json.dumps(out)


def test_cli_node_filter(tmp_path, capsys, llama, idle):
    mac, lenovo = llama(), llama()
    env = write_cluster_env(tmp_path, mac.host_port, lenovo.host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--node", "lenovo", "--runs", "1")

    assert code == 0 and [n["node"] for n in out["nodes"]] == ["lenovo"]
    assert mac.posts == [] and len(lenovo.posts) == 1


def test_cli_defaults(tmp_path, capsys, llama, idle):
    mac = llama()
    env = write_cluster_env(tmp_path, mac.host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench")

    assert code == 0 and (out["gen"], out["runs"]) == (256, 2) and len(mac.posts) == 2


def test_cli_unknown_node_is_input_error(tmp_path, capsys, llama, idle):
    env = write_cluster_env(tmp_path, llama().host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--node", "nvidia")

    assert code == 2 and out["status"] == "error" and "--node" in out["error"] and "nvidia" in out["error"]


@pytest.mark.parametrize(("flag", "value"), [("--gen", "15"), ("--gen", "2049"), ("--runs", "0"), ("--runs", "6")])
def test_cli_rejects_out_of_range(tmp_path, capsys, llama, idle, flag, value):
    server = llama()
    env = write_cluster_env(tmp_path, server.host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", flag, value)

    assert code == 2 and flag in out["error"] and server.posts == []


def test_cli_skips_busy_node_unless_forced(tmp_path, capsys, llama, monkeypatch):
    mac, lenovo = llama(), llama()
    env = write_cluster_env(tmp_path, mac.host_port, lenovo.host_port)

    def summary(backends):
        busy = {"mac": 1}
        return {b.name: {"worker": {"busy": busy.get(b.name, 0), "total": 1}, "review": {"busy": 0, "total": 1}}
                for b in backends}
    monkeypatch.setattr(commands, "occupancy", lambda cfg: SimpleNamespace(summary=summary))

    code, out = _main(capsys, "--env-file", str(env), "bench", "--runs", "1")

    assert code == 0 and "skipped" in out["nodes"][0] and "gen_tps" in out["nodes"][1]
    assert mac.posts == []

    code, out = _main(capsys, "--env-file", str(env), "bench", "--runs", "1", "--force")

    assert code == 0 and "gen_tps" in out["nodes"][0] and len(mac.posts) == 1


def test_cli_all_nodes_failed_is_error(tmp_path, capsys, llama, idle):
    env = write_cluster_env(tmp_path, llama(reply=500).host_port)

    code, out = _main(capsys, "--env-file", str(env), "bench", "--runs", "1")

    assert code == 1 and out["status"] == "error" and "error" in out["nodes"][0]
