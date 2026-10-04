"""netstat on macOS sees every user's listeners (lsof without root sees only ours); the test sandbox
denies them all together with the cluster's own ports."""
import subprocess
from pathlib import Path

import pytest

from localai import listeners, sandbox_policy
from localai.config import Backend
from localai.errors import DelegateError
from localai.listeners import NETSTAT_ARGV, listening_ports, parse_netstat

NETSTAT = """Active Internet connections (including servers)
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)
tcp4       0      0  127.0.0.1.61840        *.*                    LISTEN
tcp46      0      0  *.5432                 *.*                    LISTEN
tcp4       0      0  *.8021                 *.*                    LISTEN
tcp6       0      0  ::1.5554               *.*                    LISTEN
tcp6       0      0  *.5554                 *.*                    LISTEN
tcp4       0      0  127.0.0.2.7000         *.*                    LISTEN
tcp4       0      0  100.80.254.94.8081     *.*                    LISTEN
tcp4       0      0  192.168.1.5.22         *.*                    LISTEN
tcp6       0      0  fe80::1%lo0.631        *.*                    LISTEN
tcp4       0      0  127.0.0.1.50000        127.0.0.1.8765         ESTABLISHED
tcp4       0      0  127.0.0.1.0            *.*                    LISTEN
tcp4       0      0  127.0.0.1.70000        *.*                    LISTEN
garbage
"""


def test_netstat_argv_lists_all_tcp_sockets_numerically():
    assert NETSTAT_ARGV == ("netstat", "-an", "-p", "tcp")


def test_parse_netstat_keeps_loopback_and_wildcard_listeners_only():
    assert parse_netstat(NETSTAT) == (5432, 5554, 7000, 8021, 61840)


def test_parse_netstat_of_empty_text_is_empty():
    assert parse_netstat("") == ()


def _run(stdout, returncode=0):
    calls = []

    def run(argv, **kwargs):
        calls.append((tuple(argv), kwargs))
        return subprocess.CompletedProcess(argv, returncode, stdout, "")
    return run, calls


def test_listening_ports_on_macos_use_netstat():
    run, calls = _run(NETSTAT)

    assert listening_ports(run=run, platform="darwin") == (5432, 5554, 7000, 8021, 61840)
    argv, kwargs = calls[0]
    assert argv == NETSTAT_ARGV and kwargs["timeout"] == listeners.LSOF_TIMEOUT_S and not kwargs.get("shell")


def test_listening_ports_elsewhere_use_lsof():
    run, calls = _run("n*:5432\n")

    assert listening_ports(run=run, platform="linux") == (5432,)
    assert calls[0][0] == listeners.LSOF_ARGV


def test_failing_netstat_is_an_error():
    run, _ = _run("", returncode=2)

    with pytest.raises(DelegateError, match="netstat"):
        listening_ports(run=run, platform="darwin")


def test_blocked_ports_join_cluster_ports_and_open_listeners(monkeypatch):
    monkeypatch.setattr(sandbox_policy, "listening_ports", lambda: (5432, 8765, 9000))
    backend = Backend("mac", "http://127.0.0.1:8080", "m", Path("/k"), False, "/health")

    assert sandbox_policy.blocked_ports((backend,)) == (5432, 8080, 8765, 9000)
