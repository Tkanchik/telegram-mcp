import pytest
from mcp import Client

from telegram_mcp.adapters.tdlib import TDAdapter
from telegram_mcp.config import Config, Profile, load_config
from telegram_mcp.errors import TelegramError
from telegram_mcp.server import build_server
from telegram_mcp.service import Service


class FilesTD:
    def __init__(self, cache, *, size=5, complete=True, kind="Document"):
        self.queries = []
        self.cache, self.size, self.complete, self.kind = cache, size, complete, kind

    async def request(self, query):
        self.queries.append(query)
        if query["@type"] == "getAuthorizationState":
            return {"@type": "authorizationStateReady", "private_field": "do-not-expose"}
        if query["@type"] == "cancelDownloadFile":
            return {"@type": "ok"}
        file = {"id": 71, "size": self.size, "expected_size": self.size,
                "local": {"path": str(self.cache), "is_downloading_completed": self.complete}}
        if query["@type"] == "downloadFile":
            return file
        if query["@type"] == "getMessage":
            key, inner = {"Document": ("document", "document"),
                          "VoiceNote": ("voice_note", "voice"),
                          "VideoNote": ("video_note", "video")}[self.kind]
            return {"id": 42, "chat_id": 1, "content": {"@type": "message" + self.kind,
                    key: {inner: file, "file_name": "sample.txt", "mime_type": "text/plain"}}}
        raise AssertionError(query["@type"])

    async def close(self):
        pass


def make_service(tmp_path, *, allow=True, size=5, complete=True, kind="Document", mode="user"):
    state = tmp_path / "state"
    state.mkdir(mode=0o700)
    cache = state / "p" / "files" / "documents" / "cached"
    cache.parent.mkdir(parents=True)
    cache.write_bytes(b"hello")
    target = tmp_path / "downloads"
    target.mkdir()
    config = Config(state_dir=state, download_roots=[target], max_download_bytes=8,
                    profiles=[Profile(id="p", mode=mode, read_chats=["1"],
                                      download_chats=["1"] if allow else [])])
    td = FilesTD(cache, size=size, complete=complete, kind=kind)
    adapter = TDAdapter(config, config.profiles[0], td)
    svc = Service(config, adapters={"p": adapter})
    return svc, td, cache, target


def test_download_policy_defaults_closed_and_paths_resolve_from_config(tmp_path):
    p = Profile(id="p", mode="user", read_chats=["1"])
    with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
        p.require("1", "download")
    cfg = tmp_path / "local.toml"
    cfg.write_text('download_roots=["downloads"]\n')
    assert load_config(cfg).download_roots == [tmp_path / "downloads"]


async def test_parent_relative_configured_root_allows_download(tmp_path):
    svc, _, _, target = make_service(tmp_path)
    directory = tmp_path / "config-dir"
    directory.mkdir()
    cfg = directory / "local.toml"
    cfg.write_text('download_roots=["../downloads"]\n')
    svc.config.download_roots = load_config(cfg).download_roots
    try:
        await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert (target / "file").read_bytes() == b"hello"
    finally:
        await svc.close()


@pytest.mark.parametrize("kind", ["Document", "VoiceNote", "VideoNote"])
async def test_info_preserves_file_identity_without_cache_paths(tmp_path, kind):
    svc, td, cache, _ = make_service(tmp_path, kind=kind)
    try:
        result = await svc.attachment_info("p", "1", "42", 0)
        assert result["attachment"] == {"file_id": "71", "file_size": 5,
                                         "file_name": "sample.txt", "mime_type": "text/plain"}
        assert str(cache) not in str(result)
        assert not any(q["@type"] == "downloadFile" for q in td.queries)
    finally:
        await svc.close()


async def test_download_requires_separate_scope_before_fetch(tmp_path):
    svc, td, _, target = make_service(tmp_path, allow=False)
    try:
        with pytest.raises(TelegramError, match="PERMISSION_DENIED"):
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert td.queries == []
    finally:
        await svc.close()


