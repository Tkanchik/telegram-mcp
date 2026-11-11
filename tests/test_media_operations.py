import asyncio
import hashlib
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from telegram_mcp.adapters.bot import BotAdapter
from telegram_mcp.adapters.tdlib import TDAdapter
from telegram_mcp.config import Profile
from telegram_mcp.errors import TelegramError


def uploads(tmp_path, limit=1024):
    return SimpleNamespace(state_dir=tmp_path / '.state', upload_roots=[tmp_path],
                           max_upload_bytes=limit, request_timeout=1)


def test_snapshot_is_immutable_private_and_verified(tmp_path):
    from telegram_mcp.media_upload import snapshot_upload, verify_upload
    config = uploads(tmp_path)
    source = tmp_path / 'my file.txt'
    source.write_bytes(b'original')
    item = snapshot_upload(config, str(source), 'document')
    source.write_bytes(b'changed')
    target = verify_upload(config, item)
    assert target.read_bytes() == b'original'
    assert item['name'] == 'my file.txt'
    assert item['sha256'] == hashlib.sha256(b'original').hexdigest()
    assert target.stat().st_mode & 0o777 == 0o600
    target.write_bytes(b'tampered')
    with pytest.raises(TelegramError):
        verify_upload(config, item)


@pytest.mark.parametrize('case', ['outside', 'symlink', 'parent_symlink', 'state', 'directory', 'size', 'fake_photo'])
def test_upload_rejects_unsafe_sources(tmp_path, case):
    from telegram_mcp.media_upload import snapshot_upload
    config = uploads(tmp_path, 8)
    source = tmp_path / 'source'
    source.write_bytes(b'opaque')
    kind = 'document'
    if case == 'outside':
        config.upload_roots = [tmp_path / 'elsewhere']
    elif case == 'symlink':
        link = tmp_path / 'link'
        link.symlink_to(source)
        source = link
    elif case == 'parent_symlink':
        directory = tmp_path / 'real'
        directory.mkdir()
        (directory / 'file').write_bytes(b'ok')
        (tmp_path / 'alias').symlink_to(directory, target_is_directory=True)
        source = tmp_path / 'alias' / 'file'
    elif case == 'state':
        config.state_dir.mkdir(mode=0o700)
        source = config.state_dir / 'secret'
        source.write_bytes(b'private')
    elif case == 'directory':
        source = tmp_path
    elif case == 'size':
        source.write_bytes(b'012345678')
    elif case == 'fake_photo':
        kind = 'photo'
    with pytest.raises(TelegramError):
        snapshot_upload(config, str(source), kind)


def test_snapshot_signature_and_cleanup(tmp_path):
    from telegram_mcp.media_upload import cleanup_uploads, snapshot_upload, verify_upload
    config = uploads(tmp_path)
    source = tmp_path / 'image.png'
    source.write_bytes(b'\x89PNG\r\n\x1a\n' + b'\0' * 32)
    item = snapshot_upload(config, str(source), 'photo')
    assert item['mime_type'] == 'image/png'
    assert cleanup_uploads(config, {item['path']}, float('inf')) == 0
    assert verify_upload(config, item).exists()
    assert cleanup_uploads(config, set(), float('inf')) == 1
    with pytest.raises(TelegramError):
        verify_upload(config, item)


