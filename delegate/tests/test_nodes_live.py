import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from localai.config import Backend
from localai.nodes_live import (LiveSampler, NodeSample, SlotSample, fetch_node, node_view, parse_mtplx_snapshot,
                                parse_omlx_status, parse_slots)


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        server = self.server
        server.requests.append({"path": self.path, "auth": self.headers.get("Authorization")})
        if self.path == "/slots":
            body = server.slots_payload
            self._send(body if not isinstance(body, int) else {"error": "boom"}, 200 if not isinstance(body, int) else body)
        elif self.path == "/v1/mtplx/snapshot" and server.snapshot is not None:
            self._send(server.snapshot)
        elif self.path == "/api/status" and server.status is not None:
            self._send(server.status)
        else:
            self._send({"error": "not found"}, 404)

    def _send(self, payload, code=200):
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class SlotsServer(ThreadingHTTPServer):
    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.slots_payload = []
        self.snapshot = None
        self.status = None
        self.requests = []

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def slots_server():
    server = SlotsServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield server
    server.shutdown()
    server.server_close()


def _key(tmp_path, value="gw-key-123"):
    path = tmp_path / "key"
    path.write_text(value)
    path.chmod(0o600)
    return path


def _backend(name, url, key_file=None, cloud=False):
    return Backend(name, url, f"model-{name}", key_file or Path("/nonexistent"), cloud, "/health")


def _dead_host_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return f"127.0.0.1:{port}"


def _slot(id=0, task=2851, decoded=38, processing=True):
    return SlotSample(id, 65536, processing, task, decoded)


def test_parse_slots_all_next_token_shapes():
    payload = [
        {"id": 0, "n_ctx": 65536, "is_processing": True, "id_task": 2851,
         "next_token": [{"has_next_token": True, "n_remain": 31962, "n_decoded": 38}]},
        {"id": 1, "n_ctx": 8192, "is_processing": True, "id_task": 7, "next_token": {"n_decoded": 5}},
        {"id": 2, "n_ctx": 8192, "is_processing": False, "id_task": None, "next_token": None},
        {"id": 3, "n_ctx": 8192, "is_processing": False},
        {"id": 4, "n_ctx": 8192, "is_processing": True, "next_token": [{"n_decoded": 1}, {"n_decoded": 2}]},
    ]

    slots = parse_slots(payload)

    assert [s.decoded for s in slots] == [38, 5, 0, 0, 0]
    assert [s.task for s in slots] == [2851, 7, None, None, None]
    assert [s.id for s in slots] == [0, 1, 2, 3, 4]
    assert [s.processing for s in slots] == [True, True, False, False, True]
    assert [s.n_ctx for s in slots] == [65536, 8192, 8192, 8192, 8192]
    assert parse_slots([]) == ()


def test_parse_slots_rejects_wrong_shape():
    with pytest.raises(ValueError):
        parse_slots({"id": 0})
    with pytest.raises(ValueError):
        parse_slots([{"id": 0}, "не-объект"])
    with pytest.raises(ValueError):
        parse_slots(None)


def test_fetch_node_sends_bearer_key_and_parses_slots(slots_server, tmp_path):
    slots_server.slots_payload = [
        {"id": 0, "n_ctx": 65536, "is_processing": True, "id_task": 2851,
         "next_token": [{"has_next_token": True, "n_remain": 31962, "n_decoded": 38}]},
    ]

    sample = fetch_node(_backend("mac", slots_server.url, _key(tmp_path)))

    assert sample.ok and sample.error is None
    assert sample.backend == "mac" and sample.at > 0
    request = slots_server.requests[0]
    assert request["path"] == "/slots" and request["auth"] == "Bearer gw-key-123"
    assert sample.slots == (SlotSample(0, 65536, True, 2851, 38),)


def _in_flight(request_id="chatcmpl-abc", completion_tokens=116):
    progress = {} if completion_tokens is None else {"completion_tokens": completion_tokens, "decode_tok_s": 24.9}
    return {"request_id": request_id, "prompt_tokens": 4123, "last_progress": progress, "cancelled": False}


def test_parse_mtplx_snapshot_idle_node_is_one_free_slot():
    assert parse_mtplx_snapshot({"context_window": 65536, "in_flight": []}) == (SlotSample(0, 65536, False, None, 0),)


