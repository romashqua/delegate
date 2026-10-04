"""Loopback listeners from `lsof -F` output: the test sandbox denies every port that was open before it."""
from __future__ import annotations

import re
import subprocess
from typing import Callable

from .errors import DelegateError

LSOF_ARGV = ("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn")
LSOF_TIMEOUT_S = 10
MAX_PORTS = 4096
# Only addresses reachable through loopback (or bound to all interfaces) matter here.
LOOPBACK_HOSTS = frozenset({"*", "localhost", "127.0.0.1", "0.0.0.0", "[::1]", "[::]"})
PORT_RE = re.compile(r"\d+", re.ASCII)


def parse_lsof(text: str) -> tuple[int, ...]:
    """Loopback ports from `lsof -F` output: no repeats, ascending, at most MAX_PORTS smallest."""
    ports = set()
    for line in text.splitlines():
        if not line.startswith("n"):
            continue
        host, _, port = line[1:].rpartition(":")
        if host not in LOOPBACK_HOSTS or PORT_RE.fullmatch(port) is None:
            continue
        value = int(port)
        if 1 <= value <= 65535:
            ports.add(value)
    return tuple(sorted(ports)[:MAX_PORTS])


def loopback_listeners(run: Callable[..., subprocess.CompletedProcess] | None = None) -> tuple[int, ...]:
    """Run lsof for TCP listeners and parse the loopback ports; DelegateError on any other failure."""
    run = run or subprocess.run
    try:
        proc = run(LSOF_ARGV, capture_output=True, text=True, timeout=LSOF_TIMEOUT_S, check=False)
    except OSError as exc:
        raise DelegateError(f"lsof: не удалось запустить ({exc})") from exc
    except subprocess.TimeoutExpired as exc:
        raise DelegateError(f"lsof: не ответил за {LSOF_TIMEOUT_S} секунд") from exc
    if proc.returncode not in (0, 1):
        raise DelegateError(f"lsof: завершился с кодом {proc.returncode}")
    return parse_lsof(proc.stdout)
