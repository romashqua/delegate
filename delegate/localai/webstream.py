"""Server-sent events for `delegate ui`: a live snapshot every few seconds, plus a 'changed' event
as soon as any run state on disk changes, so the page refreshes history at once instead of polling."""
from __future__ import annotations

import json
import sys
import threading
import traceback
from typing import Callable

from .errors import DelegateError
from .paths import runs_dir

STREAM_INTERVAL_S = 2.0
MAX_STREAMS = 4  # each open stream holds a server thread
CLIENT_GONE = (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, TimeoutError)


def sse(event: str, payload: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(payload, ensure_ascii=False, allow_nan=False)}\n\n".encode("utf-8")


def runs_fingerprint() -> tuple[int, int]:
    """(number of state files, newest mtime in ns): changes whenever a run starts, moves on or ends."""
    root = runs_dir()
    paths = [*root.glob("*/state.json"), *root.glob("auto-*/auto.json")] if root.is_dir() else []
    mtimes = []
    for path in paths:
        try:
            mtimes.append(path.stat().st_mtime_ns)
        except OSError:
            continue  # removed between glob and stat: `delegate clean` at work
    return len(mtimes), max(mtimes, default=0)


def _snapshot_event(snapshot: Callable[[], dict]) -> bytes:
    try:
        return sse("live", snapshot())
    except DelegateError as exc:
        return sse("error", {"error": str(exc)})
    except Exception as exc:  # the stream keeps going; details go to the terminal
        traceback.print_exc(file=sys.stderr)
        return sse("error", {"error": type(exc).__name__})


def pump(write: Callable[[bytes], None], snapshot: Callable[[], dict], stop: threading.Event,
         interval: float) -> None:
    """Writes events until `stop` is set; a client that went away surfaces as one of CLIENT_GONE."""
    last = None
    while not stop.is_set():
        current = runs_fingerprint()
        if last is not None and current != last:
            write(sse("changed", {"runs": current[0]}))
        last = current
        write(_snapshot_event(snapshot))
        stop.wait(interval)
