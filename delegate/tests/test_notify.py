"""Уведомления автопилота: argv/запросы проверяются фейками, без сети и osascript."""
import io
import json
import subprocess
import urllib.error
from pathlib import Path

from localai.notify import (
    CHAT_ENV, KEYCHAIN_SERVICE, MAX_BODY_CHARS, OSASCRIPT, SECURITY,
    TG_API, TIMEOUT_S, TOKEN_ENV, Sent, clip, notify, notify_macos, notify_telegram,
    telegram_config,
)

TOKEN = "12345:" + "A" * 40
CHAT = "123456"


class FakeRunner:
    """Фейк subprocess.run: записывает (argv, kwargs) и возвращает результат или бросает."""

    def __init__(self, proc=None, exc=None):
        self.proc = proc if proc is not None else self._proc(0, "", "")
        self.exc = exc
        self.calls = []

    @staticmethod
    def _proc(code, stdout, stderr):
        return subprocess.CompletedProcess(args=[], returncode=code, stdout=stdout, stderr=stderr)

    def __call__(self, argv, **kwargs):
        self.calls.append((list(argv), kwargs))
        if self.exc is not None:
            raise self.exc
        return self.proc


class FakeOpener:
    """Фейк urllib.request.urlopen: записывает (request, kwargs), возвращает ответ или бросает."""

    def __init__(self, reply=None, exc=None):
        self.reply = reply if reply is not None else _Response(json.dumps({"ok": True}).encode())
        self.exc = exc
        self.calls = []

    def __call__(self, request, **kwargs):
        self.calls.append((request, kwargs))
        if self.exc is not None:
            raise self.exc
        return self.reply


class _Response:
    def __init__(self, data: bytes):
        self._data = data

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


# --- clip ---

def test_clip_short_text_unchanged():
    assert clip("hi", 10) == "hi"


def test_clip_long_text_truncated_with_ellipsis():
    text = "0123456789"
    out = clip(text, 5)
    assert out == "0123…"
    assert len(out) == 5


# --- notify_macos ---

def test_notify_macos_argv_and_success():
    title = 'He said "hi" \\ there'
    body = "goal done: 42"
    runner = FakeRunner()
    sent = notify_macos(title, body, runner)
    assert sent == Sent("macos", True, None)
    argv, kwargs = runner.calls[0]
    assert argv == [
        OSASCRIPT, "-e", "on run argv",
        "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e", "end run", "--", title, body,
    ]
    # кавычки и слэш не экранируются: ушли отдельными аргументами как есть
    assert argv[-2] == title and argv[-1] == body
    assert title not in argv[2] and title not in argv[4]
    assert kwargs == {"capture_output": True, "text": True, "timeout": TIMEOUT_S, "check": False}


def test_notify_macos_nonzero_exit_reports_clipped_stderr():
    runner = FakeRunner(proc=FakeRunner._proc(1, "", "x" * 250))
    sent = notify_macos("t", "b", runner)
    assert sent.ok is False
    assert len(sent.error) == 200
    assert sent.error.endswith("…")


def test_notify_macos_oserror_is_a_result():
    sent = notify_macos("t", "b", FakeRunner(exc=OSError("no osascript here")))
    assert sent == Sent("macos", False, "OSError: no osascript here")


def test_notify_macos_timeout_is_a_result():
    exc = subprocess.TimeoutExpired(cmd="osascript", timeout=TIMEOUT_S)
    sent = notify_macos("t", "b", FakeRunner(exc=exc))
    assert sent.ok is False
    assert sent.error.startswith("TimeoutExpired")


def test_notify_macos_clips_long_title_and_body():
    runner = FakeRunner()
    notify_macos("t" * 500, "b" * 500, runner)
    argv = runner.calls[0][0]
    assert len(argv[-2]) == 120 and argv[-2].endswith("…")
    assert len(argv[-1]) == 240 and argv[-1].endswith("…")


# --- telegram_config ---

def test_telegram_config_from_env_only():
    runner = FakeRunner()
    env = {TOKEN_ENV: TOKEN, CHAT_ENV: CHAT}
    assert telegram_config(env, runner) == (TOKEN, CHAT)
    assert runner.calls == []  # keychain не трогаем


def test_telegram_config_from_keychain_and_chat_file(tmp_path):
    chat_file = tmp_path / "tg_chat"
    chat_file.write_text(f"  {CHAT}  \n")
    runner = FakeRunner(proc=FakeRunner._proc(0, TOKEN + "\n", ""))
    env = {"USER": "romashqua"}
    assert telegram_config(env, runner, chat_file) == (TOKEN, CHAT)
    argv, kwargs = runner.calls[0]
    assert argv == [SECURITY, "find-generic-password", "-a", "romashqua",
                    "-s", KEYCHAIN_SERVICE, "-w"]
    assert kwargs == {"capture_output": True, "text": True, "timeout": TIMEOUT_S, "check": False}


def test_telegram_config_invalid_token_is_none():
    chat_file = Path("/nonexistent/tg_chat")
    assert telegram_config({TOKEN_ENV: "not-a-token", CHAT_ENV: CHAT}, FakeRunner(), chat_file) is None
    bad_chat = telegram_config({TOKEN_ENV: TOKEN, CHAT_ENV: "chatter"}, FakeRunner(), chat_file)
    assert bad_chat is None


