"""Subprocess plumbing: allowlisted environments, timeouts that kill the whole group, private logs."""
from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping, Sequence

BASE_ENV_NAMES = frozenset({"PATH", "LANG", "TERM", "TMPDIR", "USER", "SHELL", "HOME", "LOGNAME"})
EXIT_NOT_STARTED = 127
DEFAULT_TAIL_LINES = 40
DRAIN_TIMEOUT_S = 5
WATCH_TICK_S = 0.25
PUMP_CHUNK = 65536
# Process groups started by any thread; a SIGTERM/SIGINT of delegate kills them all (auto mode).
_LIVE_GROUPS: set[int] = set()
_LIVE_LOCK = threading.Lock()
_STOPPING = threading.Event()


@dataclass(frozen=True)
class CommandResult:
    exit_code: int | None  # None: killed on timeout
    stdout: str
    stderr: str
    timed_out: bool

    def tail(self, lines: int = DEFAULT_TAIL_LINES) -> str:
        text = f"{self.stdout}\n{self.stderr}".strip()
        return "\n".join(text.splitlines()[-lines:])


def allowlisted_env(source: Mapping[str, str], extra: Mapping[str, str] | None = None) -> dict[str, str]:
    """Only harmless basics survive; secrets such as *_TOKEN or cloud keys never reach a child."""
    kept = {name: value for name, value in source.items() if name in BASE_ENV_NAMES or name.startswith("LC_")}
    return {**kept, **(extra or {})}


def write_private(path: Path, text: str) -> None:
    """Write a file only the owner can read; parent directories are created with 0700."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        os.fchmod(handle.fileno(), 0o600)
        handle.write(text)


def append_private(path: Path, line: str) -> None:
    """Append one line to an owner-only log (ask.jsonl)."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, (line.rstrip("\n") + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def stopping() -> bool:
    """True once a signal asked delegate to stop: start nothing new."""
    return _STOPPING.is_set()


def stop_all() -> None:
    """Called from the signal handler: no new children, kill the running ones in every thread."""
    _STOPPING.set()
    with _LIVE_LOCK:
        groups = tuple(_LIVE_GROUPS)
    for pgid in groups:
        try:
            os.killpg(pgid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass  # already gone


def _decode(data: bytes | None) -> str:
    return (data or b"").decode("utf-8", errors="replace")


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass  # the group is already gone


def _communicate(proc: subprocess.Popen, stdin_text: str | None, timeout_s: float) -> CommandResult:
    data = None if stdin_text is None else stdin_text.encode("utf-8")
    try:
        out, err = proc.communicate(data, timeout=timeout_s)
        return CommandResult(proc.returncode, _decode(out), _decode(err), False)
    except subprocess.TimeoutExpired:
        _kill_group(proc)
        try:
            out, err = proc.communicate(timeout=DRAIN_TIMEOUT_S)
        except subprocess.TimeoutExpired:  # an escaped grandchild still holds the pipes
            proc.kill()
            out, err = b"", b""
        return CommandResult(None, _decode(out), _decode(err) + f"\n[таймаут {timeout_s:g} с]", True)
    except BaseException:
        _kill_group(proc)  # SIGTERM/Ctrl-C of delegate must not leave workers running
        raise


def _pump(stream, sink: list[bytes], last_output: list[float]) -> None:
    for chunk in iter(lambda: stream.read1(PUMP_CHUNK), b""):
        sink.append(chunk)
        last_output[0] = time.monotonic()


def _feed(proc: subprocess.Popen, data: bytes | None) -> None:
    if proc.stdin is None:
        return
    try:
        if data:
            proc.stdin.write(data)
        proc.stdin.close()
    except (BrokenPipeError, OSError):
        pass  # the child stopped reading


def _communicate_watched(proc: subprocess.Popen, stdin_text: str | None, timeout_s: float,
                         idle_s: float) -> CommandResult:
    """Like _communicate, plus a watchdog: no stdout/stderr for idle_s seconds kills the group.
    A hung flutter_tester sat at 0% CPU until the overall timeout (s316-18, W3-A1-D17: 600 s of an idle node)."""
    out: list[bytes] = []
    err: list[bytes] = []
    started = time.monotonic()
    last_output = [started]
    pumps = [threading.Thread(target=_pump, args=(proc.stdout, out, last_output), daemon=True),
             threading.Thread(target=_pump, args=(proc.stderr, err, last_output), daemon=True)]
    for pump in pumps:
        pump.start()
    _feed(proc, None if stdin_text is None else stdin_text.encode("utf-8"))
    note = ""
    try:
        while proc.poll() is None:
            now = time.monotonic()
            if now - started >= timeout_s:
                note = f"\n[таймаут {timeout_s:g} с]"
            elif now - last_output[0] >= idle_s:
                note = f"\n[нет вывода {idle_s:g} с]"
            if note:
                _kill_group(proc)
                break
            time.sleep(min(WATCH_TICK_S, idle_s / 4))
    except BaseException:
        _kill_group(proc)  # SIGTERM/Ctrl-C of delegate must not leave workers running
        raise
    for pump in pumps:
        pump.join(DRAIN_TIMEOUT_S)  # an escaped grandchild may still hold the pipes
    if note:
        proc.kill()
        proc.wait()
        return CommandResult(None, _decode(b"".join(out)), _decode(b"".join(err)) + note, True)
    return CommandResult(proc.returncode, _decode(b"".join(out)), _decode(b"".join(err)), False)


def run_process(
    argv: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_s: float,
    stdin_text: str | None = None,
    log_path: Path | None = None,
    idle_s: float | None = None,
) -> CommandResult:
    """Run argv in its own session; argv must never contain secrets because it is logged."""
    if _STOPPING.is_set():
        return CommandResult(EXIT_NOT_STARTED, "", "delegate останавливается", False)
    try:
        proc = subprocess.Popen(
            list(argv), cwd=cwd, env=dict(env), start_new_session=True,
            stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
    except OSError as exc:
        result = CommandResult(EXIT_NOT_STARTED, "", f"не запускается {argv[0]}: {exc}", False)
    else:
        with _LIVE_LOCK:
            _LIVE_GROUPS.add(proc.pid)
        try:
            if idle_s is None:
                result = _communicate(proc, stdin_text, timeout_s)
            else:
                result = _communicate_watched(proc, stdin_text, timeout_s, idle_s)
        finally:
            with _LIVE_LOCK:
                _LIVE_GROUPS.discard(proc.pid)
    if log_path is not None:
        write_private(log_path, f"$ {' '.join(argv)}\n[exit {result.exit_code}]\n{result.stdout}\n{result.stderr}")
    return result
