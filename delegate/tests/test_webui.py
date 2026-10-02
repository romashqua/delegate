import http.client
import json
import threading
import time

import pytest

from conftest import write_cluster_env
from localai import webui
from localai.config import load_config
from localai.state import RunRequest, RunState, Target, save_state


TOKEN = "t" * 43


@pytest.fixture
def server(tmp_path):
    cfg = load_config(write_cluster_env(tmp_path, "127.0.0.1:1", "127.0.0.1:2"))
    httpd = webui.build_server(cfg, 0, token=TOKEN)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _get(server, path, method="GET", host=None, token=TOKEN, extra=None):
    port = server.server_address[1]
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    headers = {"Host": host or f"127.0.0.1:{port}", **(extra or {})}
    if token is not None:
        headers["X-Delegate-Token"] = token
    conn.request(method, path, headers=headers)
    response = conn.getresponse()
    body = response.read()
    conn.close()
    return response, body


def _save_run(run_id="20261002-120000-abcdef", status="ok"):
    request = RunRequest("/repo", "# Кэш\nдетали", ("a.py",), (), None, "small", "auto", "auto", 1, "session",
                         "session", 60)
    started = time.time() - 60
    save_state(RunState(
        run_id, request, "b", "/wt", "base", "main", "head", "g", Target("mac", "m"), None, (), None, (), (), (), (),
        "done", status, None, None, started, started + 30,
    ))


def test_index_and_assets_are_served_with_strict_csp(server):
    response, body = _get(server, "/")

    assert response.status == 200
    assert response.getheader("Content-Type") == "text/html; charset=utf-8"
    assert "default-src 'self'" in response.getheader("Content-Security-Policy")
    assert response.getheader("X-Content-Type-Options") == "nosniff"
    assert b'src="app.js"' in body
    for path, kind in (("/app.js", "text/javascript"), ("/app.css", "text/css")):
        asset, _ = _get(server, path)
        assert asset.status == 200 and asset.getheader("Content-Type").startswith(kind)


def test_stats_endpoint_returns_report_for_period(server):
    _save_run()

    response, body = _get(server, "/api/stats?since=7")

    report = json.loads(body)
    assert response.status == 200 and response.getheader("Content-Type") == "application/json; charset=utf-8"
    assert report["since_days"] == 7 and report["runs"] == 1 and report["workers"]["mac"]["runs"] == 1
    assert len(report["daily"]) == 1


def test_runs_endpoint_filters_by_exact_repo(server):
    _save_run()

    _, body = _get(server, "/api/runs?since=30&repo=%2Frepo")
    _, other = _get(server, "/api/runs?repo=%2Fnope")

    assert [r["title"] for r in json.loads(body)["runs"]] == ["Кэш"]
    assert json.loads(other)["runs"] == [] and json.loads(other)["repos"] == ["/repo"]


def test_live_endpoint_reports_backends_slots_and_active_runs(server):
    response, body = _get(server, "/api/live")

    live = json.loads(body)
    assert response.status == 200
    assert [b["name"] for b in live["backends"]] == ["mac", "lenovo"]
    mac = live["backends"][0]
    assert mac["healthy"] is False and mac["model"] == "qwen3.8-27b"
    assert mac["slots"]["worker"] == {"busy": 0, "total": 1}
    assert live["runs"] == []


@pytest.mark.parametrize("query", ["since=0", "since=366", "since=abc", "since=-1", "since=%C2%B2", "since=" + "9" * 5000])
def test_invalid_period_is_rejected_with_json_error(server, query):
    for route in ("/api/stats", "/api/runs"):
        response, body = _get(server, f"{route}?{query}")
        assert response.status == 400 and "since" in json.loads(body)["error"]


def test_foreign_host_header_is_refused(server):
    response, _ = _get(server, "/api/stats", host="evil.example:80")

    assert response.status == 403


def test_localhost_host_header_is_accepted(server):
    response, _ = _get(server, "/", host=f"localhost:{server.server_address[1]}")

    assert response.status == 200


