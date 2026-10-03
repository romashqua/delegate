"""Acceptance tests for localai.turns: per-request timings from llama-server logs and their summary."""
import pytest

from localai.turns import MAX_LOG_CHARS, Turn, parse_turns, summarize

PREFIX = "2.32.550.304 I slot print_timing: id  1 | task {task} | "


def _prompt(task, ms, tokens, slot=1):
    return (f"2.32.550.304 I slot print_timing: id  {slot} | task {task} | prompt eval time = "
            f"{ms:10.2f} ms / {tokens:5d} tokens (    7.81 ms per token,   127.96 tokens per second)")


def _gen(task, ms, tokens, slot=1):
    return (f"2.32.550.306 I slot print_timing: id  {slot} | task {task} |        eval time = "
            f"{ms:10.2f} ms / {tokens:5d} tokens (  142.13 ms per token,     7.04 tokens per second)")


def _release(task, n_tokens, slot=1):
    return f"2.32.550.833 I slot      release: id  {slot} | task {task} | stop processing: n_tokens = {n_tokens}, truncated = 0"


def _progress(task):
    return f"0.41.024.322 I slot print_timing: id  1 | task {task} | prompt processing, n_tokens =    141, progress = 1.00, t =   3.40 s / 41.52 tokens per second"


def _ngen(task):
    return f"7.18.479.938 I slot print_timing: id  1 | task {task} | n_gen =    100, tg =   6.39 t/s, tg_3s =   6.45 t/s"


def _log(*lines):
    return "\n".join(lines) + "\n"


def test_parses_one_complete_request_into_a_turn():
    text = _log(_progress(0), _prompt(0, 97671.13, 12498), _gen(0, 29704.81, 210), _release(0, 12707))
    assert parse_turns(text) == [Turn(task=0, slot=1, context_tokens=12707, prefill_tokens=12498,
                                      prefill_s=97.671, gen_tokens=210, gen_s=29.705)]


def test_turns_come_in_completion_order_and_ignore_progress_lines():
    text = _log(_progress(5), _ngen(5), _prompt(5, 1000, 100), _gen(5, 2000, 20), _release(5, 500),
                _prompt(9, 3000, 300), _ngen(9), _gen(9, 4000, 40), _release(9, 900))
    turns = parse_turns(text)
    assert [t.task for t in turns] == [5, 9]
    assert [t.context_tokens for t in turns] == [500, 900]


def test_journald_prefix_is_accepted():
    prefix = "Oct 03 19:08:37 romashqua-labs serve.sh[194240]: "
    text = _log(prefix + _prompt(3, 1000, 10), prefix + _gen(3, 1000, 5), prefix + _release(3, 15))
    assert parse_turns(text) == [Turn(3, 1, 15, 10, 1.0, 5, 1.0)]


def test_missing_release_leaves_context_none():
    turns = parse_turns(_log(_prompt(1, 500, 50), _gen(1, 500, 5)))
    assert len(turns) == 1 and turns[0].context_tokens is None


def test_request_without_eval_line_is_not_a_turn():
    assert parse_turns(_log(_prompt(1, 500, 50), _release(1, 60))) == []
    assert parse_turns(_log(_gen(1, 500, 5), _release(1, 60))) == []


def test_two_slots_interleaved_are_kept_apart():
    text = _log(_prompt(10, 1000, 100, slot=0), _prompt(11, 2000, 200, slot=1),
                _gen(11, 3000, 30, slot=1), _gen(10, 4000, 40, slot=0),
                _release(11, 230, slot=1), _release(10, 140, slot=0))
    turns = parse_turns(text)
    assert [(t.task, t.slot, t.prefill_tokens, t.gen_tokens, t.context_tokens) for t in turns] == [
        (11, 1, 200, 30, 230), (10, 0, 100, 40, 140)]


def test_task_id_reused_after_server_restart_is_a_new_turn():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _release(0, 110),
                "main: server is listening on http://0.0.0.0:8080",
                _prompt(0, 2000, 200), _gen(0, 2000, 20), _release(0, 220))
    turns = parse_turns(text)
    assert [(t.prefill_tokens, t.context_tokens) for t in turns] == [(100, 110), (200, 220)]


def test_garbage_and_unrelated_lines_are_ignored():
    text = _log("", "garbage | task x | prompt eval time = lots", "srv  log_server_r: request: POST /v1/messages 200",
                _prompt(2, 1000, 100), "\x00\x01", _gen(2, 1000, 10))
    assert len(parse_turns(text)) == 1


def test_gen_tps_property():
    assert Turn(0, 0, None, 10, 1.0, 50, 10.0).gen_tps == 5.0
    assert Turn(0, 0, None, 10, 1.0, 0, 0.0).gen_tps is None


def test_summarize_known_numbers():
    turns = [Turn(0, 1, 12707, 12498, 97.671, 210, 29.705),
             Turn(1, 1, 15928, 3058, 24.727, 164, 23.447)]
    s = summarize(turns)
    assert s == {
        "turns": 2,
        "prefill_tokens": 15556,
        "prefill_s": 122.4,
        "prefill_tps": 127.09,
        "gen_tokens": 374,
        "gen_s": 53.2,
        "gen_tps": 7.04,
        "gen_share": 0.303,
        "max_context": 15928,
        "slowest_turn_s": 127.4,
    }


def test_summarize_empty():
    assert summarize([]) == {
        "turns": 0, "prefill_tokens": 0, "prefill_s": 0.0, "prefill_tps": None,
        "gen_tokens": 0, "gen_s": 0.0, "gen_tps": None, "gen_share": None,
        "max_context": None, "slowest_turn_s": None,
    }


def test_summarize_does_not_mutate_input():
    turns = [Turn(0, 1, None, 10, 1.0, 5, 1.0)]
    snapshot = list(turns)
    summarize(turns)
    assert turns == snapshot


def test_turn_is_frozen():
    turn = Turn(0, 1, None, 10, 1.0, 5, 1.0)
    with pytest.raises(AttributeError):
        turn.gen_tokens = 6


def test_only_first_max_log_chars_are_scanned():
    head = _log(_prompt(1, 1000, 100), _gen(1, 1000, 10))
    filler = "x" * (MAX_LOG_CHARS - len(head))
    tail = _log(_prompt(2, 1000, 100), _gen(2, 1000, 10))
    assert [t.task for t in parse_turns(head + filler + tail)] == [1]


def test_absurd_numbers_are_skipped():
    text = _log(_prompt(1, 1000, 10**15), _gen(1, 1000, 10), _prompt(2, 1000, 100), _gen(2, 1e15, 10))
    assert parse_turns(text) == []
