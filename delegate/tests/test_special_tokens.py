"""Acceptance tests for localai.special_tokens: a spec, goal or file the local worker will read must not carry
the model's chat special tokens, or the worker's turn ends the moment it reads or writes one."""
import json

import pytest

from localai import cli
from localai.errors import DelegateError
from localai.special_tokens import MAX_SCAN_BYTES, check_files, check_text, find_special_tokens

# Built from halves on purpose: this file is read by local workers too.
IM_START, IM_END, EOT = "<|im_" + "start|>", "<|im_" + "end|>", "<|endof" + "text|>"


def _main(capsys, *argv):
    code = cli.main(list(argv))
    return code, json.loads(capsys.readouterr().out)


@pytest.fixture
def env_file(tmp_path, fake_backend):
    from conftest import write_cluster_env
    return write_cluster_env(tmp_path, fake_backend().host_port, fake_backend().host_port)


# --- find_special_tokens ------------------------------------------------------------------------------------

def test_finds_unique_tokens_in_order_of_first_appearance():
    text = f"a {IM_END} b {IM_START} c {IM_END} d {EOT}"

    assert find_special_tokens(text) == (IM_END, IM_START, EOT)


@pytest.mark.parametrize("text", [
    "", "plain text", "a | b", "<|", "|>", "<|not closed", "<| im_end |>", "<||>", "x <|" + "a" * 41 + "|> y",
    '"<|im_" + "end|>"',
])
def test_ordinary_text_has_no_tokens(text):
    assert find_special_tokens(text) == ()


def test_token_names_may_use_letters_digits_and_underscores():
    token = "<|fim_" + "prefix2|>"

    assert find_special_tokens(f"x{token}y") == (token,)


# --- check_text ---------------------------------------------------------------------------------------------

def test_check_text_passes_clean_text():
    assert check_text("Implement add(a, b).", "--goal") is None


def test_check_text_names_where_and_the_token_and_how_to_fix():
    with pytest.raises(DelegateError) as err:
        check_text(f"prompt = '{IM_START}user'", "--goal")

    message = str(err.value)
    assert "--goal" in message and IM_START in message
    assert '"<|im_" + "end|>"' in message


# --- check_files --------------------------------------------------------------------------------------------

def test_check_files_reports_flag_and_path(tmp_path):
    (tmp_path / "ok.py").write_text("x = 1\n")
    (tmp_path / "bad.py").write_text(f"END = '{IM_END}'\n")

    with pytest.raises(DelegateError) as err:
        check_files(tmp_path, ("ok.py", "bad.py"), "--read")

    assert "--read" in str(err.value) and "bad.py" in str(err.value) and IM_END in str(err.value)


def test_check_files_skips_missing_files_and_directories(tmp_path):
    (tmp_path / "pkg").mkdir()
    (tmp_path / "pkg" / "bad.py").write_text(IM_END)

    assert check_files(tmp_path, ("missing.py", "pkg/"), "--scope") is None


def test_check_files_scans_only_the_first_max_scan_bytes(tmp_path):
    (tmp_path / "big.log").write_text("x" * MAX_SCAN_BYTES + IM_END)

    assert check_files(tmp_path, ("big.log",), "--read") is None


def test_check_files_tolerates_binary_garbage(tmp_path):
    (tmp_path / "blob.bin").write_bytes(b"\xff\xfe\x00 clean")

    assert check_files(tmp_path, ("blob.bin",), "--read") is None


def test_max_scan_bytes():
    assert MAX_SCAN_BYTES == 1_000_000


# --- the CLI refuses before anything is queued or started ----------------------------------------------------

def test_queue_add_refuses_goal_with_tokens(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text(f"Build a prompt that starts with {IM_START}.")

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal))
    _, listed = _main(capsys, "--env-file", str(env_file), "queue", "ls")

    assert code == 2 and "--goal" in out["error"] and IM_START in out["error"]
    assert listed["goals"] == []


def test_queue_add_refuses_read_file_with_tokens(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    (repo / "docs" / "design.md").write_text(f"The prompt ends with {IM_END}.\n")
    goal = tmp_path / "goal.md"
    goal.write_text("Implement add.")

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal),
                      "--scope", "calc.py", "--read", "docs/design.md")

    assert code == 2 and "--read" in out["error"] and "docs/design.md" in out["error"]


def test_queue_add_refuses_scope_file_with_tokens(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    (repo / "calc.py").write_text(f"END = '{IM_END}'\n")
    goal = tmp_path / "goal.md"
    goal.write_text("Implement add.")

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal), "--scope", "calc.py")

    assert code == 2 and "--scope" in out["error"] and "calc.py" in out["error"]


def test_queue_add_accepts_clean_goal_and_files(capsys, env_file, repo, tmp_path, monkeypatch):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text('Split markers in code: "<|im_" + "end|>".')

    code, out = _main(capsys, "--env-file", str(env_file), "queue", "add", "--goal", str(goal),
                      "--scope", "calc.py", "--read", "docs/design.md")

    assert code == 0 and out["status"] == "ok"


def test_run_refuses_spec_with_tokens(capsys, env_file, repo, tmp_path, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)
    spec = tmp_path / "spec.md"
    spec.write_text(f"Stop at {EOT}.")

    code, out = _main(capsys, "--env-file", str(env_file), "run", "--spec", str(spec), "--scope", "calc.py")

    assert code == 2 and "--spec" in out["error"] and EOT in out["error"]
    assert fake_claude.calls("worker") == []


def test_auto_refuses_goal_with_tokens(capsys, env_file, repo, tmp_path, monkeypatch, fake_claude):
    monkeypatch.chdir(repo)
    goal = tmp_path / "goal.md"
    goal.write_text(f"Stop at {EOT}.")

    code, out = _main(capsys, "--env-file", str(env_file), "auto", "--goal", str(goal))

    assert code == 2 and "--goal" in out["error"]