def test_parse_mtplx_snapshot_requests_become_busy_slots_with_stable_tasks():
    snapshot = {"context_window": 65536, "in_flight": [_in_flight(), _in_flight("chatcmpl-def", None)]}

    first, second = parse_mtplx_snapshot(snapshot), parse_mtplx_snapshot(snapshot)

    assert first == second
    assert [(s.id, s.n_ctx, s.processing, s.decoded) for s in first] == [(0, 65536, True, 116), (1, 65536, True, 0)]
    assert first[0].task is not None and first[0].task >= 0 and first[0].task != first[1].task


@pytest.mark.parametrize("payload", [
    None, [], {"in_flight": []}, {"context_window": 65536}, {"context_window": "big", "in_flight": []},
    {"context_window": 65536, "in_flight": [{"last_progress": {}}]},
    {"context_window": 65536, "in_flight": ["x"]},
])
def test_parse_mtplx_snapshot_rejects_wrong_shape(payload):
    with pytest.raises(ValueError):
        parse_mtplx_snapshot(payload)


def test_fetch_node_falls_back_to_mtplx_snapshot_when_slots_is_missing(slots_server, tmp_path):
    slots_server.slots_payload = 404
    slots_server.snapshot = {"context_window": 65536, "in_flight": [_in_flight()]}

    sample = fetch_node(_backend("mac", slots_server.url, _key(tmp_path)))

    assert sample.ok and sample.slots[0].decoded == 116 and sample.slots[0].processing
    assert [r["path"] for r in slots_server.requests] == ["/slots", "/v1/mtplx/snapshot"]
    assert all(r["auth"] == "Bearer gw-key-123" for r in slots_server.requests)


def test_parse_omlx_status_idle_node_is_one_free_slot():
    assert parse_omlx_status({"active_requests": 0, "total_completion_tokens": 744}, 122880) == (
        SlotSample(0, 122880, False, None, 0),)


def test_parse_omlx_status_active_requests_become_busy_slots_with_the_token_counter_on_the_first():
    slots = parse_omlx_status({"active_requests": 2, "total_completion_tokens": 900}, 122880)

    assert slots == (SlotSample(0, 122880, True, 0, 900), SlotSample(1, 122880, True, None, 0))


@pytest.mark.parametrize("payload", [[], {"active_requests": -1}, {"active_requests": "1"},
                                     {"active_requests": 1, "total_completion_tokens": -5}])
def test_parse_omlx_status_rejects_wrong_shape(payload):
    with pytest.raises(ValueError):
        parse_omlx_status(payload, 122880)


def test_fetch_node_falls_back_to_omlx_status_when_slots_and_mtplx_are_missing(slots_server, tmp_path):
    slots_server.slots_payload = 404
    slots_server.status = {"active_requests": 1, "total_completion_tokens": 50}
    backend = Backend("mac", slots_server.url, "m", _key(tmp_path), False, "/health", context=122880)

    sample = fetch_node(backend)

    assert sample.ok and sample.slots == (SlotSample(0, 122880, True, 0, 50),)
    assert [r["path"] for r in slots_server.requests] == ["/slots", "/v1/mtplx/snapshot", "/api/status"]
    assert all(r["auth"] == "Bearer gw-key-123" for r in slots_server.requests)


def test_fetch_node_reports_unreachable_node_without_key(slots_server, tmp_path):
    backend = _backend("lenovo", f"http://{_dead_host_port()}", _key(tmp_path, "super-secret-key-xyz"))

    sample = fetch_node(backend, timeout=1.0)

    assert not sample.ok
    assert sample.error and sample.slots == ()
    assert "super-secret-key-xyz" not in sample.error
    assert slots_server.requests == []


def test_fetch_node_http_error_is_reported(slots_server, tmp_path):
    slots_server.slots_payload = 503

    sample = fetch_node(_backend("mac", slots_server.url, _key(tmp_path)))

    assert not sample.ok and "503" in sample.error and sample.slots == ()


def test_fetch_node_missing_key_file_is_an_error(slots_server, tmp_path):
    backend = _backend("mac", slots_server.url, tmp_path / "nokey")

    sample = fetch_node(backend)

    assert not sample.ok and "ключ" in sample.error and slots_server.requests == []


