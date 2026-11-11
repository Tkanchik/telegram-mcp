import asyncio
from collections.abc import Callable

import anyio


async def run_io(fn: Callable, *args, on_cancel: Callable | None = None):
    """Keep resources owned until a blocking worker exits, including on cancellation."""
    task = asyncio.create_task(asyncio.to_thread(fn, *args))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with anyio.CancelScope(shield=True):
            while not task.done():
                try:
                    await asyncio.shield(task)
                except asyncio.CancelledError:
                    continue
                except Exception:  # noqa: BLE001 -- drain errors while preserving cancellation
                    break
            if not task.cancelled():
                error = task.exception()
                if error is None and on_cancel is not None:
                    on_cancel(task.result())
        raise
