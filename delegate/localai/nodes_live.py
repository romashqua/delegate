"""Live view of llama-server slots: which slots are generating right now and at what tok/s.

llama-server serves `GET /slots` behind a Bearer key; speed is the growth of `n_decoded`
between two polls of the same task. The delegate web panel shows this, it is not logged.
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Iterable

from .backends import NETWORK_ERRORS, http_json
from .config import Backend, load_key
from .errors import DelegateError

SLOTS_TIMEOUT_S = 2.0
CLOUD_ERROR = "облако: слотов нет"


@dataclass(frozen=True)
class SlotSample:
    id: int
    n_ctx: int
    processing: bool
    task: int | None
    decoded: int


@dataclass(frozen=True)
class NodeSample:
    backend: str
    at: float                      # time.monotonic() at the moment of the response
    ok: bool
    error: str | None
    slots: tuple[SlotSample, ...]


def parse_slots(payload: object) -> tuple[SlotSample, ...]:
    """One SlotSample per element of the /slots array; ValueError on any other shape."""
    if not isinstance(payload, list):
        raise ValueError(f"слоты: нужен JSON-массив, получено {type(payload).__name__}")
    return tuple(_slot(elem) for elem in payload)


def _slot(elem: object) -> SlotSample:
    if not isinstance(elem, dict):
        raise ValueError(f"слот: элемент массива не объект, получено {type(elem).__name__}")
    return SlotSample(
        id=int(elem.get("id", 0)),
        n_ctx=int(elem.get("n_ctx", 0)),
        processing=bool(elem.get("is_processing", False)),
        task=elem.get("id_task"),
        decoded=_decoded(elem.get("next_token")),
    )


def _decoded(next_token: object) -> int:
    """`n_decoded` from next_token (a list of one dict, a dict, or null); 0 otherwise."""
    if isinstance(next_token, list):
        next_token = next_token[0] if len(next_token) == 1 else None
    if not isinstance(next_token, dict):
        return 0
    value = next_token.get("n_decoded", 0)
    return value if isinstance(value, int) else 0


def fetch_node(backend: Backend, timeout: float = SLOTS_TIMEOUT_S) -> NodeSample:
    """GET {base_url}/slots with the Bearer key; network/HTTP/JSON/key errors become ok=False,
    and the key never ends up in the error text."""
    if backend.cloud:
        return NodeSample(backend.name, 0.0, False, CLOUD_ERROR, ())
    key = ""
    try:
        key = load_key(backend.key_file)
        payload = http_json(
            f"{backend.base_url}/slots",
            headers={"Authorization": f"Bearer {key}"},
            timeout=timeout,
        )
        return NodeSample(backend.name, time.monotonic(), True, None, parse_slots(payload))
    except (DelegateError, *NETWORK_ERRORS, ValueError) as exc:
        return _failed(backend.name, key, exc)


def _failed(backend: str, key: str, exc: Exception) -> NodeSample:
    """Short one-line error without the key (which is not in urllib messages, but scrub just in case)."""
    text = str(exc) or type(exc).__name__
    if key:
        text = text.replace(key, "***")
    return NodeSample(backend, 0.0, False, text[:120], ())


def _slot_tok_s(slot: SlotSample, prev: dict[int, SlotSample], dt: float) -> float | None:
    """(cur.decoded - prev.decoded) / dt, one decimal; None unless the same task is still running."""
    older = prev.get(slot.id)
    if older is None or slot.task is None or slot.task != older.task:
        return None
    if not slot.processing or dt <= 0 or slot.decoded < older.decoded:
        return None
    return round((slot.decoded - older.decoded) / dt, 1)


def node_view(prev: NodeSample | None, cur: NodeSample) -> dict:
    """A JSON-safe per-node view for the panel; speeds only while prev is a successful poll."""
    slots = []
    prev_by_id = {s.id: s for s in prev.slots} if prev is not None and prev.ok else {}
    for slot in cur.slots:
        slots.append({
            "id": slot.id, "n_ctx": slot.n_ctx, "processing": slot.processing,
            "decoded": slot.decoded,
            "tok_s": _slot_tok_s(slot, prev_by_id, cur.at - prev.at) if prev is not None else None,
        })
    return {
        "backend": cur.backend,
        "ok": cur.ok,
        "error": cur.error,
        "busy": sum(1 for s in cur.slots if s.processing),
        "tok_s": round(sum(s["tok_s"] for s in slots if s["tok_s"] is not None), 1),
        "slots": slots,
    }


class LiveSampler:
    """Thread-safe: polls backends in parallel and remembers the previous sample per backend."""

    def __init__(self, fetch: Callable[[Backend], NodeSample] = fetch_node) -> None:
        self._fetch = fetch
        self._prev: dict[str, NodeSample] = {}
        self._lock = threading.Lock()

    def sample(self, backends: Iterable[Backend]) -> list[dict]:
        """node_view per backend, in the order of backends; a failed poll keeps the previous one."""
        items = list(backends)
        with ThreadPoolExecutor(max_workers=max(1, len(items))) as pool:
            fresh = dict(zip((b.name for b in items), pool.map(self._fetch, items)))
        views = []
        with self._lock:
            for backend in items:
                cur = fresh[backend.name]
                prev = self._prev.get(backend.name)
                if cur.ok:
                    self._prev[backend.name] = cur
                views.append(node_view(prev, cur))
        return views
