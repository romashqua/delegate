"""Find JSON objects inside free-form model output by trying json.raw_decode at every "{"."""
from __future__ import annotations

import json
from typing import Iterator

MAX_SCAN_CHARS = 200_000


def json_objects(text: str) -> Iterator[dict]:
    decoder = json.JSONDecoder()
    body = text[:MAX_SCAN_CHARS]
    start = body.find("{")
    while start != -1:
        try:
            value, _ = decoder.raw_decode(body, start)
        except ValueError:
            value = None
        if isinstance(value, dict):
            yield value
        start = body.find("{", start + 1)
