"""Chat special tokens of the local model: a spec, goal or file the worker reads must not carry them,
or the worker's turn ends the moment it reads one."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

from .errors import DelegateError

SPECIAL_TOKEN = re.compile(r"<\|[A-Za-z0-9_]{1,40}\|>")
MAX_SCAN_BYTES = 1_000_000
# The hint is built so that this file itself carries no whole token: the halves are separated by the quote-plus-quote.
HINT = '"<|im_' + '" + "end' + '|>"'


def find_special_tokens(text: str) -> tuple[str, ...]:
    """Tokens found in the text, without repeats, in order of first appearance."""
    return tuple(dict.fromkeys(SPECIAL_TOKEN.findall(text)))


def check_text(text: str, where: str) -> None:
    """Raise DelegateError naming where, the tokens and the fix; otherwise return None."""
    tokens = find_special_tokens(text)
    if not tokens:
        return
    raise DelegateError(
        f"{where}: найдены служебные токены модели: {', '.join(tokens)}; "
        f"в коде токен собирают из частей, например {HINT}")


def check_files(repo: Path, paths: Iterable[str], flag: str) -> None:
    """Check every existing regular file under repo; missing paths and directories are skipped."""
    for path in paths:
        target = repo / path
        if not target.is_file():
            continue
        try:
            with open(target, "rb") as file:
                data = file.read(MAX_SCAN_BYTES)
        except OSError as exc:
            raise DelegateError(f"{flag} {path}: не читается ({exc})") from exc
        check_text(data.decode("utf-8", errors="replace"), f"{flag} {path}")
