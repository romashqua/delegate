"""Headless Claude Code (`claude -p`) for workers (other backends) and for Claude itself (subscription).

Verified against Claude Code 2.1.280 (`claude --help`) and https://code.claude.com/docs/en/cli-reference:
- `--restricted` loads only managed settings and `--settings`, so neither ~/.claude/settings.json
  (permissive allow rules, hooks, plugins) nor a repo's .claude/settings.json(.local) is applied; it
  confines file tools to the working directory and refuses bypassPermissions. Tools that run code
  exist only when named in `--tools`. Probe: a repo SessionStart hook and a user hook did not run.
- `--strict-mcp-config` without `--mcp-config` drops every MCP server, including the repo's .mcp.json.
- `--permission-mode dontAsk` + `--permission-prompts none`: anything not pre-approved is denied.
- `--resume <session-id>` works with `-p` (probe: same session_id, earlier tool results kept).
- `--output-format json` prints one object: type, subtype, is_error, result, session_id, ...
- `--bare` is never used: it skips OAuth/keychain, so Claude calls would lose the subscription.
- A separate CLAUDE_CONFIG_DIR keys the macOS keychain entry to that directory
  (https://code.claude.com/docs/en/authentication#credential-management), so Claude calls keep the
  user's config dir and isolate through `--restricted`; workers get their own CLAUDE_CONFIG_DIR and
  authenticate with ANTHROPIC_AUTH_TOKEN against ANTHROPIC_BASE_URL
  (https://code.claude.com/docs/en/llm-gateway, https://code.claude.com/docs/en/env-vars).
- The prompt goes through stdin after a header line, so a spec starting with "/" is not a command.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from .config import Backend
from .errors import DelegateError
from .procs import CommandResult, allowlisted_env, run_process

WORKER_TOOLS = "Read,Edit,Write,Glob,Grep,Bash"
READ_TOOLS = "Read,Glob,Grep"
ARBITER_TOOLS = "Read,Edit,Glob,Grep"
TAKEOVER_TOOLS = "Read,Edit,Write,Glob,Grep"  # creates files, never runs commands
ARCHITECT_MODEL = "opus"
ANSWER_MODEL = "sonnet"  # answers to the worker and the arbiter: owner directive s252, Sonnet not Opus
ARCHITECT_EFFORT = "max"  # takeover: Claude writes the code itself
JUDGE_EFFORT = "high"  # plan, answers, arbiter, final review: at max one plan cost 46k output tokens
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
QUESTION = re.compile(r"ASK_ARCHITECT[*_`]*\s*:[*_`]*\s*(.*?)[\s*_`]*$")
MODEL_VARS = (
    "ANTHROPIC_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL", "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL", "ANTHROPIC_DEFAULT_FABLE_MODEL", "ANTHROPIC_SMALL_FAST_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
)
WORKER_QUIET_ENV = {
    "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",  # otherwise llama.cpp loses its KV cache every turn
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_AUTOUPDATER": "1",
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_FEEDBACK_SURVEY": "1",
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
    "CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    "DISABLE_COST_WARNINGS": "1",
    "PYTHONDONTWRITEBYTECODE": "1",  # stale .pyc files would mislead the next test run
    "CLAUDE_CODE_RETRY_WATCHDOG": "1",  # wait out 429/529 throttling (NVIDIA: 40 RPM) instead of failing
}
ARCHITECT_PASS = (
    "CLAUDE_CONFIG_DIR", "CLAUDE_CODE_OAUTH_TOKEN", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY",
    "https_proxy", "http_proxy", "no_proxy", "NODE_EXTRA_CA_CERTS",
)
ARCHITECT_QUIET_ENV = {"DISABLE_AUTOUPDATER": "1", "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1"}
MAX_TEXT_CHARS = 20_000
MAX_ERROR_CHARS = 500
MAX_API_TIMEOUT_MS = 2_147_483_647


@dataclass(frozen=True)
class ClaudeReply:
    ok: bool
    session_id: str | None
    text: str
    error: str | None
    seconds: float
    timed_out: bool = False  # killed at the time limit: a worker session can be resumed


def find_claude(configured: str | None) -> str:
    candidates = [configured] if configured else [shutil.which("claude"), str(Path("~/.local/bin/claude").expanduser())]
    found = next((c for c in candidates if c and Path(c).is_file() and shutil.which(c)), None)
    if found is None:
        where = configured or "PATH, ~/.local/bin"
        raise DelegateError(f"claude не найден ({where}): установи Claude Code или задай CLAUDE_BIN")
    return found


def _isolation(settings: Path, tools: str, system_prompt: str) -> list[str]:
    return [
        "--restricted", "--settings", str(settings), "--strict-mcp-config", "--tools", tools,
        "--permission-mode", "dontAsk", "--permission-prompts", "none", "--disable-slash-commands",
        "--append-system-prompt", system_prompt,
    ]


def worker_argv(claude_bin: str, settings: Path, system_prompt: str, tools: str = WORKER_TOOLS,
                resume: str | None = None, persist: bool = True, session_id: str | None = None) -> list[str]:
    """`session_id` names a new session up front, so a worker killed at the time limit can be resumed."""
    for value in (resume, session_id):
        if value is not None and not SESSION_ID.fullmatch(value):
            raise DelegateError(f"недопустимый session_id: {value!r}")
    if resume and session_id:
        raise DelegateError("нельзя одновременно продолжать и начинать сессию")
    extra = ((["--resume", resume] if resume else []) + (["--session-id", session_id] if session_id else [])
             + ([] if persist else ["--no-session-persistence"]))
    return [claude_bin, "-p", "--output-format", "json", *_isolation(settings, tools, system_prompt), *extra]


def worker_env(source: Mapping[str, str], backend: Backend, key: str, config_dir: Path, timeout_s: float,
               tools: Mapping[str, str] | None = None) -> dict[str, str]:
    """Allowlist plus the backend: the worker never sees the user's keys or the subscription login.
    `tools` redirects caches/build dirs (sandbox_policy.tool_env) for the worker's own Bash."""
    api_timeout = str(min(int(timeout_s * 1000), MAX_API_TIMEOUT_MS))
    extra = {
        "CLAUDE_CONFIG_DIR": str(config_dir),
        "ANTHROPIC_BASE_URL": backend.base_url,
        "ANTHROPIC_AUTH_TOKEN": key,
        "API_TIMEOUT_MS": api_timeout,
        **{name: backend.model for name in MODEL_VARS},
        **WORKER_QUIET_ENV,
        **(tools or {}),
    }
    if backend.context is not None:
        # compaction must fire before the node's own limit, not at Claude Code's 200k guess
        extra["CLAUDE_CODE_AUTO_COMPACT_WINDOW"] = str(backend.context)
    return allowlisted_env(source, extra)


