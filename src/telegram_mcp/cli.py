import argparse
import asyncio
import ctypes
import ctypes.util
import getpass
import json
import os
import sys
import tomllib
from pathlib import Path

from pydantic import ValidationError

from .config import load_config
from .errors import TelegramError


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description="Local Telegram MCP server")
    result.add_argument("--config", type=Path, required=True, help="Path to the TOML configuration")
    commands = result.add_subparsers(dest="command", required=True)
    serve = commands.add_parser("serve", help="Serve MCP over stdio or run a shared Unix-socket daemon")
    serve.add_argument("--daemon", action="store_true", help="Run a persistent shared daemon over a Unix socket")
    serve.add_argument("--socket", type=Path, default=None, help="Override the Unix socket path for daemon/client")
    commands.add_parser("doctor", help="Check configuration without contacting Telegram")
    status = commands.add_parser("status", help="Check profile authorization without reading chats or sending messages")
    status.add_argument("--profile", required=True)
    setup = commands.add_parser("setup", help="Store credentials privately using interactive terminal prompts")
    setup.add_argument("--profile", required=True)
    login = commands.add_parser("login", help="Authorize a personal profile interactively")
    login.add_argument("--profile", required=True)
    discover = commands.add_parser("discover", help="List chat IDs in this terminal to configure permissions")
    discover.add_argument("--profile", required=True)
    discover.add_argument("--limit", type=int, default=50, choices=range(1, 101), metavar="1..100")
    return result


def ask(label: str, secret: bool = False) -> str:
    if not sys.stdin.isatty():
        raise TelegramError("TERMINAL_REQUIRED", "Run login from an interactive terminal.")
    return getpass.getpass(label) if secret else input(label)


def library_available(path: str | None) -> bool:
    location = path or ctypes.util.find_library("tdjson")
    if not location:
        return False
    try:
        library = ctypes.CDLL(location)
        return all(hasattr(library, name) for name in ["td_json_client_create", "td_json_client_send",
                   "td_json_client_receive", "td_json_client_destroy"])
    except OSError:
        return False


async def run_interactive(config, args):
    from .adapters.tdlib import TDAdapter
    from .auth import terminal_login
    from .store import Store

    if args.command == "status":
        from .service import Service
        service = Service(config)
        try:
            print(json.dumps(await service.profile_status(args.profile), ensure_ascii=False, indent=2))
        finally:
            await service.close()
        return

    profile = next((p for p in config.profiles if p.id == args.profile), None)
    if profile is None:
        raise TelegramError("PROFILE_NOT_FOUND", "Choose a configured profile.")
    if profile.mode != "user":
        raise TelegramError("UNSUPPORTED_BY_MODE", "This command is for personal TDLib profiles.")
    store = Store(config.state_dir)
    try:
        if args.command == "login":
            await terminal_login(config, profile, ask)
            print("Telegram authorization complete.")
        else:
            adapter = TDAdapter(config, profile)
            try:
                page = await adapter.chats(args.limit, None)
                print(json.dumps(page.model_dump(), ensure_ascii=False, indent=2))
            finally:
                await adapter.close()
    finally:
        store.close()


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        config = load_config(args.config)
        from .credentials import load_credentials
        load_credentials(config)
        if args.command == "doctor":
            profiles = []
            for p in config.profiles:
                fields = ["api_id", "api_hash", "database_key"] if p.mode == "user" else ["bot_token"]
                profiles.append({"profile_id": p.id, "mode": p.mode,
                    "credentials_present": all(bool(os.environ.get(getattr(p, f"{name}_env"))) for name in fields)})
            print(json.dumps({"tdlib_detected": library_available(config.tdlib_path),
                              "profiles": profiles}, ensure_ascii=False, indent=2))
        elif args.command == "setup":
            from .credentials import setup_credentials
            from .store import Store
            profile = next((p for p in config.profiles if p.id == args.profile), None)
            if profile is None:
                raise TelegramError("PROFILE_NOT_FOUND", "Choose a configured profile.")
            store = Store(config.state_dir)
            try:
                setup_credentials(config, profile, ask)
                print("Credentials stored locally with owner-only permissions.")
            finally:
                store.close()
        elif args.command == "serve":
            from .daemon import run_daemon, try_proxy_stdio
            from .server import build_server
            from .service import Service
            if args.daemon:
                asyncio.run(run_daemon(config, args.socket))
            elif not asyncio.run(try_proxy_stdio(config, args.socket)):
                build_server(Service(config)).run(transport="stdio")
        else:
            asyncio.run(run_interactive(config, args))
        return 0
    except TelegramError as error:
        print(str(error), file=sys.stderr)
    except (OSError, ValidationError, ValueError, tomllib.TOMLDecodeError):
        print("CONFIG_ERROR: Check the configuration file, paths and permissions.", file=sys.stderr)
    except KeyboardInterrupt:
        return 130
    return 1
