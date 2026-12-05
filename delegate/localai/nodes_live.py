"""Live view of node slots: which slots are generating right now and at what tok/s.

llama-server serves `GET /slots` behind a Bearer key; speed is the growth of `n_decoded`
between two polls of the same task. MTPLX has no /slots: its requests in flight from
`GET /v1/mtplx/snapshot` are shown as slots. oMLX has neither: `GET /api/status` gives the number of
requests in flight and a server-wide completion-token counter (speed is its growth). The delegate web panel shows this, it is not logged.
"""
from __future__ import annotations

import hashlib
import threading
import urllib.error
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable, Iterable

from .backends import NETWORK_ERRORS, http_json
from .config import Backend, load_key
from .errors import DelegateError

SLOTS_TIMEOUT_S = 2.0
# Up to webstream.MAX_STREAMS tabs and /api/live share one sampler: speed is measured against a sample
# at least this old, or a poll a few ms after another tab's would turn one token into 1000 tok/s.
MIN_SPEED_WINDOW_S = 1.0
MAX_ERROR_CHARS = 120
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
    slots = tuple(_slot(elem) for elem in payload)
    if len({s.id for s in slots}) != len(slots):
        raise ValueError("слоты: id повторяются")
    return slots


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _count(elem: dict, name: str, default: int | None) -> int:
    """A non-negative integer field; missing or null gives default (None: the field is required)."""
    value = elem.get(name)
    if value is None and default is not None:
        return default
    if not _is_int(value) or value < 0:
        raise ValueError(f"слот: {name} должно быть целым >= 0, получено {type(value).__name__}")
    return value


def _task(value: object) -> int | None:
    """id_task: null, missing or negative (llama-server's -1 for 'no task') all mean no task."""
    if value is None:
        return None
    if not _is_int(value):
        raise ValueError(f"слот: id_task должно быть целым, получено {type(value).__name__}")
    return value if value >= 0 else None


def _slot(elem: object) -> SlotSample:
    if not isinstance(elem, dict):
        raise ValueError(f"слот: элемент массива не объект, получено {type(elem).__name__}")
    processing = elem.get("is_processing", False)
    if not isinstance(processing, bool):
        raise ValueError(f"слот: is_processing должно быть true/false, получено {type(processing).__name__}")
    return SlotSample(
        id=_count(elem, "id", None),
        n_ctx=_count(elem, "n_ctx", 0),
        processing=processing,
        task=_task(elem.get("id_task")),
        decoded=_decoded(elem.get("next_token")),
    )


def _decoded(next_token: object) -> int:
    """`n_decoded` from next_token (a list of one dict, a dict, or null); 0 otherwise."""
    if isinstance(next_token, list):
        next_token = next_token[0] if len(next_token) == 1 else None
    if not isinstance(next_token, dict):
        return 0
    value = next_token.get("n_decoded", 0)
    return value if _is_int(value) and value >= 0 else 0


def _request_task(request_id: object) -> int:
    """A stable non-negative task number for an MTPLX request id, so speed is measured within one request."""
    if not isinstance(request_id, str) or not request_id:
        raise ValueError("MTPLX: у запроса нет request_id")
    return int(hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:12], 16)


def _in_flight_slot(index: int, n_ctx: int, elem: object) -> SlotSample:
    if not isinstance(elem, dict):
        raise ValueError(f"MTPLX: запрос в работе не объект, получено {type(elem).__name__}")
    progress = elem.get("last_progress")
    decoded = progress.get("completion_tokens", 0) if isinstance(progress, dict) else 0
    return SlotSample(index, n_ctx, True, _request_task(elem.get("request_id")),
                      decoded if _is_int(decoded) and decoded >= 0 else 0)


def parse_mtplx_snapshot(payload: object) -> tuple[SlotSample, ...]:
    """MTPLX requests in flight as busy slots (one per request); an idle node is one free slot."""
    if not isinstance(payload, dict):
        raise ValueError(f"MTPLX: нужен JSON-объект, получено {type(payload).__name__}")
    n_ctx, in_flight = payload.get("context_window"), payload.get("in_flight")
    if not _is_int(n_ctx) or n_ctx < 0:
        raise ValueError("MTPLX: context_window должно быть целым >= 0")
    if not isinstance(in_flight, list):
        raise ValueError("MTPLX: in_flight должен быть массивом")
    if not in_flight:
        return (SlotSample(0, n_ctx, False, None, 0),)
    return tuple(_in_flight_slot(i, n_ctx, elem) for i, elem in enumerate(in_flight))


def parse_omlx_status(payload: object, n_ctx: int) -> tuple[SlotSample, ...]:
    """oMLX /api/status: one busy slot per active request, the first carrying the server's completion-token
    counter (task 0) so its growth reads as speed; an idle node is one free slot."""
    if not isinstance(payload, dict):
        raise ValueError(f"oMLX: нужен JSON-объект, получено {type(payload).__name__}")
    active, total = payload.get("active_requests"), payload.get("total_completion_tokens", 0)
    if not _is_int(active) or active < 0 or not _is_int(total) or total < 0:
        raise ValueError("oMLX: active_requests и total_completion_tokens должны быть целыми >= 0")
    if not active:
        return (SlotSample(0, n_ctx, False, None, 0),)
    return tuple(SlotSample(i, n_ctx, True, 0 if i == 0 else None, total if i == 0 else 0) for i in range(active))


