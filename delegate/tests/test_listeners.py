"""Loopback listeners from `lsof -F` output: the test sandbox denies every port that was open before it."""
import subprocess

import pytest

from localai import listeners
from localai.errors import DelegateError
from localai.listeners import LSOF_ARGV, LSOF_TIMEOUT_S, MAX_PORTS, loopback_listeners, parse_lsof

SAMPLE = "\n".join([
    "p871", "f10", "n*:59403", "f11", "n*:59403",
    "p1468", "f123", "n*:5432", "f160", "n0.0.0.0:9092",
    "p2001", "f3", "n127.0.0.1:8765", "f4", "nlocalhost:6379",
    "p2002", "f5", "n[::1]:5554", "f6", "n[::]:8080",
    "p2003", "f7", "n100.80.254.94:8081", "f8", "n192.168.1.5:22",
    "",
])


def test_lsof_argv_lists_tcp_listeners_in_field_format():
    assert LSOF_ARGV == ("lsof", "-nP", "-iTCP", "-sTCP:LISTEN", "-Fn")
    assert LSOF_TIMEOUT_S == 10
    assert MAX_PORTS == 4096


def test_parse_keeps_loopback_and_wildcard_ports_sorted_without_repeats():
    assert parse_lsof(SAMPLE) == (5432, 5554, 6379, 8080, 8765, 9092, 59403)


def test_parse_skips_listeners_bound_to_other_addresses():
    ports = parse_lsof("p1\nf1\nn100.80.254.94:8081\nf2\nn192.168.1.5:22\nf3\nn[fe80::1]:7000\n")

    assert ports == ()


def test_parse_ignores_junk_and_out_of_range_ports():
    text = "\n".join([
        "garbage", "n", "n*:", "n*:abc", "n*:0", "n*:65536", "n*:99999999999999999999",
        "n127.0.0.1:-5", "n*:80x", "x*:81", " n*:82", "n*:65535", "n127.0.0.1:1",
    ])

    assert parse_lsof(text) == (1, 65535)


def test_parse_of_empty_text_is_empty():
    assert parse_lsof("") == ()


def test_parse_caps_the_number_of_ports():
    text = "\n".join(f"n*:{port}" for port in range(1, MAX_PORTS + 500))

    ports = parse_lsof(text)

    assert len(ports) == MAX_PORTS
    assert ports == tuple(range(1, MAX_PORTS + 1))


def _fake_run(calls, returncode=0, stdout="", raises=None):
    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        if raises is not None:
            raise raises
        return subprocess.CompletedProcess(argv, returncode, stdout, "")
    return run


def test_listeners_run_lsof_without_a_shell_and_with_a_timeout():
    calls = []

    ports = loopback_listeners(run=_fake_run(calls, stdout=SAMPLE))

    assert ports == (5432, 5554, 6379, 8080, 8765, 9092, 59403)
    argv, kwargs = calls[0]
    assert list(argv) == list(LSOF_ARGV)
    assert kwargs["timeout"] == LSOF_TIMEOUT_S
    assert kwargs["capture_output"] is True and kwargs["text"] is True
    assert kwargs.get("shell", False) is False
    assert kwargs.get("check", False) is False


def test_lsof_exit_1_without_output_means_no_listeners():
    assert loopback_listeners(run=_fake_run([], returncode=1, stdout="")) == ()


@pytest.mark.parametrize("returncode", [2, 127, -9])
def test_other_lsof_failures_are_errors(returncode):
    with pytest.raises(DelegateError, match="lsof"):
        loopback_listeners(run=_fake_run([], returncode=returncode, stdout="n*:5432\n"))


@pytest.mark.parametrize("exc", [FileNotFoundError("lsof"), PermissionError("no"),
                                 subprocess.TimeoutExpired("lsof", 10)])
def test_missing_or_hanging_lsof_is_an_error(exc):
    with pytest.raises(DelegateError, match="lsof"):
        loopback_listeners(run=_fake_run([], raises=exc))


def test_default_runner_is_subprocess_run(monkeypatch):
    calls = []
    monkeypatch.setattr(listeners.subprocess, "run", _fake_run(calls, stdout="n*:5432\n"))

    assert loopback_listeners() == (5432,)
    assert len(calls) == 1
