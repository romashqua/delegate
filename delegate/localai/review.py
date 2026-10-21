"""Cross-review: a backend of another model family checks the diff before the architect sees it.

Sent as an Anthropic Messages request (POST {base}/v1/messages, Bearer key, anthropic-version),
which llama-server and LiteLLM both accept. 429/503 (NVIDIA's 40 RPM) are retried with backoff.
Anything but a well-formed verdict object, including HTTP and network errors, yields verdict
"error" and never counts as approval. A reply that is not a verdict object is asked for once more
(the model gets its own reply back and a reminder); a second one is a format error (FORMAT_ISSUE),
which `delegate batch` tells apart from a reviewer that did not answer at all.
"""
from __future__ import annotations

import time
import urllib.error
from dataclasses import dataclass

from .backends import ANTHROPIC_VERSION, NETWORK_ERRORS, http_json
from .config import Backend
from .jsonscan import json_objects

MAX_ISSUES = 7
MAX_ISSUE_CHARS = 400
REVIEW_MAX_TOKENS = 8192
VERDICTS = ("ok", "fix")
RETRY_CODES = frozenset({429, 503})
MAX_ATTEMPTS = 3
MAX_BACKOFF_S = 30
MAX_ECHO_CHARS = 4000  # the malformed reply sent back with the reminder
FORMAT_ISSUE = "ревьюер ответил не по формату JSON-вердикта"
FORMAT_REMINDER = ('Your reply was not a valid verdict. Answer again with the JSON object only: '
                   '{"verdict": "ok" or "fix", "issues": ["<file>: <what is wrong and how to fix it>"]}')
SYSTEM_PROMPT = (
    "You are a strict code reviewer. Another model changed code to implement the specification. "
    "Report only substantive problems: mismatch with the spec, bugs, missed edge cases, invented APIs, "
    "violated constraints, security issues. Ignore style. Answer with JSON only: "
    '{"verdict": "ok" or "fix", "issues": ["<file>: <what is wrong and how to fix it>"]}. '
    f"At most {MAX_ISSUES} issues. If nothing substantive is wrong, verdict ok with an empty list."
)


@dataclass(frozen=True)
class Review:
    verdict: str  # ok | fix | error
    issues: tuple[str, ...]
    backend: str
    model: str


def parse_verdict(text: str) -> tuple[str, tuple[str, ...]] | None:
    valid = [
        obj for obj in json_objects(text or "")
        if obj.get("verdict") in VERDICTS and isinstance(obj.get("issues", []), list)
    ]
    if not valid:
        return None
    last = valid[-1]
    issues = tuple(str(issue)[:MAX_ISSUE_CHARS] for issue in last.get("issues", [])[:MAX_ISSUES])
    return last["verdict"], issues


def _message_text(reply: object) -> str:
    if not isinstance(reply, dict) or not isinstance(reply.get("content"), list):
        raise ValueError("ответ без content")
    blocks = [b for b in reply["content"] if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(str(b.get("text", "")) for b in blocks)


def _backoff(exc: urllib.error.HTTPError, attempt: int) -> float:
    header = exc.headers.get("Retry-After", "") if exc.headers else ""
    wait = float(header) if header.isdigit() else 2.0 * 2 ** attempt
    return min(wait, MAX_BACKOFF_S)


def _post(url: str, headers: dict, timeout: float, payload: dict) -> object:
    for attempt in range(MAX_ATTEMPTS):
        try:
            return http_json(url, headers=headers, timeout=timeout, payload=payload)
        except urllib.error.HTTPError as exc:
            if exc.code not in RETRY_CODES or attempt == MAX_ATTEMPTS - 1:
                raise
            time.sleep(_backoff(exc, attempt))
    raise AssertionError("unreachable")


def build_request(backend: Backend, spec: str, diff: str, tests: str) -> dict:
    user = f"## Specification\n{spec}\n\n## Tests: {tests or 'not run'}\n\n## Changes\n```diff\n{diff}\n```"
    return {
        "model": backend.model,
        "max_tokens": REVIEW_MAX_TOKENS,
        "system": SYSTEM_PROMPT,
        "messages": [{"role": "user", "content": user}],
    }


def _ask(backend: Backend, headers: dict, timeout_s: float, request: dict) -> str:
    return _message_text(_post(f"{backend.base_url}/v1/messages", headers, timeout_s, request))


def _retry_request(request: dict, reply_text: str) -> dict:
    """The same request; a non-empty bad reply is shown back to the model with a reminder of the format."""
    if not reply_text.strip():
        return request
    turns = [{"role": "assistant", "content": reply_text[-MAX_ECHO_CHARS:]}, {"role": "user", "content": FORMAT_REMINDER}]
    return {**request, "messages": [*request["messages"], *turns]}


def cross_review(backend: Backend, key: str, spec: str, diff: str, tests: str, timeout_s: float) -> Review:
    headers = {"Authorization": f"Bearer {key}", "anthropic-version": ANTHROPIC_VERSION}
    request = build_request(backend, spec, diff, tests)
    try:
        text = _ask(backend, headers, timeout_s, request)
        parsed = parse_verdict(text)
        if parsed is None:  # one more try: models often wrap the JSON in prose or stop mid-thought
            parsed = parse_verdict(_ask(backend, headers, timeout_s, _retry_request(request, text)))
    except (*NETWORK_ERRORS, ValueError, TypeError, KeyError) as exc:
        detail = f"ревьюер не ответил: {type(exc).__name__}: {exc}"[:MAX_ISSUE_CHARS]
        return Review("error", (detail,), backend.name, backend.model)
    if parsed is None:
        return Review("error", (FORMAT_ISSUE,), backend.name, backend.model)
    return Review(parsed[0], parsed[1], backend.name, backend.model)
