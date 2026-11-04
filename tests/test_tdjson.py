import asyncio
import json
import queue
import threading

import pytest

from telegram_mcp.errors import TelegramError
from telegram_mcp.tdjson import TDClient


class Native:
    def __init__(self):
        self.incoming = queue.Queue()
        self.sent = []
        self.destroyed = False

    def send(self, value):
        self.sent.append(json.loads(value))

    def receive(self, timeout):
        try:
            return json.dumps(self.incoming.get(timeout=timeout)).encode()
        except queue.Empty:
            return None

    def destroy(self):
        self.destroyed = True


async def sent(native, count):
    async with asyncio.timeout(1):
        while len(native.sent) < count:
            await asyncio.sleep(0.001)


async def test_routes_out_of_order_replies_and_ordered_updates():
    native = Native()
    updates = []
    client = TDClient(native=native, timeout=1, on_update=updates.append)
    a = asyncio.create_task(client.request({"@type": "a"}))
    b = asyncio.create_task(client.request({"@type": "b"}))
    await sent(native, 2)
    native.incoming.put({"@type": "updateOne"})
    native.incoming.put({"@type": "ok", "@extra": native.sent[1]["@extra"], "value": 2})
    native.incoming.put({"@type": "updateTwo"})
    native.incoming.put({"@type": "ok", "@extra": native.sent[0]["@extra"], "value": 1})
    assert (await a)["value"] == 1
    assert (await b)["value"] == 2
    assert [u["@type"] for u in updates] == ["updateOne", "updateTwo"]
    await client.close()
    assert native.destroyed


async def test_timeout_releases_pending_and_never_echoes_query():
    native = Native()
    client = TDClient(native=native, timeout=0.02)
    with pytest.raises(TelegramError, match="NETWORK_ERROR") as error:
        await client.request({"@type": "checkAuthenticationCode", "code": "secret"})
    assert "secret" not in str(error.value)
    assert client.pending_count == 0
    await client.close()


async def test_close_fails_pending_requests():
    native = Native()
    client = TDClient(native=native)
    task = asyncio.create_task(client.request({"@type": "getMe"}))
    await sent(native, 1)
    await client.close()
    with pytest.raises(TelegramError, match="CLOSED"):
        await task


async def test_api_error_is_sanitized_and_has_retry_delay():
    native = Native()
    client = TDClient(native=native)
    task = asyncio.create_task(client.request({"@type": "getMe"}))
    await sent(native, 1)
    native.incoming.put({"@type": "error", "@extra": native.sent[0]["@extra"],
                         "code": 429, "message": "FLOOD_WAIT_42 secret"})
    with pytest.raises(TelegramError) as error:
        await task
    assert error.value.retry_after == 42
    assert "secret" not in str(error.value)
    assert "getMe" in str(error.value)
    await client.close()


async def test_close_is_idempotent():
    class StrictNative(Native):
        def destroy(self):
            assert not self.destroyed, "Native handle was destroyed twice"
            super().destroy()
    native = StrictNative()
    client = TDClient(native=native)
    await client.close()
    await client.close()


async def test_cancelled_close_finishes_receive_then_destroys_once():
    class Blocking(Native):
        def __init__(self):
            super().__init__()
            self.entered = threading.Event()
            self.release = threading.Event()
            self.destroy_count = 0
        def receive(self, timeout):
            self.entered.set()
            self.release.wait(2)
        def destroy(self):
            assert self.release.is_set()
            self.destroy_count += 1
            super().destroy()
    native = Blocking()
    client = TDClient(native=native)
    await client.start()
    await asyncio.to_thread(native.entered.wait, 1)
    closing = asyncio.create_task(client.close())
    await asyncio.sleep(0)
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing
    assert not native.destroyed
    native.release.set()
    await client.close()
    assert native.destroy_count == 1
