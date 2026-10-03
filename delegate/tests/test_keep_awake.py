import os

import pytest

from localai import cli


@pytest.fixture
def spawned(monkeypatch):
    calls = []
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(cli.subprocess, "Popen", lambda argv, **kw: calls.append((argv, kw)))
    return calls


@pytest.mark.parametrize("command", ["run", "answer", "auto", "resume", "autopilot"])
def test_long_commands_keep_the_mac_awake_while_they_live(spawned, command):
    cli.keep_awake(command)

    argv, kw = spawned[0]
    assert argv == ["/usr/bin/caffeinate", "-i", "-s", "-w", str(os.getpid())]
    assert kw["start_new_session"] is True


def test_short_commands_do_not(spawned):
    cli.keep_awake("status")

    assert spawned == []


def test_a_missing_caffeinate_is_not_fatal(monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "darwin")

    def boom(*a, **kw):
        raise OSError("no caffeinate")

    monkeypatch.setattr(cli.subprocess, "Popen", boom)

    cli.keep_awake("run")  # no exception
