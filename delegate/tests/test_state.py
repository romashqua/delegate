import json
import stat
import time
from dataclasses import replace

import pytest

from localai import state as st
from localai.errors import DelegateError
from localai.review import Review


def _state(run_id="20261002-120000-abcdef", **overrides):
    request = st.RunRequest(
        repo="/repo", spec="do it", scope=("calc.py",), read=(), test="pytest", size="small", worker="auto",
        reviewer="auto", fix_rounds=1, questions="session", arbiter="session", timeout_s=600,
    )
    round_ = st.Round(
        index=0, by="worker", worker_ok=True, worker_error=None, changed=("calc.py",), ignored=(), violations=(),
        commit="a" * 40, tests_passed=True, test_tail="", test_error=None,
        review=Review("ok", (), "lenovo", "qwen"), seconds=1.5,
    )
    base = dict(
        run_id=run_id, request=request, branch=f"local-ai/{run_id}", worktree="/wt", base_commit="b" * 40,
        base_ref="main", head="a" * 40, gitfile="gitdir: /x", worker=st.Target("mac", "qwen3.8-27b"),
        reviewer=st.Target("lenovo", "qwen"), notes=("note",), session_id="0d084822-8156-450e-8e04-b90dced0f4c2",
        questions=(st.QA("q?", "a!", "architect"),), rounds=(round_,), read_hashes=(("docs/a.md", "sha256:x"),),
        baseline=(("x.log", "sha256:y"),), phase="done", status="ok", error=None,
        arbiter=st.ArbiterView("approve", "fine"), started_at=time.time() - 5, ended_at=time.time(),
    )
    return st.RunState(**{**base, **overrides})


def test_round_trip_preserves_everything():
    original = _state()

    st.save_state(original)

    assert st.load_state(original.run_id) == original


def test_state_file_and_dir_are_private():
    st.save_state(_state())

    path = st.run_dir("20261002-120000-abcdef") / "state.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


@pytest.mark.parametrize("run_id", ["../../etc", "20261002-120000-ABCDEF", "x", "20261002-120000-abcdef/.."])
def test_invalid_run_ids_are_rejected(run_id):
    """Like HANDOFF MEDIUM 5 (_prune by id from JSON): ids are validated before touching paths."""
    with pytest.raises(DelegateError, match="RUN_ID"):
        st.run_dir(run_id)


def test_auto_ids_are_valid():
    assert st.run_dir("auto-20261002-120000-abcdef").name == "auto-20261002-120000-abcdef"


def test_missing_run_is_reported():
    with pytest.raises(DelegateError, match="нет запуска"):
        st.load_state("20261002-120000-000000")


def _tamper(field, value):
    state = _state()
    st.save_state(state)
    path = st.run_dir(state.run_id) / "state.json"
    data = json.loads(path.read_text())
    data[field] = value
    path.write_text(json.dumps(data))
    return state.run_id


@pytest.mark.parametrize(
    ("field", "value"),
    [("session_id", "--dangerously-skip-permissions"), ("phase", "weird"), ("rounds", "nope"),
     ("run_id", "20261002-120000-ffffff"), ("started_at", True)],
)
def test_tampered_state_is_rejected(field, value):
    run_id = _tamper(field, value)

    with pytest.raises(DelegateError, match="state.json"):
        st.load_state(run_id)


def test_lock_prevents_parallel_processing():
    st.save_state(_state())

    with st.run_lock("20261002-120000-abcdef"):
        with pytest.raises(DelegateError, match="занят"):
            with st.run_lock("20261002-120000-abcdef"):
                pass


def test_iter_states_skips_broken_files():
    st.save_state(_state())
    st.save_state(_state(run_id="20261002-130000-abcdef", status="tests_failed"))
    broken = st.runs_dir() / "20261002-140000-abcdef"
    broken.mkdir()
    (broken / "state.json").write_text("{")

    states, skipped = st.iter_states()

    assert sorted(s.run_id for s in states) == ["20261002-120000-abcdef", "20261002-130000-abcdef"]
    assert skipped == 1


def test_new_run_id_format():
    run_id = st.new_run_id()

    assert st.run_dir(run_id).name == run_id
    assert replace(_state(), run_id=run_id).run_id == run_id


def test_state_saved_before_the_integration_field_still_loads():
    original = _state()
    st.save_state(original)
    path = st.run_dir(original.run_id) / "state.json"
    data = json.loads(path.read_text())
    del data["request"]["integration"]
    del data["rounds"][0]["integration_passed"]
    path.write_text(json.dumps(data))

    loaded = st.load_state(original.run_id)

    assert loaded.request.integration == () and loaded.rounds[0].integration_passed is None
    assert loaded == original
