"""Server-controlled text made safe for messages and logs (``tradesmart._text``)."""

from __future__ import annotations

import pytest

from tradesmart._text import EMSG_LIMIT, VALUE_LIMIT, clean_server_text


def test_limits() -> None:
    assert (EMSG_LIMIT, VALUE_LIMIT) == (2000, 500)


@pytest.mark.parametrize(
    "char",
    [
        "\x00",
        "\x1f",
        "\x7f",
        "\x9f",
        "\u202a",
        "\u202e",
        "\u2066",
        "\u2069",
        "\r",
        "\n",
        "\t",
    ],
)
def test_control_and_bidi_become_spaces(char: str) -> None:
    assert clean_server_text(f"a{char}b") == "a b"


@pytest.mark.parametrize("char", [" ", "\xa0", " ", "⁥", "⁪"])
def test_neighbours_untouched(char: str) -> None:
    assert clean_server_text(f"a{char}b") == f"a{char}b"


def test_cut_with_ellipsis() -> None:
    assert clean_server_text("abcdef", 3) == "abc…"
    assert clean_server_text("abc", 3) == "abc"
    assert clean_server_text("", 3) == ""
    assert clean_server_text("x" * 10_000) == "x" * 10_000  # None limit never cuts


def test_cut_never_splits_astral() -> None:
    assert clean_server_text("ab\U0001f600cd", 3) == "ab\U0001f600…"


def test_no_trim_no_collapse() -> None:
    assert clean_server_text("  a\n\nb ") == "  a  b "
