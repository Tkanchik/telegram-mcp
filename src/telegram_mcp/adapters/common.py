import base64
import json
from datetime import UTC, datetime

from ..errors import TelegramError


def timestamp(value: int | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(value, UTC).isoformat().replace("+00:00", "Z")


def encode_cursor(scope: list, value) -> str:
    return base64.urlsafe_b64encode(json.dumps([scope, value]).encode()).decode()


def decode_cursor(cursor: str | None, scope: list, default):
    if cursor is None:
        return default
    try:
        if len(cursor) > 4096:
            raise ValueError
        saved_scope, value = json.loads(base64.urlsafe_b64decode(cursor))
        if saved_scope != scope or not _matches_cursor_shape(value, default):
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError):
        raise TelegramError("INVALID_CURSOR", "Cursor is invalid for this query.") from None


def _matches_cursor_shape(value, example) -> bool:
    if example is None:
        return value is None or isinstance(value, str)
    if type(value) is not type(example):
        return False
    if isinstance(example, list):
        return len(value) == len(example) and all(
            _matches_cursor_shape(v, e) for v, e in zip(value, example, strict=True))
    if isinstance(example, int):
        return 0 <= value <= 9223372036854775807
    return True
