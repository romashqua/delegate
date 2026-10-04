"""The worker's system prompt: scope, read-only files and how to treat test results."""
from localai.prompts import worker_system


def test_worker_with_tests_is_told_sandbox_blocks_sockets_and_delegate_reruns_tests():
    text = worker_system(("a.py",), ("t.py",), "pytest -q")

    assert "Run the acceptance tests with `pytest -q`" in text
    assert "127.0.0.1" in text and "PermissionError" in text
    assert "outside the sandbox" in text


def test_worker_without_tests_gets_no_sandbox_note():
    text = worker_system(("a.py",), (), None)

    assert "There is no test command" in text and "PermissionError" not in text
