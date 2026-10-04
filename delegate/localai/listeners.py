"""Loopback listeners from `lsof -F` or `netstat` output: the test sandbox denies every port that was open
before it. On macOS netstat is used: it sees every user's sockets, lsof without root only ours."""
from __future__ import annotations

import re
import subprocess
import sys
from typing import Callable

from .errors import DelegateError

LSOF_ARGV = ("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn")
LSOF_TIMEOUT_S = 10
MAX_PORTS = 4096
# Only addresses reachable through loopback (or bound to all interfaces) matter here.
LOOPBACK_HOSTS = frozenset({"*", "localhost", "127.0.0.1", "0.0.0.0", "[::1]", "[::]"})
PORT_RE = re.compile(r"\d+", re.ASCII)
NETSTAT_ARGV = ("netstat", "-an", "-p", "tcp")
# netstat writes the local address as HOST.PORT; loopback is all of 127/8 and ::1, wildcards are * and ::
NETSTAT_LOOPBACK = re.compile(r"(?:\*|::|::1|0\.0\.0\.0|127(?:\.\d{1,3}){3})", re.ASCII)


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
    return _ports(ports)


def _ports(text_ports: set[int]) -> tuple[int, ...]:
    return tuple(sorted(text_ports)[:MAX_PORTS])


def parse_netstat(text: str) -> tuple[int, ...]:
    """Loopback and wildcard TCP listeners from `netstat -an -p tcp` (macOS); junk lines are skipped."""
    ports = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 6 or not fields[0].startswith("tcp") or fields[-1] != "LISTEN":
            continue
        host, _, port = fields[3].rpartition(".")
        if NETSTAT_LOOPBACK.fullmatch(host) and PORT_RE.fullmatch(port) and 1 <= int(port) <= 65535:
            ports.add(int(port))
    return _ports(ports)


def _scan(argv: tuple[str, ...], run: Callable[..., subprocess.CompletedProcess] | None) -> str:
    """stdout of a listener scan; exit 1 (lsof: nothing found) is not an error."""
    run = run or subprocess.run
    tool = argv[0]
    try:
        proc = run(argv, capture_output=True, text=True, timeout=LSOF_TIMEOUT_S, check=False)
    except OSError as exc:
        raise DelegateError(f"{tool}: не удалось запустить ({exc})") from exc
    except subprocess.TimeoutExpired as exc:
        raise DelegateError(f"{tool}: не ответил за {LSOF_TIMEOUT_S} секунд") from exc
    if proc.returncode not in (0, 1):
        raise DelegateError(f"{tool}: завершился с кодом {proc.returncode}")
    return proc.stdout


def loopback_listeners(run: Callable[..., subprocess.CompletedProcess] | None = None) -> tuple[int, ...]:
    """Run lsof for TCP listeners and parse the loopback ports; DelegateError on any other failure."""
    return parse_lsof(_scan(LSOF_ARGV, run))


def listening_ports(run: Callable[..., subprocess.CompletedProcess] | None = None,
                    platform: str = sys.platform) -> tuple[int, ...]:
    """Loopback listeners open right now, by netstat on macOS and lsof elsewhere."""
    if platform == "darwin":
        return parse_netstat(_scan(NETSTAT_ARGV, run))
    return loopback_listeners(run)
