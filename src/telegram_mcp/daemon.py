"""Shared Unix-socket daemon and thin stdio proxy for concurrent MCP clients."""
import asyncio
import contextlib
import os
import stat
from pathlib import Path

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from mcp import types
from mcp.server.stdio import stdio_server
from mcp.shared.message import SessionMessage
from pydantic import ValidationError

from .config import Config, private_directory
from .errors import TelegramError
from .server import build_server
from .service import Service


def _safe_socket_path(config: Config, socket_path: Path | None = None) -> Path:
    path = socket_path or config.effective_daemon_socket()
    if path.is_symlink():
        raise TelegramError("CONFIG_ERROR", "Daemon socket path must not be a symbolic link.")
    private_directory(path.parent)
    return path


async def try_proxy_stdio(config: Config, socket_path: Path | None = None) -> bool:
    """Connect to a live shared daemon and bridge stdio JSON-RPC if one is listening."""
    path = _safe_socket_path(config, socket_path)
    if not path.exists():
        return False
    mode = path.stat().st_mode
    if not stat.S_ISSOCK(mode):
        raise TelegramError("CONFIG_ERROR", "Daemon socket path exists and is not a Unix socket.")
    try:
        reader, writer = await asyncio.open_unix_connection(str(path), limit=16 * 1024 * 1024)
    except (ConnectionRefusedError, FileNotFoundError, OSError):
        return False

    try:
        async with stdio_server() as (read_stream, write_stream), anyio.create_task_group() as tg:
            async def stdin_to_sock() -> None:
                try:
                    async for item in read_stream:
                        if isinstance(item, Exception):
                            continue
                        payload = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                        writer.write((payload + "\n").encode("utf-8"))
                        await writer.drain()
                finally:
                    with contextlib.suppress(OSError):
                        writer.write_eof()

            async def sock_to_stdout() -> None:
                try:
                    while line := await reader.readline():
                        text = line.decode("utf-8", errors="replace").strip()
                        if not text:
                            continue
                        try:
                            msg = types.jsonrpc_message_adapter.validate_json(text, by_name=False)
                        except (ValidationError, ValueError):
                            continue
                        await write_stream.send(SessionMessage(msg))
                finally:
                    tg.cancel_scope.cancel()

            tg.start_soon(stdin_to_sock)
            tg.start_soon(sock_to_stdout)
    finally:
        writer.close()
        with contextlib.suppress(OSError):
            await writer.wait_closed()
    return True


async def run_daemon(config: Config, socket_path: Path | None = None) -> None:
    """Run one shared Service instance and serve concurrent MCP clients over a Unix socket."""
    path = _safe_socket_path(config, socket_path)
    if path.exists():
        try:
            _, probe_writer = await asyncio.open_unix_connection(str(path))
            probe_writer.close()
            with contextlib.suppress(OSError):
                await probe_writer.wait_closed()
            raise TelegramError("STATE_BUSY", "A Telegram MCP daemon is already listening on this socket.")
        except (ConnectionRefusedError, FileNotFoundError):
            path.unlink(missing_ok=True)

    service = Service(config)
    await service.start_workflows()

    async def handle_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        in_send: MemoryObjectSendStream[SessionMessage | Exception]
        in_recv: MemoryObjectReceiveStream[SessionMessage | Exception]
        out_send: MemoryObjectSendStream[SessionMessage]
        out_recv: MemoryObjectReceiveStream[SessionMessage]
        in_send, in_recv = anyio.create_memory_object_stream(64)
        out_send, out_recv = anyio.create_memory_object_stream(64)
        mcp_server = build_server(service, own_service=False)

        async def sock_to_server() -> None:
            async with in_send:
                while line := await reader.readline():
                    text = line.decode("utf-8", errors="replace").strip()
                    if not text:
                        continue
                    try:
                        msg = types.jsonrpc_message_adapter.validate_json(text, by_name=False)
                        await in_send.send(SessionMessage(msg))
                    except (ValidationError, ValueError) as exc:
                        await in_send.send(exc)

        async def server_to_sock() -> None:
            async with out_recv:
                async for item in out_recv:
                    payload = item.message.model_dump_json(by_alias=True, exclude_unset=True)
                    writer.write((payload + "\n").encode("utf-8"))
                    await writer.drain()

        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(sock_to_server)
                tg.start_soon(server_to_sock)
                await mcp_server._lowlevel_server.run(
                    in_recv,
                    out_send,
                    mcp_server._lowlevel_server.create_initialization_options(),
                )
                await out_send.aclose()
                tg.cancel_scope.cancel()
        finally:
            writer.close()
            with contextlib.suppress(OSError):
                await writer.wait_closed()

    server = await asyncio.start_unix_server(handle_client, path=str(path), limit=16 * 1024 * 1024)
    os.chmod(path, 0o600)
    try:
        async with server:
            await server.serve_forever()
    finally:
        path.unlink(missing_ok=True)
        await service.close()
