import pytest

from localai.textcap import cap_words


def test_empty_text_returns_empty_string():
    assert cap_words("", 10) == ""


def test_whitespace_only_text_returns_empty_string():
    assert cap_words("   \n\t  ", 10) == ""


def test_fewer_words_than_limit_returns_stripped_text():
    assert cap_words("  one two three  ", 5) == "one two three"


def test_exactly_limit_words_keeps_every_word_without_mark():
    assert cap_words("one two three", 3) == "one two three"


def test_more_words_than_limit_keeps_first_limit_and_marks_cut():
    assert cap_words("one two three four five", 3) == "one two three …"


def test_cut_preserves_newlines_and_indentation_of_kept_part():
    text = "first\n    second\nthird fourth fifth"

    assert cap_words(text, 3) == "first\n    second\nthird …"


@pytest.mark.parametrize("limit", [0, -1, -100])
def test_limit_below_one_raises_value_error(limit):
    with pytest.raises(ValueError, match="limit must be >= 1"):
        cap_words("some words", limit)