@pytest.mark.asyncio
async def test_bot_multipart_keeps_name_caption_reply_and_topic(tmp_path, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'synthetic')
    source = tmp_path / 'report.txt'
    source.write_bytes(b'payload')
    seen = []
    async def handle(request):
        body = await request.aread()
        seen.append((request.url.path, body, request.headers['content-type']))
        return httpx.Response(200, json={'ok': True, 'result': {'message_id': 80, 'chat': {'id': 5}, 'date': 1, 'document': {'file_id': 'x'}}})
    adapter = BotAdapter(Profile(id='b', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    result = await adapter.send_media('5', [{'path': str(source), 'name': 'original.txt', 'kind': 'document', 'caption': 'caption'}], reply_to='3', topic_id='7')
    assert result[0].message_id == '80'
    assert seen[0][0].endswith('/sendDocument')
    assert b'filename="original.txt"' in seen[0][1]
    assert b'payload' in seen[0][1] and b'caption' in seen[0][1]
    assert b'message_thread_id' in seen[0][1] and b'7' in seen[0][1]
    assert b'allow_sending_without_reply' in seen[0][1]
    await adapter.close()


@pytest.mark.asyncio
async def test_bot_album_and_restrictions(tmp_path, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'synthetic')
    source = tmp_path / 'image'
    source.write_bytes(b'image')
    async def handle(request):
        body = await request.aread()
        assert request.url.path.endswith('/sendMediaGroup')
        assert b'attach://media0' in body and b'attach://media1' in body
        return httpx.Response(200, json={'ok': True, 'result': [{'message_id': i, 'chat': {'id': 5}, 'date': 1} for i in [80, 81]]})
    adapter = BotAdapter(Profile(id='b', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    item = {'path': str(source), 'name': 'x.png', 'kind': 'photo', 'caption': ''}
    assert [m.message_id for m in await adapter.send_media('5', [item, item])] == ['80', '81']
    with pytest.raises(TelegramError):
        await adapter.send_media('5', [item, {**item, 'kind': 'voice'}])
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('remote', ['../secret', '/absolute', 'https://evil/file', 'dir/../../secret', 'dir\\file', ''])
async def test_bot_rejects_unsafe_download_paths(remote, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'synthetic')
    async def handle(request):
        assert request.url.path.endswith('/getFile')
        return httpx.Response(200, json={'ok': True, 'result': {'file_path': remote}})
    adapter = BotAdapter(Profile(id='b', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    with pytest.raises(TelegramError):
        await adapter.download_bytes('file', 4)
    await adapter.close()


@pytest.mark.asyncio
async def test_bot_download_is_bounded(monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'synthetic')
    async def handle(request):
        if request.url.path.endswith('/getFile'):
            return httpx.Response(200, json={'ok': True, 'result': {'file_path': 'documents/file.dat'}})
        return httpx.Response(200, content=b'12345')
    adapter = BotAdapter(Profile(id='b', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    assert await adapter.download_bytes('file', 5) == b'12345'
    with pytest.raises(TelegramError) as error:
        await adapter.download_bytes('file', 4)
    assert error.value.code == 'MEDIA_TOO_LARGE'
    await adapter.close()


@pytest.mark.asyncio
@pytest.mark.parametrize('album', [False, True])
async def test_td_media_nested_schema_and_early_final_outcomes(tmp_path, album):
    config = uploads(tmp_path)
    class Client:
        async def request(self, query):
            assert query['@type'] == ('sendMessageAlbum' if album else 'sendMessage')
            assert query['topic_id'] == {'@type': 'messageTopicForum', 'forum_topic_id': 7}
            contents = query.get('input_message_contents', [query.get('input_message_content')])
            assert contents[0]['document']['@type'] == 'inputDocument'
            assert contents[0]['document']['document']['@type'] == 'inputFileLocal'
            assert query['options']['paid_message_star_count'] == 0
            messages = []
            for i, _ in enumerate(contents):
                raw = {'chat_id': 5, 'id': -(i+1), 'date': 1, 'sending_state': {'@type': 'messageSendingStatePending'}, 'content': {}}
                adapter.handle_update({'@type': 'updateMessageSendSucceeded', 'old_message_id': raw['id'], 'message': {**raw, 'id': 100+i, 'sending_state': None}})
                messages.append(raw)
            return {'messages': messages} if album else messages[0]
    adapter = TDAdapter(config, Profile(id='u', mode='user'), client=Client())
    adapter._ready = True
    item = {'path': str(tmp_path / 'original.txt'), 'name': 'original.txt', 'kind': 'document', 'caption': 'caption'}
    result = await adapter.send_media('5', [item] * (2 if album else 1), topic_id='7')
    assert [m.message_id for m in result] == (['100', '101'] if album else ['100'])
    assert not adapter._sends


def test_verify_rechecks_size_and_refuses_snapshot_symlinks(tmp_path):
    from telegram_mcp.media_upload import snapshot_upload, verify_upload
    config = uploads(tmp_path)
    source = tmp_path / 'file.txt'
    source.write_bytes(b'content')
    item = snapshot_upload(config, str(source), 'document')
    config.max_upload_bytes = 3
    with pytest.raises(TelegramError) as error:
        verify_upload(config, item)
    assert error.value.code == 'MEDIA_TOO_LARGE'
    config.max_upload_bytes = 100
    target = Path(item['path'])
    target.unlink()
    target.symlink_to(source)
    with pytest.raises(TelegramError):
        verify_upload(config, item)


def test_upload_refuses_fifo_and_cleans_failed_copy(tmp_path):
    import os

    from telegram_mcp.media_upload import snapshot_upload
    config = uploads(tmp_path)
    source = tmp_path / 'pipe'
    os.mkfifo(source)
    with pytest.raises(TelegramError):
        snapshot_upload(config, str(source), 'document')
    assert list((config.state_dir / 'uploads').iterdir()) == []


def test_snapshot_state_directory_is_private(tmp_path):
    from telegram_mcp.media_upload import snapshot_upload
    config = uploads(tmp_path)
    source = tmp_path / 'f'
    source.write_bytes(b'content')
    snapshot_upload(config, str(source), 'document')
    assert config.state_dir.stat().st_mode & 0o777 == 0o700


@pytest.mark.asyncio
@pytest.mark.parametrize('states,code', [(['success', 'failed'], 'OUTCOME_UNKNOWN'), (['failed', 'failed'], 'SEND_FAILED'), (['timeout', 'success'], 'OUTCOME_UNKNOWN')])
async def test_td_album_failures_do_not_return_partial_or_temporary_receipts(tmp_path, states, code):
    config = uploads(tmp_path)
    config.request_timeout = .01
    class Client:
        async def request(self, query):
            messages = []
            for i, state in enumerate(states):
                raw = {'chat_id': 5, 'id': -(i+1), 'date': 1, 'sending_state': {'@type': 'messageSendingStatePending'}, 'content': {}}
                if state != 'timeout':
                    adapter.handle_update({'@type': 'updateMessageSendSucceeded' if state == 'success' else 'updateMessageSendFailed',
                                           'old_message_id': raw['id'], 'message': {**raw, 'id': 100+i, 'sending_state': None}})
                messages.append(raw)
            return {'messages': messages}
    adapter = TDAdapter(config, Profile(id='u', mode='user'), client=Client())
    adapter._ready = True
    item = {'path': '/tmp/file', 'name': 'file', 'kind': 'document'}
    with pytest.raises(TelegramError) as error:
        await adapter.send_media('5', [item, item])
    assert error.value.code == code
    assert not adapter._sends


@pytest.mark.asyncio
async def test_td_cancellation_clears_all_album_waiters(tmp_path):
    ready = asyncio.Event()
    class Client:
        async def request(self, query):
            ready.set()
            return {'messages': [{'chat_id': 5, 'id': -i, 'date': 1, 'sending_state': {'@type': 'messageSendingStatePending'}, 'content': {}} for i in (1, 2)]}
    adapter = TDAdapter(uploads(tmp_path), Profile(id='u', mode='user'), client=Client())
    adapter._ready = True
    item = {'path': '/tmp/file', 'name': 'file', 'kind': 'document'}
    pending = asyncio.create_task(adapter.send_media('5', [item, item]))
    await ready.wait()
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert not adapter._sends


@pytest.mark.asyncio
async def test_td_immediate_failed_state_is_not_reported_as_sent(tmp_path):
    class Client:
        async def request(self, query):
            return {'chat_id': 5, 'id': -1, 'date': 1, 'sending_state': {'@type': 'messageSendingStateFailed'}, 'content': {}}
    config = uploads(tmp_path)
    config.request_timeout = .01
    adapter = TDAdapter(config, Profile(id='u', mode='user'), client=Client())
    adapter._ready = True
    with pytest.raises(TelegramError) as error:
        await adapter.send_media('5', [{'path': '/tmp/file', 'name': 'file', 'kind': 'document'}])
    assert error.value.code == 'SEND_FAILED'


@pytest.mark.asyncio
async def test_bot_closes_upload_files_on_transport_failure(tmp_path, monkeypatch):
    import builtins

    import telegram_mcp.adapters.bot as bot_module
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'hidden-token')
    source = tmp_path / 'file'
    source.write_bytes(b'payload')
    handles = []
    def tracked_open(*args, **kwargs):
        handle = builtins.open(*args, **kwargs)  # noqa: SIM115 -- adapter owns closure, asserted below
        handles.append(handle)
        return handle
    monkeypatch.setattr(bot_module, 'open', tracked_open, raising=False)
    async def handle(request):
        raise httpx.ConnectError(str(request.url), request=request)
    adapter = BotAdapter(Profile(id='b', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    with pytest.raises(TelegramError) as error:
        await adapter.send_media('5', [{'path': str(source), 'name': 'f', 'kind': 'document'}])
    assert handles and all(handle.closed for handle in handles)
    assert 'hidden-token' not in str(error.value)
    await adapter.close()


@pytest.mark.parametrize('kind,header,mime', [
    ('photo', b'\xff\xd8\xff\xe0' + b'\0' * 8, 'image/jpeg'),
    ('video', b'\0\0\0\x18ftypisom' + b'\0' * 8, 'video/mp4'),
    ('audio', b'ID3' + b'\0' * 8, 'audio/mpeg'),
    ('voice', b'OggS' + b'\0' * 8 + b'OpusHead', 'audio/ogg'),
])
def test_signatures_match_all_explicit_media_modes(tmp_path, kind, header, mime):
    from telegram_mcp.media_upload import snapshot_upload
    config = uploads(tmp_path)
    source = tmp_path / 'no-extension'
    source.write_bytes(header)
    item = snapshot_upload(config, str(source), kind)
    assert item['mime_type'] == mime


def test_video_rejects_heic_container_header(tmp_path):
    from telegram_mcp.media_upload import snapshot_upload
    config = uploads(tmp_path)
    source = tmp_path / 'photo.mp4'
    source.write_bytes(b'\0\0\0\x18ftypheic' + b'\0' * 8)
    with pytest.raises(TelegramError):
        snapshot_upload(config, str(source), 'video')
