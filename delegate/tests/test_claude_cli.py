import json
from pathlib import Path

import pytest

from localai.claude_cli import (
    architect_argv,
    architect_env,
    extract_question,
    find_claude,
    parse_reply,
    run_claude,
    worker_argv,
    worker_env,
)
from localai.config import Backend
from localai.errors import DelegateError
from localai.procs import CommandResult

SID = "0d084822-8156-450e-8e04-b90dced0f4c2"
BACKEND = Backend("mac", "http://127.0.0.1:8080", "qwen3.8-27b", Path("/k"), False, "/health")
USER_ENV = {
    "PATH": "/bin", "HOME": "/h", "LANG": "C", "GITHUB_TOKEN": "gh", "OPENAI_BASE_URL": "https://evil",
    "ANTHROPIC_API_KEY": "sk-ant", "ANTHROPIC_BASE_URL": "https://other", "CLAUDE_CODE_USE_BEDROCK": "1",
    "CLAUDE_CODE_USE_VERTEX": "1", "AWS_SECRET_ACCESS_KEY": "aws", "CLAUDE_CONFIG_DIR": "/h/.claude-work",
    "CLAUDECODE": "1", "CLAUDE_CODE_SESSION_ID": "x", "HTTPS_PROXY": "http://proxy:3128",
}


def _flag(argv, name):
    return argv[argv.index(name) + 1]


def test_worker_argv_is_isolated_and_restricted():
    argv = worker_argv("/bin/claude", Path("/cfg/settings.json"), "SYSTEM")

    assert argv[:4] == ["/bin/claude", "-p", "--output-format", "json"]
    assert "--restricted" in argv and "--strict-mcp-config" in argv and "--disable-slash-commands" in argv
    assert _flag(argv, "--settings") == "/cfg/settings.json"
    assert _flag(argv, "--tools") == "Read,Edit,Write,Glob,Grep,Bash"
    assert _flag(argv, "--permission-mode") == "dontAsk"
    assert _flag(argv, "--permission-prompts") == "none"
    assert _flag(argv, "--append-system-prompt") == "SYSTEM"
    assert "--resume" not in argv and "--bare" not in argv


def test_worker_argv_resumes_session_by_validated_id():
    assert _flag(worker_argv("c", Path("/s"), "S", resume=SID), "--resume") == SID
    with pytest.raises(DelegateError):
        worker_argv("c", Path("/s"), "S", resume="--dangerously-skip-permissions")


def test_worker_env_is_an_allowlist_pointing_at_the_backend():
    env = worker_env(USER_ENV, BACKEND, "local-key", Path("/cfg"), timeout_s=900)

    assert env["ANTHROPIC_BASE_URL"] == "http://127.0.0.1:8080"
    assert env["ANTHROPIC_AUTH_TOKEN"] == "local-key"
    assert env["CLAUDE_CONFIG_DIR"] == "/cfg"
    for name in ("ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
                 "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[name] == "qwen3.8-27b"
    assert env["CLAUDE_CODE_ATTRIBUTION_HEADER"] == "0"
    assert env["DISABLE_TELEMETRY"] == env["DISABLE_AUTOUPDATER"] == env["DISABLE_ERROR_REPORTING"] == "1"
    assert env["API_TIMEOUT_MS"] == "900000"
    for leaked in ("GITHUB_TOKEN", "OPENAI_BASE_URL", "ANTHROPIC_API_KEY", "AWS_SECRET_ACCESS_KEY",
                   "CLAUDE_CODE_USE_BEDROCK", "CLAUDECODE", "HTTPS_PROXY"):
        assert leaked not in env
    assert env["PATH"] == "/bin" and env["HOME"] == "/h"
    assert "CLAUDE_CODE_AUTO_COMPACT_WINDOW" not in env


def test_worker_env_compacts_at_the_node_context_window():
    # Claude Code assumes 200k for an unknown model and overflows a 131k llama-server (s261: W26, W29)
    backend = Backend("gpu", "http://10.5.0.20:8080", "qwen3.8-27b", Path("/k"), False, "/health", context=131072)

    env = worker_env(USER_ENV, backend, "local-key", Path("/cfg"), timeout_s=900)

    assert env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] == "131072"


