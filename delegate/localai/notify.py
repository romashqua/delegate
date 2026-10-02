"""Уведомления автопилота: macOS (osascript) и Telegram (bot API, только отправка).

Каналы — побочная вещь: любой сбой возвращается как Sent(ok=False), наружу
исключения не бросаются. Только стандартная библиотека (urllib, subprocess).
"""
from __future__ import annotations

import json
import re
import subprocess
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

OSASCRIPT = "/usr/bin/osascript"
SECURITY = "/usr/bin/security"
KEYCHAIN_SERVICE = "local-ai-tg-token"
TOKEN_ENV = "LOCAL_AI_TG_TOKEN"
CHAT_ENV = "LOCAL_AI_TG_CHAT"
TG_API = "https://api.telegram.org"
TIMEOUT_S = 10
MAX_TITLE_CHARS = 120
MAX_BODY_CHARS = 3500
MACOS_BODY_CHARS = 240
TOKEN_RE = re.compile(r"^\d{5,15}:[A-Za-z0-9_-]{30,64}$")
CHAT_RE = re.compile(r"^-?\d{1,20}$")

Runner = Callable[..., subprocess.CompletedProcess]   # сигнатура как у subprocess.run
Opener = Callable[..., Any]                           # сигнатура как у urllib.request.urlopen


@dataclass(frozen=True)
class Sent:
    channel: str       # "macos" | "telegram"
    ok: bool
    error: str | None  # без токена


def clip(text: str, limit: int) -> str:
    """Обрезать текст до limit символов, пометив обрезку «…»."""
    if len(text) > limit:
        return text[: limit - 1] + "…"
    return text


def notify_macos(title: str, body: str, runner: Runner = subprocess.run) -> Sent:
    """Системное уведомление. Текст не встраивается в AppleScript (инъекция),
    а передаётся аргументами после «--»."""
    argv = [
        OSASCRIPT, "-e", "on run argv",
        "-e", "display notification (item 2 of argv) with title (item 1 of argv)",
        "-e", "end run", "--",
        clip(title, MAX_TITLE_CHARS), clip(body, MACOS_BODY_CHARS),
    ]
    try:
        proc = runner(argv, capture_output=True, text=True, timeout=TIMEOUT_S, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return Sent("macos", False, f"{type(exc).__name__}: {exc}")
    if proc.returncode == 0:
        return Sent("macos", True, None)
    return Sent("macos", False, clip(proc.stderr or "", 200))


def telegram_config(env: Mapping[str, str], runner: Runner = subprocess.run,
                    chat_file: Path | None = None) -> tuple[str, str] | None:
    """(token, chat) для Telegram или None. Токен — из env или Keychain, никогда
    из файлов; чат — из env или файла (по умолчанию ~/.config/local-ai/tg_chat)."""
    token = env.get(TOKEN_ENV)
    if token:
        token = token.strip()
    else:
        try:
            proc = runner(
                [SECURITY, "find-generic-password", "-a", env.get("USER", ""),
                 "-s", KEYCHAIN_SERVICE, "-w"],
                capture_output=True, text=True, timeout=TIMEOUT_S, check=False,
            )
        except Exception:
            proc = None
        token = proc.stdout.strip() if proc is not None and proc.returncode == 0 else None
    if not token or not TOKEN_RE.fullmatch(token):
        return None
    chat = env.get(CHAT_ENV)
    if chat:
        chat = chat.strip()
    else:
        path = Path(chat_file) if chat_file is not None else Path.home() / ".config" / "local-ai" / "tg_chat"
        try:
            chat = path.read_text().strip()
        except OSError:
            return None
    if not chat or not CHAT_RE.fullmatch(chat):
        return None
    return (token, chat)


def notify_telegram(token: str, chat: str, title: str, body: str,
                    opener: Opener = urllib.request.urlopen) -> Sent:
    """Отправка в Telegram; токен в тексте ошибки заменяется на «***»."""
    payload = json.dumps({
        "chat_id": chat,
        "text": clip(f"{title}\n\n{body}", MAX_BODY_CHARS),
        "disable_web_page_preview": True,
    }).encode()
    request = urllib.request.Request(
        f"{TG_API}/bot{token}/sendMessage",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with opener(request, timeout=TIMEOUT_S) as response:
            reply = json.loads(response.read())
    except (urllib.error.URLError, TimeoutError, ValueError) as exc:
        return Sent("telegram", False, _redact(_error_text(exc), token))
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        message = reply.get("description", "") if isinstance(reply, dict) else str(reply)
        return Sent("telegram", False, _redact(str(message) or "bad response", token))
    return Sent("telegram", True, None)


def _error_text(exc: Exception) -> str:
    """Текст ошибки; в URL из HTTPError токен может оказаться, поэтому URL включаем."""
    if isinstance(exc, urllib.error.HTTPError):
        url = getattr(exc, "url", None)
        return f"HTTP {exc.code}: {exc.reason} ({url})" if url else f"HTTP {exc.code}: {exc.reason}"
    if isinstance(exc, urllib.error.URLError):
        return f"URLError: {exc.reason}"
    return f"{type(exc).__name__}: {exc}"


def _redact(message: str, token: str) -> str:
    return message.replace(token, "***")


def notify(title: str, body: str, env: Mapping[str, str], runner: Runner = subprocess.run,
           opener: Opener = urllib.request.urlopen, chat_file: Path | None = None) -> tuple[Sent, ...]:
    """Все настроенные каналы: macos всегда, telegram — если есть конфиг.
    Порядок: macos, telegram. Никаких исключений наружу."""
    results: list[Sent] = []
    try:
        results.append(notify_macos(title, body, runner))
    except Exception as exc:
        results.append(Sent("macos", False, type(exc).__name__))
    config = None
    try:
        config = telegram_config(env, runner, chat_file)
    except Exception:
        config = None
    if config is not None:
        try:
            results.append(notify_telegram(config[0], config[1], title, body, opener))
        except Exception as exc:
            results.append(Sent("telegram", False, type(exc).__name__))
    return tuple(results)
