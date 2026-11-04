import base64
import json
from datetime import datetime, timezone

from ..errors import TelegramError


def timestamp(value: int | None) -> str | None:
    if not value:
        return None
    return datetime.fromtimestamp(value, timezone.utc).isoformat().replace("+00:00", "Z")


def encode_cursor(scope: list, value) -> str:
    return base64.urlsafe_b64encode(json.dumps([scope, value]).encode()).decode()


def decode_cursor(cursor: str | None, scope: list, default):
    if cursor is None:
        return default
    try:
        if len(cursor) > 4096:
            raise ValueError
        saved_scope, value = json.loads(base64.urlsafe_b64decode(cursor))
        if saved_scope != scope:
            raise ValueError
        return value
    except (ValueError, TypeError, UnicodeError):
        raise TelegramError("INVALID_CURSOR", "Cursor is invalid for this query.") from None