def test_architect_env_uses_subscription_not_api():
    env = architect_env(USER_ENV)

    assert not any(name.startswith(("ANTHROPIC_", "CLAUDE_CODE_USE_")) for name in env)
    assert env["CLAUDE_CONFIG_DIR"] == "/h/.claude-work"
    assert env["HTTPS_PROXY"] == "http://proxy:3128"
    for leaked in ("GITHUB_TOKEN", "AWS_SECRET_ACCESS_KEY", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID"):
        assert leaked not in env


def test_architect_argv_uses_opus_unless_a_model_is_named():
    plan = architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read")
    answer = architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read", model_name="sonnet")

    assert _flag(plan, "--model") == "opus"
    assert _flag(answer, "--model") == "sonnet"


def test_architect_argv_never_uses_bare_and_has_no_bash():
    argv = architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read,Glob,Grep")

    assert "--bare" not in argv
    assert "--restricted" in argv and "--strict-mcp-config" in argv and "--no-session-persistence" in argv
    assert _flag(argv, "--tools") == "Read,Glob,Grep"
    assert _flag(argv, "--permission-mode") == "dontAsk"
    assert _flag(argv, "--model") == "opus"


def _result(stdout, code=0, timed_out=False, stderr=""):
    return CommandResult(code, stdout, stderr, timed_out)


def _payload(**overrides):
    return json.dumps({"type": "result", "subtype": "success", "is_error": False, "result": "done",
                       "session_id": SID, **overrides})


def test_parse_reply_reads_result_and_session():
    reply = parse_reply(_result(_payload(result="all good")), seconds=1.5)

    assert (reply.ok, reply.session_id, reply.text, reply.error) == (True, SID, "all good", None)


def test_parse_reply_tolerates_noise_before_json():
    reply = parse_reply(_result("warning: something\n" + _payload()), seconds=0)

    assert reply.ok and reply.session_id == SID


@pytest.mark.parametrize(
    "stdout",
    ["not json", "[]", json.dumps({"type": "other"}), _payload(session_id="../../etc"), _payload(result=5)],
)
def test_parse_reply_rejects_malformed_output(stdout):
    reply = parse_reply(_result(stdout), seconds=0)

    assert not reply.ok and reply.error


def test_parse_reply_reports_error_result_and_exit_code():
    errored = parse_reply(_result(_payload(is_error=True, subtype="error_max_turns", result="limit")), seconds=0)
    crashed = parse_reply(_result(_payload(), code=1), seconds=0)
    hung = parse_reply(_result("", code=None, timed_out=True), seconds=0)

    assert not errored.ok and "error_max_turns" in errored.error
    assert errored.session_id == SID
    assert not crashed.ok
    assert not hung.ok and "таймаут" in hung.error


@pytest.mark.parametrize(
    ("text", "question"),
    [
        ("Done part.\nASK_ARCHITECT: Should errors be logged?", "Should errors be logged?"),
        ("**ASK_ARCHITECT:** Which DB?\n", "Which DB?"),
        ("ASK_ARCHITECT: first\nmore\nASK_ARCHITECT: second", "second"),
        ("All done, no questions.", None),
        ("I need a decision. ASK_ARCHITECT: floats too?", "floats too?"),
        ("> **ASK_ARCHITECT**: which DB?", "which DB?"),
        ("ASK_ARCHITECT:   ", None),
    ],
)
def test_extract_question(text, question):
    assert extract_question(text) == question


def test_find_claude_prefers_config_then_path(fake_claude, tmp_path):
    assert find_claude(None) == str(fake_claude.path)
    with pytest.raises(DelegateError, match="claude"):
        find_claude(str(tmp_path / "missing"))


def test_run_claude_round_trip_with_fake_binary(fake_claude, tmp_path):
    fake_claude.program(claude=[{"result": "answer text"}])
    argv = architect_argv(str(fake_claude.path), tmp_path / "s.json", "SYS", "Read")

    reply = run_claude(argv, architect_env(USER_ENV), tmp_path, "header\n/question", 30, tmp_path / "log" / "c.log")

    assert reply.ok and reply.text == "answer text"
    assert fake_claude.calls()[0]["stdin"] == "header\n/question"



def test_workers_wait_out_rate_limits():
    assert worker_env(USER_ENV, BACKEND, "k", Path("/cfg"), timeout_s=60)["CLAUDE_CODE_RETRY_WATCHDOG"] == "1"



def test_long_answer_keeps_its_tail_for_markers():
    text = "x" * 30_000 + "\nASK_ARCHITECT: still here?"

    reply = parse_reply(_result(_payload(result=text)), seconds=0)

    assert extract_question(reply.text) == "still here?"


def test_worker_argv_names_a_new_session_or_resumes_one(tmp_path):
    from localai.claude_cli import worker_argv
    sid = "0f8fad5b-d9cb-469f-a165-70867728950e"

    started = worker_argv("claude", tmp_path / "s.json", "sys", session_id=sid)
    resumed = worker_argv("claude", tmp_path / "s.json", "sys", resume=sid)

    assert started[started.index("--session-id") + 1] == sid and "--resume" not in started
    assert resumed[resumed.index("--resume") + 1] == sid and "--session-id" not in resumed


@pytest.mark.parametrize("kwargs", [
    {"session_id": "not-a-uuid"},
    {"session_id": "0f8fad5b-d9cb-469f-a165-70867728950e", "resume": "0f8fad5b-d9cb-469f-a165-70867728950e"},
])
def test_worker_argv_rejects_bad_session_arguments(tmp_path, kwargs):
    from localai.claude_cli import worker_argv
    from localai.errors import DelegateError

    with pytest.raises(DelegateError):
        worker_argv("claude", tmp_path / "s.json", "sys", **kwargs)


def test_architect_argv_effort_defaults_to_max_and_takes_a_role_level():
    assert _flag(architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read"), "--effort") == "max"
    assert _flag(architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read", effort="high"), "--effort") == "high"


def test_architect_argv_rejects_unknown_effort():
    with pytest.raises(DelegateError):
        architect_argv("/bin/claude", Path("/s.json"), "SYS", "Read", effort="turbo")