def _get_json_or_404(url: str, headers: dict, timeout: float) -> object | None:
    try:
        return http_json(url, headers=headers, timeout=timeout)
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    return None


def _get_slots(backend: Backend, headers: dict, timeout: float) -> tuple[SlotSample, ...]:
    """llama-server /slots; on 404 the MTPLX snapshot; on 404 again oMLX /api/status."""
    base_url = backend.base_url
    slots = _get_json_or_404(f"{base_url}/slots", headers, timeout)
    if slots is not None:
        return parse_slots(slots)
    snapshot = _get_json_or_404(f"{base_url}/v1/mtplx/snapshot", headers, timeout)
    if snapshot is not None:
        return parse_mtplx_snapshot(snapshot)
    return parse_omlx_status(http_json(f"{base_url}/api/status", headers=headers, timeout=timeout), backend.context or 0)


def fetch_node(backend: Backend, timeout: float = SLOTS_TIMEOUT_S) -> NodeSample:
    """GET {base_url}/slots (or the MTPLX snapshot, or oMLX status) with the Bearer key; network/HTTP/JSON/key errors
    become ok=False, and the key never ends up in the error text."""
    if backend.cloud:
        return NodeSample(backend.name, 0.0, False, CLOUD_ERROR, ())
    key = ""
    try:
        key = load_key(backend.key_file)
        slots = _get_slots(backend, {"Authorization": f"Bearer {key}"}, timeout)
        return NodeSample(backend.name, time.monotonic(), True, None, slots)
    except (DelegateError, *NETWORK_ERRORS, ValueError, RecursionError) as exc:  # RecursionError: nested JSON
        return _failed(backend.name, key, exc)


def _failed(backend: str, key: str, exc: Exception) -> NodeSample:
    """Short one-line error without the key (which is not in urllib messages, but scrub just in case)."""
    text = str(exc) or type(exc).__name__
    if key:
        text = text.replace(key, "***")
    return NodeSample(backend, 0.0, False, " ".join(text.split())[:MAX_ERROR_CHARS], ())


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
    base = {s.id: s for s in prev.slots} if prev is not None and prev.ok else {}
    dt = cur.at - prev.at if prev is not None else 0.0
    slots = [
        {"id": s.id, "n_ctx": s.n_ctx, "processing": s.processing, "decoded": s.decoded,
         "tok_s": _slot_tok_s(s, base, dt)}
        for s in cur.slots
    ]
    return {
        "backend": cur.backend,
        "ok": cur.ok,
        "error": cur.error,
        "busy": sum(1 for s in cur.slots if s.processing),
        "tok_s": round(sum(s["tok_s"] for s in slots if s["tok_s"] is not None), 1),
        "slots": slots,
    }


def _baseline(history: tuple[NodeSample, ...], latest_at: float) -> NodeSample | None:
    """The newest remembered sample taken at or before latest_at (history is sorted by `at`)."""
    return next((s for s in reversed(history) if s.at <= latest_at), None)


def _remember(history: tuple[NodeSample, ...], cur: NodeSample, window: float) -> tuple[NodeSample, ...]:
    """History with cur in time order, minus samples no future poll would use as a baseline."""
    merged = tuple(sorted((*history, cur), key=lambda s: s.at))
    oldest_needed = _baseline(merged, merged[-1].at - window)
    return merged if oldest_needed is None else tuple(s for s in merged if s.at >= oldest_needed.at)


class LiveSampler:
    """Thread-safe: polls backends in parallel and remembers recent successful samples per backend.

    Several tabs share one sampler, so polls may interleave or come back out of order: speed is
    measured against the newest sample at least `min_window` older, never against a fresher one."""

    def __init__(self, fetch: Callable[[Backend], NodeSample] = fetch_node,
                 min_window: float = MIN_SPEED_WINDOW_S) -> None:
        self._fetch = fetch
        self._min_window = min_window
        self._history: dict[str, tuple[NodeSample, ...]] = {}
        self._lock = threading.Lock()

    def sample(self, backends: Iterable[Backend]) -> list[dict]:
        """node_view per backend, in the order of backends; a failed poll keeps the previous ones."""
        items = list(backends)
        with ThreadPoolExecutor(max_workers=max(1, len(items))) as pool:
            fresh = list(pool.map(self._fetch, items))
        with self._lock:
            return [self._view(backend.name, cur) for backend, cur in zip(items, fresh)]

    def _view(self, name: str, cur: NodeSample) -> dict:
        """Caller holds the lock."""
        history = self._history.get(name, ())
        prev = _baseline(history, cur.at - self._min_window)
        if cur.ok:
            self._history = {**self._history, name: _remember(history, cur, self._min_window)}
        return node_view(prev, cur)