def test_fetch_node_cloud_backend_never_touches_the_network(slots_server):
    backend = _backend("nvidia", slots_server.url, cloud=True)

    sample = fetch_node(backend)

    assert not sample.ok and sample.error == "облако: слотов нет" and sample.slots == ()
    assert slots_server.requests == []


def test_node_view_speed_between_two_samples():
    prev = NodeSample("mac", 1000.0, True, None, (_slot(decoded=38), _slot(id=1, task=7, decoded=0, processing=False)))
    cur = NodeSample("mac", 1001.0, True, None, (_slot(decoded=48), _slot(id=1, task=7, decoded=0, processing=False)))

    view = node_view(prev, cur)

    assert view["backend"] == "mac" and view["ok"] and view["error"] is None
    assert view["busy"] == 1
    assert view["slots"][0]["tok_s"] == 10.0 and view["slots"][1]["tok_s"] is None
    assert view["tok_s"] == 10.0
    assert view["slots"][0] == {"id": 0, "n_ctx": 65536, "processing": True, "decoded": 48, "tok_s": 10.0}


def test_node_view_no_speed_without_prev_or_failed_prev():
    cur = NodeSample("mac", 1001.0, True, None, (_slot(decoded=48),))

    assert node_view(None, cur)["slots"][0]["tok_s"] is None
    failed = NodeSample("mac", 1000.0, False, "down", (_slot(decoded=38),))
    assert node_view(failed, cur)["slots"][0]["tok_s"] is None


def test_node_view_task_change_or_idle_slot_has_no_speed():
    prev = NodeSample("mac", 1000.0, True, None, (_slot(task=2851, decoded=38), _slot(id=1, task=None, decoded=0)))
    changed = NodeSample("mac", 1001.0, True, None, (_slot(task=2852, decoded=48), _slot(id=1, task=None, decoded=0, processing=True)))

    view = node_view(prev, changed)

    assert view["slots"][0]["tok_s"] is None            # id_task сменилась
    assert view["slots"][1]["tok_s"] is None            # id_task None
    assert view["tok_s"] == 0.0 and view["busy"] == 2
    not_same_at = NodeSample("mac", 1000.0, True, None, (_slot(task=2851, decoded=48),))
    assert node_view(prev, not_same_at)["slots"][0]["tok_s"] is None
    regressed = NodeSample("mac", 1001.0, True, None, (_slot(task=2851, decoded=30),))
    assert node_view(prev, regressed)["slots"][0]["tok_s"] is None


def test_node_view_error_sample():
    view = node_view(None, NodeSample("lenovo", 0.0, False, "узел не отвечает", ()))

    assert view == {"backend": "lenovo", "ok": False, "error": "узел не отвечает", "busy": 0, "tok_s": 0.0, "slots": []}


def test_sampler_keeps_order_and_measures_speed(slots_server, tmp_path):
    backend = _backend("mac", slots_server.url, _key(tmp_path))
    slots_server.slots_payload = [{"id": 0, "n_ctx": 65536, "is_processing": True, "id_task": 1, "next_token": [{"n_decoded": 0}]}]
    other = _backend("lenovo", f"http://{_dead_host_port()}")
    sampler = LiveSampler(min_window=0.1)

    first = sampler.sample([backend, other])
    time.sleep(0.2)
    slots_server.slots_payload = [{"id": 0, "n_ctx": 65536, "is_processing": True, "id_task": 1, "next_token": [{"n_decoded": 100}]}]
    second = sampler.sample([backend, other])

    assert [v["backend"] for v in first] == ["mac", "lenovo"]
    assert first[0]["tok_s"] == 0.0 and first[1]["ok"] is False
    assert second[0]["ok"] is True
    assert second[0]["slots"][0]["tok_s"] is not None and second[0]["slots"][0]["tok_s"] > 0
    assert second[0]["tok_s"] == second[0]["slots"][0]["tok_s"]


def test_sampler_failed_poll_does_not_erase_previous():
    backend = _backend("mac", "http://127.0.0.1:9")
    polls = iter([
        NodeSample("mac", 1000.0, True, None, (_slot(decoded=10),)),
        NodeSample("mac", 0.0, False, "down", ()),
        NodeSample("mac", 1001.0, True, None, (_slot(decoded=20),)),
    ])
    sampler = LiveSampler(fetch=lambda b: next(polls))

    views = [sampler.sample([backend]) for _ in range(3)]

    assert views[0][0]["slots"][0]["tok_s"] is None      # прошлого образца ещё не было
    assert views[1][0]["ok"] is False
    assert views[2][0]["slots"][0]["tok_s"] == 10.0      # неудачный опрос не затёр первый


