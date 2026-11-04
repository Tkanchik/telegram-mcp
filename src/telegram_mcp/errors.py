import re


class TelegramError(Exception):
    def __init__(self, code: str, message: str, *, retry_after: int | None = None):
        self.code = code
        self.message = message
        self.retry_after = retry_after
        super().__init__(f"{code}: {message}")

    def as_dict(self) -> dict:
        return {"code": self.code, "message": self.message, "retry_after": self.retry_after}


def api_error(code: int, message: str, retry_after: int | None = None) -> TelegramError:
    wait = re.search(r"(?:FLOOD_WAIT|retry after)[_ ](\d+)", message, re.IGNORECASE)
    if code == 429 or wait or retry_after:
        return TelegramError("FLOOD_WAIT", "Telegram rate limit; wait before retrying.",
                             retry_after=retry_after or (int(wait[1]) if wait else None))
    if code == 401:
        return TelegramError("AUTH_REQUIRED", "Run the terminal login command for this profile.")
    if code == 403:
        return TelegramError("PERMISSION_DENIED", "Telegram denied this operation.")
    if code == 404:
        return TelegramError("NOT_FOUND", "The requested Telegram object was not found.")
    return TelegramError("TELEGRAM_ERROR", f"Telegram rejected the request (code {code}).")