def architect_argv(claude_bin: str, settings: Path, system_prompt: str, tools: str,
                   effort: str = ARCHITECT_EFFORT, model_name: str = ARCHITECT_MODEL) -> list[str]:
    if effort not in EFFORTS:
        raise DelegateError(f"недопустимый effort: {effort!r}")
    model = ["--model", model_name, "--effort", effort, "--no-session-persistence"]
    return [claude_bin, "-p", "--output-format", "json", *_isolation(settings, tools, system_prompt), *model]


def architect_env(source: Mapping[str, str]) -> dict[str, str]:
    """Subscription login: no ANTHROPIC_* or CLAUDE_CODE_USE_* (they switch to API billing or a cloud)."""
    passed = {name: source[name] for name in ARCHITECT_PASS if source.get(name)}
    return allowlisted_env(source, {**passed, **ARCHITECT_QUIET_ENV})


def _find_payload(stdout: str) -> dict | None:
    candidates = [stdout.strip(), *reversed(stdout.strip().splitlines())]
    for candidate in candidates:
        try:
            data = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(data, dict) and data.get("type") == "result":
            return data
    return None


def _failure(error: str, seconds: float, session_id: str | None = None, timed_out: bool = False) -> ClaudeReply:
    return ClaudeReply(False, session_id, "", error[:MAX_ERROR_CHARS], seconds, timed_out)


def parse_reply(result: CommandResult, seconds: float) -> ClaudeReply:
    if result.timed_out:
        return _failure("таймаут claude -p", seconds, timed_out=True)
    data = _find_payload(result.stdout)
    if data is None:
        return _failure(f"claude -p вернул не JSON (код {result.exit_code}): {result.tail(5)}", seconds)
    raw_sid, text = data.get("session_id"), data.get("result", "")
    sid_ok = raw_sid is None or (isinstance(raw_sid, str) and SESSION_ID.fullmatch(raw_sid) is not None)
    if not isinstance(text, str) or not sid_ok:
        return _failure("claude -p вернул JSON неожиданного вида", seconds)
    ok = result.exit_code == 0 and data.get("is_error") is False and data.get("subtype") == "success"
    error = None if ok else f"{data.get('subtype')} (код {result.exit_code}): {text or result.tail(5)}"
    # VERDICT and ASK_ARCHITECT come last, so a long answer keeps its tail.
    return ClaudeReply(ok, raw_sid, text[-MAX_TEXT_CHARS:], error[:MAX_ERROR_CHARS] if error else None, seconds)


def run_claude(argv: list[str], env: Mapping[str, str], cwd: Path, prompt: str, timeout_s: float,
               log_path: Path) -> ClaudeReply:
    started = time.monotonic()
    result = run_process(argv, cwd=cwd, env=env, timeout_s=timeout_s, stdin_text=prompt, log_path=log_path)
    return parse_reply(result, round(time.monotonic() - started, 1))


def extract_question(text: str) -> str | None:
    """The text after the last `ASK_ARCHITECT:` (models do not always put it on its own line)."""
    for line in reversed(text.splitlines()):
        matches = list(QUESTION.finditer(line))
        if matches:
            return matches[-1].group(1).strip()[:2000] or None
    return None
