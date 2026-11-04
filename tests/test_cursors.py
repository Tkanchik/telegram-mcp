import pytest

from telegram_mcp.adapters.common import decode_cursor, encode_cursor
from telegram_mcp.errors import TelegramError


@pytest.mark.parametrize("value", ["not-a-number", -1.5, True, None, {}, []])
def test_cursor_rejects_wrong_value_type(value):
    with pytest.raises(TelegramError, match="INVALID_CURSOR"):
        decode_cursor(encode_cursor(["p", "history"], value), ["p", "history"], 0)


def test_cursor_is_bound_to_profile_and_query():
    cursor = encode_cursor(["p", "search", "hello"], 42)
    with pytest.raises(TelegramError, match="INVALID_CURSOR"):
        decode_cursor(cursor, ["other", "search", "hello"], 0)


def test_search_cursor_rejects_malformed_nested_state():
    with pytest.raises(TelegramError, match="INVALID_CURSOR"):
        decode_cursor(encode_cursor(["p"], [0]), ["p"], [0, None])
