import socket
import threading
from pathlib import Path

import pytest

from localai.config import Backend
from localai.jsonscan import json_objects
from localai.review import FORMAT_ISSUE, cross_review, parse_verdict


def _backend(url):
    return Backend("lenovo", url, "qwen3.8-flash-next", Path("/k"), False, "/health")


def test_json_objects_scans_every_brace():
    text = 'noise {bad json} then {"a": {"b": 1}} and {"c": 2} trailing {'

    assert list(json_objects(text)) == [{"a": {"b": 1}}, {"b": 1}, {"c": 2}]


def test_parse_verdict_reads_plain_json():
    assert parse_verdict('{"verdict": "fix", "issues": ["calc.py: wrong sign"]}') == ("fix", ("calc.py: wrong sign",))


def test_parse_verdict_after_prose_and_schema_echo():
    text = 'Format: {"verdict": "ok" | "fix"}\nThinking {x}...\n```json\n{"verdict": "ok", "issues": []}\n```'

    assert parse_verdict(text) == ("ok", ())


def test_parse_verdict_uses_last_valid_object():
    text = '{"verdict": "ok", "issues": []} wait, actually {"verdict": "fix", "issues": ["a"]}'

    assert parse_verdict(text) == ("fix", ("a",))


@pytest.mark.parametrize(
    "text",
    ["I think it is fine", "", '{"verdict": "maybe"}', '{"verdict": "ok", "issues": "x"}', "{\"verdict\": \"ok\""],
)
def test_unparseable_reply_is_never_approval(text):
    """Regression (HANDOFF MEDIUM 7): unknown verdicts used to count as approval."""
    assert parse_verdict(text) is None


def test_parse_verdict_caps_issue_count_and_length():
    many = '{"verdict": "fix", "issues": [' + ",".join(f'"{"x" * 900}"' for _ in range(20)) + "]}"

    verdict, issues = parse_verdict(many)

    assert verdict == "fix" and len(issues) == 7 and all(len(i) <= 400 for i in issues)


def test_cross_review_posts_anthropic_messages_with_bearer(fake_backend):
    server = fake_backend('{"verdict": "fix", "issues": ["missing None check"]}')

    review = cross_review(_backend(server.url), "secret-key", "SPEC", "DIFF", "прошли", timeout_s=10)

    assert (review.verdict, review.issues, review.backend, review.model) == (
        "fix", ("missing None check",), "lenovo", "qwen3.8-flash-next")
    request = server.posts()[0]
    headers = {name.lower(): value for name, value in request["headers"].items()}
    assert request["path"] == "/v1/messages"
    assert headers["authorization"] == "Bearer secret-key"
    assert headers["anthropic-version"] == "2023-06-01"
    body = request["body"]
    assert body["model"] == "qwen3.8-flash-next" and body["max_tokens"] > 0 and body["system"]
    content = body["messages"][0]["content"]
    assert "SPEC" in content and "DIFF" in content and "прошли" in content


def test_reviewer_http_error_and_garbage_are_errors(fake_backend, dead_host_port):
    failing = fake_backend(500)
    garbage = fake_backend("looks fine to me")

    assert cross_review(_backend(failing.url), "k", "S", "D", "", timeout_s=5).verdict == "error"
    assert cross_review(_backend(garbage.url), "k", "S", "D", "", timeout_s=5).verdict == "error"
    assert cross_review(_backend(f"http://{dead_host_port}"), "k", "S", "D", "", timeout_s=2).verdict == "error"


@pytest.fixture
def truncating_server():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(1)

    def serve():
        conn, _ = sock.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 500\r\n\r\n{\"content\"")
        conn.close()

    threading.Thread(target=serve, daemon=True).start()
    yield f"http://127.0.0.1:{sock.getsockname()[1]}"
    sock.close()


def test_incomplete_read_is_an_error_not_a_traceback(truncating_server):
    """Regression (HANDOFF MEDIUM 8): http.client.IncompleteRead escaped as a traceback."""
    review = cross_review(_backend(truncating_server), "k", "S", "D", "", timeout_s=5)

    assert review.verdict == "error"


def test_rate_limited_review_is_retried(fake_backend, monkeypatch):
    from localai import review as review_module

    monkeypatch.setattr(review_module.time, "sleep", lambda seconds: None)
    server = fake_backend('{"verdict": "ok", "issues": []}')
    server.replies = [429, 503]

    result = cross_review(_backend(server.url), "k", "S", "D", "", timeout_s=5)

    assert result.verdict == "ok"
    assert len(server.posts()) == 3


def test_persistent_rate_limit_is_an_error(fake_backend, monkeypatch):
    from localai import review as review_module

    monkeypatch.setattr(review_module.time, "sleep", lambda seconds: None)
    server = fake_backend(429)

    assert cross_review(_backend(server.url), "k", "S", "D", "", timeout_s=5).verdict == "error"


def test_malformed_verdict_is_asked_once_more(fake_backend):
    server = fake_backend("looks fine to me")
    server.replies = ["looks fine to me", '{"verdict": "fix", "issues": ["a.py: bug"]}']

    review = cross_review(_backend(server.url), "k", "SPEC", "DIFF", "", timeout_s=5)

    assert (review.verdict, review.issues) == ("fix", ("a.py: bug",))
    first, second = server.posts()
    assert len(first["body"]["messages"]) == 1
    assert second["body"]["messages"][0] == first["body"]["messages"][0]
    assert second["body"]["messages"][-1]["role"] == "user" and "JSON" in second["body"]["messages"][-1]["content"]


def test_verdict_malformed_twice_is_a_format_error_after_exactly_two_requests(fake_backend):
    server = fake_backend("no json here")

    review = cross_review(_backend(server.url), "k", "S", "D", "", timeout_s=5)

    assert review.verdict == "error" and review.issues == (FORMAT_ISSUE,)
    assert len(server.posts()) == 2


def test_valid_verdict_is_not_asked_twice_and_http_errors_are_not_format_errors(fake_backend):
    good, failing = fake_backend('{"verdict": "ok", "issues": []}'), fake_backend(500)

    ok = cross_review(_backend(good.url), "k", "S", "D", "", timeout_s=5)
    broken = cross_review(_backend(failing.url), "k", "S", "D", "", timeout_s=5)

    assert ok.verdict == "ok" and len(good.posts()) == 1
    assert broken.verdict == "error" and FORMAT_ISSUE not in broken.issues and len(failing.posts()) == 1
