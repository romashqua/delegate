import json
import threading

from localai import webstream
from localai.auto_state import AutoState, save_auto
from localai.state import RunRequest, RunState, Target, save_state


def _save(run_id="20261002-120000-abcdef", status="ok"):
    request = RunRequest("/repo", "spec", ("a.py",), (), None, "small", "auto", "auto", 1, "session", "session", 60)
    save_state(RunState(run_id, request, "b", "/wt", "base", "main", "h", "g", Target("mac", "m"), None, (), None,
                        (), (), (), (), "done", status, None, None, 1.0, 2.0))


def _events(raw: bytes) -> list[tuple[str, dict]]:
    found = []
    for frame in raw.decode("utf-8").split("\n\n"):
        lines = dict(line.split(": ", 1) for line in frame.splitlines() if ": " in line)
        if lines:
            found.append((lines["event"], json.loads(lines["data"])))
    return found


def test_sse_frame_is_one_event_with_compact_json():
    assert webstream.sse("live", {"a": "ж"}) == 'event: live\ndata: {"a": "ж"}\n\n'.encode("utf-8")


def test_fingerprint_changes_when_a_state_is_written_or_updated():
    empty = webstream.runs_fingerprint()
    _save()
    one = webstream.runs_fingerprint()
    _save(status="tests_failed")
    save_auto(AutoState("auto-20261002-130000-abcdef", "/repo", "g", None, "b", "/wt", "base", "main", (), "done",
                        "ok", None, "", None, "", (), None, 1.0, 2.0))

    assert empty == (0, 0)
    assert one[0] == 1 and webstream.runs_fingerprint()[0] == 2
    assert webstream.runs_fingerprint() != one


def test_pump_sends_live_every_tick_and_changed_only_after_a_change():
    stop, chunks, ticks = threading.Event(), [], []

    def snapshot():
        ticks.append(1)
        if len(ticks) == 2:
            _save()
        if len(ticks) == 3:
            stop.set()
        return {"tick": len(ticks)}

    webstream.pump(chunks.append, snapshot, stop, interval=0)

    assert [name for name, _ in _events(b"".join(chunks))] == ["live", "live", "changed", "live"]


def test_pump_reports_snapshot_errors_as_events_and_keeps_going(capsys):
    stop, chunks, calls = threading.Event(), [], []

    def snapshot():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        stop.set()
        return {"ok": True}

    webstream.pump(chunks.append, snapshot, stop, interval=0)

    events = _events(b"".join(chunks))
    assert events[0] == ("error", {"error": "RuntimeError"}) and events[1] == ("live", {"ok": True})
    assert "boom" in capsys.readouterr().err