async def test_download_uses_bounded_request_and_private_exclusive_file(tmp_path):
    svc, td, _, target = make_service(tmp_path)
    try:
        result = await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert (target / "file").read_bytes() == b"hello"
        assert (target / "file").stat().st_mode & 0o777 == 0o600
        assert result["downloaded_bytes"] == 5
        assert result["destination"] == str(target / "file")
        assert td.queries[-1] == {"@type": "downloadFile", "file_id": 71, "priority": 1,
                                  "offset": 0, "limit": 9, "synchronous": True}
        before = len(td.queries)
        with pytest.raises(TelegramError, match="FILE_EXISTS"):
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert len(td.queries) == before
        assert (target / "file").read_bytes() == b"hello"
    finally:
        await svc.close()


@pytest.mark.parametrize("path_kind", ["outside", "symlink", "parent_symlink", "traversal"])
async def test_destination_escape_rejected_before_telegram(tmp_path, path_kind):
    svc, td, _, target = make_service(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    destination = outside / "file"
    if path_kind == "symlink":
        (target / "file").symlink_to(outside / "secret")
        destination = target / "file"
    if path_kind == "parent_symlink":
        (target / "link").symlink_to(outside, target_is_directory=True)
        destination = target / "link" / "file"
    if path_kind == "traversal":
        destination = target / ".." / "outside" / "file"
    try:
        with pytest.raises(TelegramError):
            await svc.attachment_download("p", "1", "42", 0, str(destination))
        assert td.queries == []
        assert not (outside / "file").exists()
    finally:
        await svc.close()


@pytest.mark.parametrize("size,actual", [(9, 5), (0, 9)])
async def test_declared_and_actual_size_limits_leave_no_output(tmp_path, size, actual):
    svc, td, cache, target = make_service(tmp_path, size=size)
    cache.write_bytes(b"x" * actual)
    try:
        with pytest.raises(TelegramError, match="MEDIA_TOO_LARGE"):
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert not (target / "file").exists()
        if size == 9:
            assert not any(q["@type"] == "downloadFile" for q in td.queries)
    finally:
        await svc.close()


async def test_incomplete_download_leaves_no_output(tmp_path):
    svc, _, _, target = make_service(tmp_path, complete=False)
    try:
        with pytest.raises(TelegramError, match="DOWNLOAD_INCOMPLETE"):
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert not (target / "file").exists()
    finally:
        await svc.close()


async def test_cache_symlink_cannot_copy_arbitrary_local_file(tmp_path):
    svc, _, cache, target = make_service(tmp_path)
    secret = tmp_path / "secret"
    secret.write_text("private")
    cache.unlink()
    cache.symlink_to(secret)
    try:
        with pytest.raises(TelegramError, match="PATH_DENIED"):
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert not (target / "file").exists()
    finally:
        await svc.close()


async def test_mcp_status_and_file_tools_enforce_inputs(tmp_path):
    svc, td, _, _ = make_service(tmp_path)
    async with Client(build_server(svc)) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        assert {"telegram_profile_status", "telegram_attachment_info", "telegram_attachment_download"} <= tools.keys()
        status = await client.call_tool("telegram_profile_status", {"params": {"profile_id": "p"}})
        assert not status.is_error
        assert status.structured_content["authorized"] is True
        assert "do-not-expose" not in str(status)
        bad = await client.call_tool("telegram_attachment_info", {"params": {
            "profile_id": "p", "chat_id": "1", "message_id": "42", "attachment_index": -1}})
        assert bad.is_error
        denied = await client.call_tool("telegram_attachment_info", {"params": {
            "profile_id": "p", "chat_id": "2", "message_id": "42"}})
        assert denied.is_error and "PERMISSION_DENIED" in str(denied)
        assert not any(q["@type"] == "getMessage" for q in td.queries)


async def test_unknown_attachment_returns_not_found(tmp_path):
    svc, _, _, _ = make_service(tmp_path)
    try:
        with pytest.raises(TelegramError, match="NOT_FOUND"):
            await svc.attachment_info("p", "1", "42", 1)
    finally:
        await svc.close()


async def test_cancelled_download_removes_partial_destination(tmp_path):
    import asyncio
    svc, td, _, target = make_service(tmp_path)
    started = asyncio.Event()
    request = td.request

    async def waiting(query):
        if query["@type"] == "downloadFile":
            started.set()
            await asyncio.Event().wait()
        return await request(query)

    td.request = waiting
    try:
        task = asyncio.create_task(svc.attachment_download("p", "1", "42", 0, str(target / "file")))
        await asyncio.wait_for(started.wait(), 1)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not (target / "file").exists()
        assert any(q == {"@type": "cancelDownloadFile", "file_id": 71,
                          "only_if_pending": False} for q in td.queries)
    finally:
        await svc.close()


async def test_bot_download_uses_index_provenance(tmp_path):
    from telegram_mcp.models import Message
    svc, td, _, target = make_service(tmp_path, mode="bot")
    svc.on_message(Message(profile_id="p", mode="bot", chat_id="1", message_id="42",
                           attachments=[{"file_id": "bot-file", "file_size": 5}]))
    async def download(file_id, max_bytes):
        assert file_id == "bot-file" and max_bytes == 8
        return b"hello"
    svc.adapters["p"].download_bytes = download
    try:
        assert (await svc.attachment_info("p", "1", "42"))["attachment"]["file_id"] == "bot-file"
        result = await svc.attachment_download("p", "1", "42", 0, str(target / "file"))
        assert result["downloaded_bytes"] == 5
        assert (target / "file").read_bytes() == b"hello"
        assert td.queries == []
    finally:
        await svc.close()


async def test_status_handles_logged_out_profile_without_private_fields(tmp_path):
    svc, td, _, _ = make_service(tmp_path)

    async def logged_out(query):
        return {"@type": "authorizationStateWaitPhoneNumber", "private": "secret"}

    td.request = logged_out
    try:
        result = await svc.profile_status("p")
        assert result["authorized"] is False
        assert "secret" not in str(result)
    finally:
        await svc.close()


def test_cli_status_checks_authorization_without_discovering_chats(tmp_path, monkeypatch, capsys):
    import json

    from telegram_mcp.cli import main
    config = tmp_path / "local.toml"
    config.write_text('state_dir="state"\n[[profiles]]\nid="p"\nmode="user"\n')

    async def status(self):
        return {"authorized": True}

    monkeypatch.setattr(TDAdapter, "status", status)
    assert main(["--config", str(config), "status", "--profile", "p"]) == 0
    assert json.loads(capsys.readouterr().out)["authorized"] is True


@pytest.mark.parametrize("cancel_mode", ["asyncio", "anyio"])
async def test_copy_runs_outside_event_loop_and_cancel_waits_for_cleanup(tmp_path, monkeypatch, cancel_mode):
    import asyncio
    import threading

    import anyio

    from telegram_mcp import media

    svc, _, _, target = make_service(tmp_path)
    entered, release = threading.Event(), threading.Event()
    loop_thread = threading.get_ident()
    original = media.copy_cached_file

    def slow_copy(*args):
        assert threading.get_ident() != loop_thread, "copy blocked the event loop"
        entered.set()
        assert release.wait(2), "test worker was not released"
        return original(*args)

    monkeypatch.setattr("telegram_mcp.service.copy_cached_file", slow_copy)
    scopes = []

    async def operation():
        with anyio.CancelScope() as scope:
            scopes.append(scope)
            await svc.attachment_download("p", "1", "42", 0, str(target / "file"))

    try:
        task = asyncio.create_task(operation())
        async with asyncio.timeout(1):
            while not entered.is_set() and not task.done():
                await asyncio.sleep(0.001)
        if task.done():
            await task
        if cancel_mode == "asyncio":
            task.cancel()
        else:
            scopes[0].cancel()
        await asyncio.sleep(0.01)
        assert not task.done(), "output must stay open until the copy worker exits"
        release.set()
        if cancel_mode == "asyncio":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            await task
        assert not (target / "file").exists()
    finally:
        release.set()
        await svc.close()