def test_telegram_config_no_chat_is_none(tmp_path):
    runner = FakeRunner(proc=FakeRunner._proc(0, TOKEN, ""))
    assert telegram_config({"USER": "u"}, runner, tmp_path / "missing") is None


def test_telegram_config_keychain_failure_is_none():
    assert telegram_config({"USER": "u"}, FakeRunner(exc=OSError("keychain locked")),
                           Path("/nonexistent/tg_chat")) is None
    assert telegram_config({"USER": "u"}, FakeRunner(proc=FakeRunner._proc(44, "", "denied")),
                           Path("/nonexistent/tg_chat")) is None


def test_telegram_config_default_chat_file_follows_home(tmp_path, monkeypatch):
    config = tmp_path / ".config/local-ai/tg_chat"
    config.parent.mkdir(parents=True)
    config.write_text(f"{CHAT}\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    assert telegram_config({"USER": "u"}, FakeRunner(proc=FakeRunner._proc(0, TOKEN, ""))) == (TOKEN, CHAT)


# --- notify_telegram ---

def test_notify_telegram_request_shape_and_success():
    opener = FakeOpener()
    sent = notify_telegram(TOKEN, CHAT, "Title", "Body", opener)
    assert sent == Sent("telegram", True, None)
    request, kwargs = opener.calls[0]
    assert request.full_url == f"{TG_API}/bot{TOKEN}/sendMessage"
    assert request.get_method() == "POST"
    assert request.get_header("Content-type") == "application/json"
    payload = json.loads(request.data)
    assert payload == {"chat_id": CHAT, "text": "Title\n\nBody", "disable_web_page_preview": True}
    assert kwargs == {"timeout": TIMEOUT_S}


def test_notify_telegram_clips_body():
    opener = FakeOpener()
    notify_telegram(TOKEN, CHAT, "t", "b" * (MAX_BODY_CHARS + 100), opener)
    payload = json.loads(opener.calls[0][0].data)
    assert len(payload["text"]) == MAX_BODY_CHARS
    assert payload["text"].endswith("…")


def test_notify_telegram_error_response_uses_description():
    opener = FakeOpener(reply=_Response(json.dumps({"ok": False, "description": "chat not found"}).encode()))
    sent = notify_telegram(TOKEN, CHAT, "t", "b", opener)
    assert sent.ok is False
    assert sent.error == "chat not found"


def test_notify_telegram_httpperror_redacts_token():
    url = f"{TG_API}/bot{TOKEN}/sendMessage"
    exc = urllib.error.HTTPError(url, 400, "Bad Request", None, io.BytesIO(b""))
    sent = notify_telegram(TOKEN, CHAT, "t", "b", FakeOpener(exc=exc))
    assert sent.ok is False
    assert TOKEN not in sent.error
    assert "***" in sent.error


def test_notify_telegram_urlerror_and_valueerror_are_results():
    sent = notify_telegram(TOKEN, CHAT, "t", "b",
                           FakeOpener(exc=urllib.error.URLError("name resolution failed")))
    assert sent == Sent("telegram", False, "URLError: name resolution failed")
    sent = notify_telegram(TOKEN, CHAT, "t", "b", FakeOpener(exc=ValueError("bad json")))
    assert sent.ok is False
    assert sent.error.startswith("ValueError")


# --- notify (агрегатор) ---

def test_notify_without_telegram_config_sends_macos_only(tmp_path):
    runner = FakeRunner()
    opener = FakeOpener()
    results = notify("t", "b", {}, runner, opener, chat_file=tmp_path / "missing")
    assert len(results) == 1
    assert results[0].channel == "macos"
    assert results[0].ok is True
    assert opener.calls == []


def test_notify_with_telegram_config_sends_both(tmp_path):
    runner = FakeRunner()
    opener = FakeOpener()
    env = {TOKEN_ENV: TOKEN, CHAT_ENV: CHAT}
    results = notify("t", "b", env, runner, opener, chat_file=tmp_path / "missing")
    assert [r.channel for r in results] == ["macos", "telegram"]
    assert all(r.ok for r in results)
    assert opener.calls and opener.calls[0][0].full_url == f"{TG_API}/bot{TOKEN}/sendMessage"


def test_notify_failing_opener_does_not_raise(tmp_path):
    runner = FakeRunner()
    env = {TOKEN_ENV: TOKEN, CHAT_ENV: CHAT}
    results = notify("t", "b", env, runner, FakeOpener(exc=RuntimeError("socket exploded")),
                     chat_file=tmp_path / "missing")
    assert len(results) == 2
    assert results[0].ok is True
    assert results[1] == Sent("telegram", False, "RuntimeError")


def test_notify_failing_runner_does_not_raise(tmp_path):
    results = notify("t", "b", {TOKEN_ENV: TOKEN, CHAT_ENV: CHAT},
                     FakeRunner(exc=OSError("boom")), FakeOpener(), chat_file=tmp_path / "missing")
    assert len(results) == 2  # конфиг из env не требует keychain
    assert results[0] == Sent("macos", False, "OSError: boom")
    assert results[1] == Sent("telegram", True, None)


def test_notify_keychain_failure_skips_telegram(tmp_path):
    results = notify("t", "b", {"USER": "u"},
                     FakeRunner(exc=OSError("keychain locked")), FakeOpener(),
                     chat_file=tmp_path / "missing")
    assert len(results) == 1  # токена нет -> telegram не настроен
    assert results[0] == Sent("macos", False, "OSError: keychain locked")
