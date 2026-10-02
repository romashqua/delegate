"""Cluster-wide slots shared by every delegate process and thread (fcntl.flock on small files).

Each backend has a worker pool and a review pool (cross-reviews, `ask`, scouts). For a local
llama-server <NAME>_SLOTS is its total slot count (-np, default 2): SLOTS-1 workers and 1 review
slot. NVIDIA_SLOTS (default 2) is nvidia's worker count; its review pool has the same size.
A slot is a lock file ~/.local/state/local-ai/slots/<backend>.<role>.<n>;
holding the flock is holding the slot, so a crashed process frees it at once. A caller that finds
every candidate busy registers a ticket in ~/.local/state/local-ai/queue/ (also flock-held) and
polls until one frees; the first idle candidate in preference order wins.
"""
from __future__ import annotations

import fcntl
import json
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Iterable, Iterator, Mapping

from .codec import decode
from .config import Backend
from .errors import DelegateError
from .paths import state_root

POLL_S = 2.0
QUEUE_MAX_WAIT_S = 6 * 3600


class SlotTimeout(DelegateError):
    """No candidate backend freed a slot in time."""


@dataclass(frozen=True)
class Ticket:
    run_id: str
    repo: str
    role: str  # worker | review
    backends: tuple[str, ...]
    pid: int
    since: float
    purpose: str = ""  # worker | review | scout | ask, shown by `delegate ps`


@dataclass(frozen=True)
class SlotRow:
    backend: str
    role: str
    index: int
    holder: Ticket | None  # None: the slot is free


def slots_dir() -> Path:
    return state_root() / "slots"


def queue_dir() -> Path:
    return state_root() / "queue"


def _lock(path: Path) -> int | None:
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(fd)
        return None
    return fd


def _write(fd: int, payload: dict) -> None:
    os.ftruncate(fd, 0)
    os.pwrite(fd, json.dumps(payload).encode("utf-8"), 0)


def release(fd: int) -> None:
    try:
        os.ftruncate(fd, 0)
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _slot_path(backend: str, role: str, index: int) -> Path:
    return slots_dir() / f"{backend}.{role}.{index}"


def try_acquire(capacity: Mapping[str, int], backends: tuple[str, ...], role: str,
                ticket: Ticket) -> tuple[str, int] | None:
    """First free slot in preference order: (backend, fd to release) or None if all are busy."""
    for backend in backends:
        for index in range(capacity.get(backend, 0)):
            fd = _lock(_slot_path(backend, role, index))
            if fd is not None:
                _write(fd, asdict(ticket))
                return backend, fd
    return None


@contextmanager
def _queued(ticket: Ticket) -> Iterator[None]:
    path = queue_dir() / f"{ticket.run_id}.{ticket.role}.{os.getpid()}.{threading.get_ident()}.json"
    fd = _lock(path)
    if fd is None:
        raise DelegateError(f"очередь: билет {path.name} уже занят")
    _write(fd, asdict(ticket))
    try:
        yield
    finally:
        path.unlink(missing_ok=True)
        release(fd)


def capacity(backends: Iterable[Backend], role: str) -> dict[str, int]:
    return {b.name: b.worker_slots if role == "worker" else b.review_slots for b in backends}


@contextmanager
def hold_slot(capacity_by_backend: Mapping[str, int], backends: tuple[str, ...], role: str, ticket: Ticket,
              max_wait_s: float | None = None, poll_s: float | None = None) -> Iterator[str]:
    """Hold a slot on the first idle candidate; wait in the queue while all of them are busy."""
    if not any(capacity_by_backend.get(name, 0) > 0 for name in backends):
        raise DelegateError(f"нет слотов {role} для {', '.join(backends) or 'пустого списка'}: нет в cluster.env?")
    wait_s = QUEUE_MAX_WAIT_S if max_wait_s is None else max_wait_s
    got = try_acquire(capacity_by_backend, backends, role, ticket)
    if got is None:
        with _queued(ticket):
            deadline = time.monotonic() + wait_s
            while got is None:
                if time.monotonic() >= deadline:
                    raise SlotTimeout(f"за {wait_s:g} с не освободился ни один из {', '.join(backends)}")
                time.sleep(POLL_S if poll_s is None else poll_s)
                got = try_acquire(capacity_by_backend, backends, role, ticket)
    backend, fd = got
    try:
        yield backend
    finally:
        release(fd)


def _read_ticket(path: Path) -> Ticket | None:
    try:
        return decode(Ticket, json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError):
        return None  # being written right now or garbage: shown as busy without details


def _probe(path: Path) -> tuple[bool, Ticket | None]:
    fd = _lock(path)
    if fd is not None:
        release(fd)
        return False, None
    return True, _read_ticket(path)


def holders(worker_capacity: Mapping[str, int], review_capacity: Mapping[str, int]) -> tuple[SlotRow, ...]:
    rows = []
    for role, capacity in (("worker", worker_capacity), ("review", review_capacity)):
        for backend, count in capacity.items():
            for index in range(count):
                busy, holder = _probe(_slot_path(backend, role, index))
                unknown = Ticket("?", "?", role, (backend,), 0, 0.0)
                rows.append(SlotRow(backend, role, index, (holder or unknown) if busy else None))
    return tuple(rows)


def waiting() -> tuple[Ticket, ...]:
    """Live queue tickets; tickets of dead processes are removed on the way."""
    found = []
    for path in sorted(queue_dir().glob("*.json")) if queue_dir().is_dir() else ():
        busy, ticket = _probe(path)
        if not busy:
            path.unlink(missing_ok=True)
        elif ticket is not None:
            found.append(ticket)
    return tuple(found)
