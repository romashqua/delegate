"""Word caps for model answers that must stay short (ask: 300 words, scout brief: 1500 words)."""
from __future__ import annotations

import re

WORD = re.compile(r"\S+")


def cap_words(text: str, limit: int) -> str:
    """Keep the original formatting up to the limit-th word, then mark the cut."""
    if limit < 1:
        raise ValueError("limit must be >= 1")
    words = list(WORD.finditer(text))
    if len(words) <= limit:
        return text.strip()
    return text[: words[limit - 1].end()].strip() + " …"