def test_unknown_path_is_404_and_writes_are_405(server):
    missing, _ = _get(server, "/../state.json")
    post, _ = _get(server, "/api/stats", method="POST")

    assert missing.status == 404
    assert post.status == 405


def test_server_binds_only_loopback(server):
    assert server.server_address[0] == "127.0.0.1"


def test_busy_port_is_a_delegate_error(server, tmp_path):
    cfg = load_config(write_cluster_env(tmp_path, "127.0.0.1:1"))

    with pytest.raises(webui.DelegateError, match="порт"):
        webui.build_server(cfg, server.server_address[1])


def test_internal_error_is_json_500_and_server_keeps_serving(server, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(webui, "stats_report", broken)

    failed, body = _get(server, "/api/stats")
    after, _ = _get(server, "/")

    assert failed.status == 500 and json.loads(body)["error"] == "RuntimeError"
    assert after.status == 200


def test_serve_stops_cleanly_on_signal(tmp_path, monkeypatch):
    cfg = load_config(write_cluster_env(tmp_path, "127.0.0.1:1"))
    opened = []

    def interrupted(self, poll_interval=0.5):
        raise webui.Interrupted("SIGINT")

    monkeypatch.setattr(webui.DashboardServer, "serve_forever", interrupted)
    monkeypatch.setattr(webui.webbrowser, "open", opened.append)

    report = webui.serve(cfg, 0, open_browser=True)

    assert report["status"] == "ok" and report["stopped"] is True
    assert report["url"].startswith("http://127.0.0.1:") and "#" not in report["url"]
    assert len(opened) == 1 and opened[0].startswith(report["url"] + "#token=")


@pytest.mark.parametrize("token", [None, "", "wrong", TOKEN + "x"])
def test_api_requires_the_launch_token(server, token):
    response, body = _get(server, "/api/runs", token=token)

    assert response.status == 401 and "token" in json.loads(body)["error"]


def test_static_files_need_no_token_so_the_page_can_load(server):
    response, _ = _get(server, "/app.js", token=None)

    assert response.status == 200


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_requests_from_other_sites_are_refused(server, site):
    for path in ("/api/live", "/app.js"):
        response, _ = _get(server, path, extra={"Sec-Fetch-Site": site})
        assert response.status == 403


@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_own_page_and_typed_url_are_allowed(server, site):
    response, _ = _get(server, "/api/stats", extra={"Sec-Fetch-Site": site})

    assert response.status == 200
    assert response.getheader("Cross-Origin-Resource-Policy") == "same-origin"


def test_build_server_generates_a_random_token_when_none_given(tmp_path):
    cfg = load_config(write_cluster_env(tmp_path, "127.0.0.1:1"))
    first, second = webui.build_server(cfg, 0), webui.build_server(cfg, 0)
    try:
        assert len(first.token) >= 40 and first.token != second.token
    finally:
        first.server_close()
        second.server_close()


def test_bare_host_is_accepted_only_on_port_80(tmp_path, server):
    cfg = load_config(write_cluster_env(tmp_path, "127.0.0.1:1"))
    handler = webui._handler(cfg, TOKEN)

    assert webui._allowed_hosts(80) == {"127.0.0.1:80", "localhost:80", "127.0.0.1", "localhost"}
    assert "127.0.0.1" not in webui._allowed_hosts(8765)
    response, _ = _get(server, "/", host="127.0.0.1")
    assert response.status == 403 and handler is not None


def test_live_reports_are_serialised(server, monkeypatch):
    active, overlaps = [], []

    def slow_ps(cfg):
        overlaps.append(len(active))
        active.append(1)
        time.sleep(0.2)
        active.pop()
        return {"status": "ok", "runs": [], "slots": {"mac": {}, "lenovo": {}}}

    monkeypatch.setattr(webui, "ps_report", slow_ps)
    threads = [threading.Thread(target=_get, args=(server, "/api/live")) for _ in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert overlaps == [0, 0, 0]
