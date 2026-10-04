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


def test_worker_runs_only_the_acceptance_command_and_skips_sandbox_failures():
    text = worker_system(("a.py",), ("t.py",), "pytest -q t.py")

    assert "never the whole test suite" in text
    assert "do not investigate them" in text


def test_worker_reads_scope_files_together_and_avoids_env_prefixed_commands():
    text = worker_system(("a.py", "b.py"), (), None)

    assert "in one turn" in text
    assert "VAR=value" in text


def test_worker_summary_is_short():
    text = worker_system(("a.py",), (), "pytest -q")

    assert "at most 5 lines" in text
