import asyncio
import ctypes
import ctypes.util
import json
import threading
from collections.abc import Callable
from uuid import uuid4

from .errors import TelegramError, api_error


class NativeTD:
    """An isolated TDLib JSON client; no credentials in native logging."""

    def __init__(self, library: str | None = None):
        path = library or ctypes.util.find_library("tdjson")
        if not path:
            raise TelegramError("TDLIB_MISSING", "Install libtdjson or configure tdlib_path.")
        try:
            self.lib = ctypes.CDLL(path)
            self.lib.td_json_client_create.restype = ctypes.c_void_p
            self.lib.td_json_client_create.argtypes = []
            self.lib.td_json_client_send.restype = None
            self.lib.td_json_client_send.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            self.lib.td_json_client_receive.restype = ctypes.c_char_p
            self.lib.td_json_client_receive.argtypes = [ctypes.c_void_p, ctypes.c_double]
            self.lib.td_json_client_execute.restype = ctypes.c_char_p
            self.lib.td_json_client_execute.argtypes = [ctypes.c_void_p, ctypes.c_char_p]
            self.lib.td_json_client_destroy.restype = None
            self.lib.td_json_client_destroy.argtypes = [ctypes.c_void_p]
        except (OSError, AttributeError):
            raise TelegramError("TDLIB_MISSING", "Cannot load the TDLib JSON C interface.") from None
        self.handle = self.lib.td_json_client_create()
        if not self.handle:
            raise TelegramError("TDLIB_ERROR", "TDLib could not create a client.")
        self.lib.td_json_client_execute(
            self.handle, b'{"@type":"setLogStream","log_stream":{"@type":"logStreamEmpty"}}'
        )

    def send(self, data: bytes) -> None:
        self.lib.td_json_client_send(self.handle, data)

    def receive(self, timeout: float) -> bytes | None:
        return self.lib.td_json_client_receive(self.handle, timeout)

    def destroy(self) -> None:
        self.lib.td_json_client_destroy(self.handle)


class TDClient:
    def __init__(self, library: str | None = None, timeout: float = 30,
                 on_update: Callable[[dict], None] | None = None, native=None):
        self.native = native if native is not None else NativeTD(library)
        self.timeout = timeout
        self.on_update = on_update
        self._pending: dict[str, asyncio.Future] = {}
        self._receiver: asyncio.Task | None = None
        self._closed = False
        self._destroyed = False
        self._closing_task: asyncio.Task | None = None
        self._native_lock = threading.Lock()
        self.authorization_state = {"@type": "authorizationStateUnknown"}

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    async def start(self) -> None:
        if self._closed:
            raise TelegramError("CLOSED", "The Telegram client has closed.")
        if self._receiver is None:
            self._receiver = asyncio.create_task(self._receive_loop())

    async def request(self, query: dict) -> dict:
        await self.start()
        key = uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._pending[key] = future
        try:
            self.native.send(json.dumps({**query, "@extra": key}).encode())
            result = await asyncio.wait_for(future, self.timeout)
            if result.get("@type") == "error":
                error = api_error(result.get("code", 0), result.get("message", ""))
                raise TelegramError(error.code, f"TDLib {query['@type']}: {error.message}",
                                    retry_after=error.retry_after)
            return {name: value for name, value in result.items() if name != "@extra"}
        except TimeoutError:
            raise TelegramError("NETWORK_ERROR", "Telegram request timed out; outcome may be unknown.") from None
        finally:
            self._pending.pop(key, None)

    async def _receive_loop(self) -> None:
        try:
            while not self._closed:
                raw = await asyncio.to_thread(self._receive_native)
                if not raw:
                    continue
                event = json.loads(raw)
                key = event.get("@extra")
                if isinstance(key, str) and key in self._pending:
                    future = self._pending[key]
                    if not future.done():
                        future.set_result(event)
                elif key is None:
                    if event.get("@type") == "updateAuthorizationState":
                        self.authorization_state = event["authorization_state"]
                    if self.on_update:
                        self.on_update(event)
        except Exception:  # noqa: BLE001 -- fail pending calls without exposing native event contents
            self._closed = True
            self._fail_pending("TDLib receiver stopped; reconnect the profile.")

    def _fail_pending(self, message: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(TelegramError("CLOSED", message))

    async def close(self) -> None:
        if self._closing_task is None:
            self._closed = True
            self._closing_task = asyncio.create_task(self._shutdown())
        await asyncio.shield(self._closing_task)

    def _receive_native(self):
        with self._native_lock:
            return self.native.receive(0.1)

    def _destroy_native(self):
        with self._native_lock:
            self.native.destroy()

    async def _shutdown(self) -> None:
        self._fail_pending("The Telegram client has closed.")
        if self._receiver:
            try:
                await asyncio.shield(self._receiver)
            except asyncio.CancelledError:
                pass
        await asyncio.to_thread(self._destroy_native)
        self._destroyed = True