@pytest.mark.parametrize("payload", [
    [{"n_ctx": 8192}],                                   # no id: slots would collide on a default 0
    [{"id": None}],
    [{"id": "0"}],
    [{"id": True}],
    [{"id": 1.5}],
    [{"id": -1}],
    [{"id": 0}, {"id": 0}],                              # duplicate ids make speeds ambiguous
    [{"id": 0, "n_ctx": "big"}],
    [{"id": 0, "is_processing": "false"}],              # bool("false") would be True
    [{"id": 0, "id_task": "7"}],
])
def test_parse_slots_rejects_malformed_fields_with_value_error(payload):
    with pytest.raises(ValueError):
        parse_slots(payload)


def test_parse_slots_treats_negative_task_and_bogus_decoded_as_absent():
    payload = [
        {"id": 0, "id_task": -1, "next_token": [{"n_decoded": -5}]},
        {"id": 1, "id_task": 3, "next_token": {"n_decoded": True}},
    ]

    slots = parse_slots(payload)

    assert [(s.task, s.decoded) for s in slots] == [(None, 0), (3, 0)]


def test_fetch_node_reports_malformed_slots_as_an_error_instead_of_raising(slots_server, tmp_path):
    slots_server.slots_payload = [{"id": None, "n_ctx": 8192}]

    sample = fetch_node(_backend("mac", slots_server.url, _key(tmp_path)))

    assert not sample.ok and "id" in sample.error and sample.slots == ()


def test_fetch_node_error_text_is_one_short_line_without_the_key(monkeypatch, tmp_path):
    def leaky(url, *, headers, timeout):
        raise ValueError(f"bad\nresponse for {headers['Authorization']} " + "x" * 500)

    monkeypatch.setattr("localai.nodes_live.http_json", leaky)

    sample = fetch_node(_backend("mac", "http://127.0.0.1:9", _key(tmp_path, "super-secret-key-xyz")))

    assert not sample.ok
    assert "super-secret-key-xyz" not in sample.error and "***" in sample.error
    assert "\n" not in sample.error and len(sample.error) <= 120


def _scripted_sampler(samples, min_window=1.0):
    polls = iter(samples)
    return LiveSampler(fetch=lambda b: next(polls), min_window=min_window), _backend("mac", "http://127.0.0.1:9")


def test_sampler_keeps_the_newer_sample_when_a_slower_poll_returns_late():
    sampler, backend = _scripted_sampler([
        NodeSample("mac", 1002.0, True, None, (_slot(decoded=20),)),
        NodeSample("mac", 1001.0, True, None, (_slot(decoded=10),)),   # a concurrent tab's poll, answered late
        NodeSample("mac", 1004.0, True, None, (_slot(decoded=40),)),
    ])

    views = [sampler.sample([backend]) for _ in range(3)]

    assert views[1][0]["slots"][0]["tok_s"] is None                    # older than the stored sample
    assert views[2][0]["slots"][0]["tok_s"] == 10.0                    # (40 - 20) / (1004 - 1002)


def test_sampler_measures_speed_over_at_least_min_window_when_tabs_poll_back_to_back():
    sampler, backend = _scripted_sampler([
        NodeSample("mac", 1000.0, True, None, (_slot(decoded=0),)),
        NodeSample("mac", 1002.0, True, None, (_slot(decoded=20),)),
        NodeSample("mac", 1002.05, True, None, (_slot(decoded=22),)),  # second tab, 50 ms later
        NodeSample("mac", 1002.5, True, None, (_slot(decoded=25),)),
    ])

    views = [sampler.sample([backend]) for _ in range(4)]

    assert views[1][0]["tok_s"] == 10.0
    assert views[2][0]["tok_s"] == round(22 / 2.05, 1)                 # against 1000.0, not 2 tokens / 50 ms
    assert views[3][0]["tok_s"] == 10.0                                # 25 / 2.5, still against 1000.0
