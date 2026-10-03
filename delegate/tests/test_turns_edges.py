"""Edge cases of localai.turns found by the arbiter: a release binds only to the turn it ends, never to an
older turn with a reused (slot, task) key, and a release line cut at MAX_LOG_CHARS is not a context size."""
from localai.turns import MAX_LOG_CHARS, parse_turns
from test_turns import _gen, _log, _prompt, _release

RESTART = "main: server is listening on http://0.0.0.0:8080"


def _contexts(text):
    return [(t.prefill_tokens, t.context_tokens) for t in parse_turns(text)]


def test_release_of_a_newer_unfinished_request_leaves_the_old_turn_alone():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _release(0, 110),
                RESTART, _prompt(0, 2000, 200), _release(0, 999))

    assert _contexts(text) == [(100, 110)]


def test_junk_release_of_a_newer_unfinished_request_does_not_drop_the_old_turn():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _release(0, 110),
                RESTART, _prompt(0, 2000, 200), _release(0, 10**13))

    assert _contexts(text) == [(100, 110)]


def test_newer_prompt_before_the_old_release_unbinds_the_old_turn():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _prompt(0, 2000, 200), _release(0, 999))

    assert _contexts(text) == [(100, None)]


def test_a_second_release_does_not_overwrite_the_first():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _release(0, 110), _release(0, 999))

    assert _contexts(text) == [(100, 110)]


def test_junk_second_release_does_not_drop_a_released_turn():
    text = _log(_prompt(0, 1000, 100), _gen(0, 1000, 10), _release(0, 110), _release(0, 10**13))

    assert _contexts(text) == [(100, 110)]


def test_release_cut_at_the_scan_limit_is_not_a_context_size():
    full = _release(1, 12707)
    cut_at = full.index("12707") + len("127")
    body = _log(_prompt(1, 1000, 100), _gen(1, 1000, 10)) + full[:cut_at]
    filler = "x" * (MAX_LOG_CHARS - len(body) - 1) + "\n"
    text = filler + body + full[cut_at:] + "\n"
    assert len(filler + body) == MAX_LOG_CHARS

    assert _contexts(text) == [(100, None)]


def test_whole_release_line_still_sets_the_context():
    assert _contexts(_log(_prompt(1, 1000, 100), _gen(1, 1000, 10), _release(1, 12707))) == [(100, 12707)]
