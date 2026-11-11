import pytest

from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError
from telegram_mcp.models import Chat, Message, Page
from telegram_mcp.service import Service


class Adapter:
    def __init__(self):
        self.calls = []

    async def chat(self, chat_id):
        self.calls.append(('chat', chat_id))
        return Chat(profile_id='p', mode='user', chat_id=chat_id, title='Allowed', type='supergroup')

    async def message(self, chat_id, message_id):
        self.calls.append(('message', chat_id, message_id))
        return Message(profile_id='p', mode='user', chat_id=chat_id, message_id=message_id, text='private body')

    async def resolve(self, reference):
        self.calls.append(('resolve', reference))
        return [await self.chat('1'), await self.chat('3')]

    async def thread_target(self, chat_id):
        return chat_id

    async def thread(self, chat_id, message_id, limit, cursor):
        return Page(items=[])

    async def topics(self, chat_id, limit, cursor):
        self.calls.append(('topics', chat_id))
        return Page(items=[])

    async def forward(self, chat_id, source_chat_id, message_id, topic_id=None):
        self.calls.append(('forward', chat_id, source_chat_id, message_id, topic_id))
        return Message(profile_id='p', mode='user', chat_id=chat_id, message_id='99', text='private body', delivery='sent')

    async def close(self):
        pass


@pytest.fixture
def navigation(tmp_path):
    adapter = Adapter()
    svc = Service(Config(state_dir=tmp_path, profiles=[Profile(id='p', mode='user',
        read_chats=['1', '2'], send_chats=['1'], manage_chats=['1'])]), {'p': adapter})
    yield svc, adapter
    svc.store.close()


async def test_navigation_denies_before_transport(navigation):
    svc, adapter = navigation
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        await svc.topics('p', '3', 10, None)
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        await svc.resolve('p', '3')
    assert adapter.calls == []


async def test_resolve_filters_unreadable_candidates(navigation):
    svc, _ = navigation
    result = await svc.resolve('p', '@example')
    assert [c['chat_id'] for c in result['candidates']] == ['1']
    assert result['ambiguous'] is False


async def test_forward_preview_fetches_source_and_receipt_keeps_source_scope(navigation):
    svc, adapter = navigation
    preview = await svc.action_preview('p', '1', 'forward', {'source_chat_id': '2', 'message_id': '5', 'topic_id': '7'})
    assert ('message', '2', '5') in adapter.calls
    assert not any(c[0] == 'forward' for c in adapter.calls)
    receipt = await svc.execute_action(preview)
    assert receipt['source_chat_id'] == '2'
    assert receipt['message_id'] == '99'
    assert 'private body' not in str(receipt)
    profile = Profile(id='p', mode='user', send_chats=['1'])
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        svc.require_action_permissions(profile, '1', 'forward', receipt)


@pytest.mark.parametrize('operation,details', [
    ('reaction', {'message_id': '1', 'emoji': '⭐', 'star_count': 1}),
    ('poll', {'question': 'q', 'options': ['only']}),
    ('poll', {'question': 'q', 'options': ['a', 'b'], 'type': 'quiz'}),
    ('pin', {'message_id': '0'}),
    ('forward', {'source_chat_id': '2', 'message_id': '4', 'topic_id': '-1'}),
])
async def test_invalid_actions_have_no_transport_effects(navigation, operation, details):
    svc, adapter = navigation
    with pytest.raises(TelegramError, match='INVALID_INPUT'):
        await svc.action_preview('p', '1', operation, details)
    assert adapter.calls == []


async def test_unread_pagination_keeps_filtered_page_cursor(navigation):
    svc, _ = navigation
    async def chats(profile_id, limit, cursor):
        return Page(items=[{'chat_id': '1', 'unread_count': 0}], next_cursor='underlying', warnings=['partial'])
    svc.chats = chats
    first = await svc.unread('p', 10, None)
    assert first.items == [] and first.next_cursor and first.warnings == ['partial']
    with pytest.raises(TelegramError, match='INVALID_CURSOR'):
        await svc.unread('p', 10, 'underlying')


class TDClient:
    def __init__(self, replies):
        self.replies, self.calls = replies, []

    async def request(self, query):
        self.calls.append(query)
        return self.replies.pop(0)


def td(tmp_path, replies):
    from telegram_mcp.adapters.tdlib import TDAdapter
    client = TDClient(replies)
    adapter = TDAdapter(Config(state_dir=tmp_path), Profile(id='p', mode='user'), client=client)
    adapter._ready = True
    return adapter, client


async def test_td_topics_tuple_cursor_and_scope(tmp_path):
    adapter, client = td(tmp_path, [{'topics': [{'info': {'forum_topic_id': 7, 'name': 'Topic'},
        'last_message': {'id': 88}, 'unread_count': 1}], 'next_offset_date': 12,
        'next_offset_message_id': 88, 'next_offset_forum_topic_id': 7}, {'topics': []}])
    page = await adapter.topics('1', 10, None)
    assert page.items[0]['topic_id'] == '7'
    await adapter.topics('1', 10, page.next_cursor)
    assert client.calls[-1]['offset_message_id'] == 88
    with pytest.raises(TelegramError, match='INVALID_CURSOR'):
        await adapter.topics('2', 10, page.next_cursor)


async def test_td_thread_newest_never_marks_read(tmp_path):
    adapter, client = td(tmp_path, [{'messages': [{'chat_id': 1, 'id': 90}]}])
    page = await adapter.thread('1', '10', 10, None)
    assert page.items[0]['message_id'] == '90'
    assert client.calls == [{'@type': 'getMessageThreadHistory', 'chat_id': 1, 'message_id': 10,
                            'from_message_id': 0, 'offset': 0, 'limit': 11}]
    with pytest.raises(TelegramError, match='INVALID_CURSOR'):
        await adapter.thread('1', '11', 10, page.next_cursor)


async def test_td_actions_nested_schema_and_no_paid_reactions(tmp_path):
    raw = {'id': 90, 'chat_id': 1}
    adapter, client = td(tmp_path, [{'messages': [raw]}, raw, raw])
    await adapter.forward('1', '2', '10', '7')
    await adapter.poll('1', 'Question', ['A', 'B'], True, '7')
    await adapter.send_text('1', 'Hello', None, '7')
    assert client.calls[0]['topic_id'] == {'@type': 'messageTopicForum', 'forum_topic_id': 7}
    assert client.calls[1]['input_message_content']['type'] == {'@type': 'inputPollTypeRegular', 'allow_adding_options': False}
    assert client.calls[1]['input_message_content']['options'][0]['text']['text'] == 'A'
    assert client.calls[2]['topic_id']['forum_topic_id'] == 7
    assert all(c.get('options', {}).get('paid_message_star_count', 0) == 0 for c in client.calls)


async def test_bot_actions_http_payloads(tmp_path, monkeypatch):
    import httpx

    from telegram_mcp.adapters.bot import BotAdapter
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', 'synthetic')
    calls = []
    def handler(request):
        import json
        data = json.loads(request.content)
        method = request.url.path.split('/')[-1]
        calls.append((method, data))
        result = {'chat': {'id': 1}, 'message_id': 90} if method in {'sendPoll', 'forwardMessage', 'sendMessage'} else True
        if method == 'getChat':
            result = {'id': -100123, 'type': 'supergroup', 'title': 'Allowed'}
        return httpx.Response(200, json={'ok': True, 'result': result})
    adapter = BotAdapter(Profile(id='p', mode='bot'), client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        await adapter.reaction('1', '10', '👍')
        await adapter.reaction('1', '10', None)
        await adapter.forward('1', '2', '10', '7')
        await adapter.pin('1', '10')
        await adapter.pin('1', '10', True)
        await adapter.poll('1', 'Q', ['A', 'B'], True, '7')
        await adapter.send_text('1', 'Hello', None, '7')
        assert (await adapter.message_link('-100123', '10'))['url'] == 'https://t.me/c/123/10'
    finally:
        await adapter.close()
    assert calls[0] == ('setMessageReaction', {'chat_id': '1', 'message_id': 10, 'reaction': [{'type': 'emoji', 'emoji': '👍'}], 'is_big': False})
    assert calls[1][1]['reaction'] == []
    assert calls[2][1]['message_thread_id'] == 7
    assert calls[3][0] == 'pinChatMessage' and calls[4][0] == 'unpinChatMessage'
    assert calls[5][1]['allows_multiple_answers'] is False
    assert calls[6][1]['message_thread_id'] == 7


async def test_bot_private_username_has_no_message_permalink(monkeypatch):
    from telegram_mcp.adapters.bot import BotAdapter
    adapter = BotAdapter(Profile(id='p', mode='bot'))
    async def call(method, data):
        return {'id': 12, 'type': 'private', 'username': 'someone'}
    monkeypatch.setattr(adapter, 'call', call)
    try:
        with pytest.raises(TelegramError, match='UNSUPPORTED_BY_MODE'):
            await adapter.message_link('12', '10')
    finally:
        await adapter.close()


async def test_td_forward_waits_for_final_id(tmp_path):
    import asyncio
    adapter, _client = td(tmp_path, [{'messages': [{'id': -1, 'chat_id': 1,
        'sending_state': {'@type': 'messageSendingStatePending'}}]}])
    task = asyncio.create_task(adapter.forward('1', '2', '10'))
    await asyncio.sleep(0)
    assert not task.done()
    adapter.handle_update({'@type': 'updateMessageSendSucceeded', 'old_message_id': -1,
                          'message': {'id': 92, 'chat_id': 1}})
    assert (await task).message_id == '92'


async def test_bot_navigation_explicitly_unsupported(navigation):
    svc, adapter = navigation
    svc.profiles['p'] = Profile(id='p', mode='bot', read_chats=['1'])
    for request in (svc.topics('p', '1'), svc.thread('p', '1', '2'),
                    svc.unread('p'), svc.members('p', '1')):
        with pytest.raises(TelegramError, match='UNSUPPORTED_BY_MODE'):
            await request
    assert adapter.calls == []


async def test_td_links_and_members_use_pinned_schema(tmp_path):
    adapter, client = td(tmp_path, [{'link': 'https://t.me/example/1', 'is_public': True},
        {'members': [{'member_id': {'@type': 'messageSenderUser', 'user_id': 7},
                      'status': {'@type': 'chatMemberStatusMember'}}], 'total_count': 4}])
    assert (await adapter.message_link('1', '2'))['is_public']
    page = await adapter.members('1', 'query', 10)
    assert page.incomplete and page.items[0]['member_id'] == '7'
    assert client.calls[0]['poll_option_id'] == ''
    assert client.calls[1] == {'@type': 'searchChatMembers', 'chat_id': 1, 'query': 'query', 'limit': 10, 'filter': None}


async def test_thread_denies_linked_target_before_history(navigation, monkeypatch):
    svc, adapter = navigation
    async def target(chat_id):
        return '3'
    async def history(*args):
        pytest.fail('Denied linked-group history must not be fetched')
    monkeypatch.setattr(adapter, 'thread_target', target)
    monkeypatch.setattr(adapter, 'thread', history)
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        await svc.thread('p', '1', '10')


@pytest.mark.parametrize('profile_id,chat_id', [('p', '3'), ('wrong', '1'), ('p', None)])
async def test_thread_checks_every_returned_message(navigation, monkeypatch, profile_id, chat_id):
    svc, adapter = navigation
    async def history(*args):
        return Page(items=[{'profile_id': profile_id, 'mode': 'user', 'chat_id': chat_id, 'text': 'secret'}])
    monkeypatch.setattr(adapter, 'thread', history)
    with pytest.raises(TelegramError, match='PERMISSION_DENIED') as error:
        await svc.thread('p', '1', '10')
    assert 'secret' not in str(error.value) and '3' not in str(error.value)


async def test_td_linked_channel_target_uses_native_metadata(tmp_path):
    adapter, client = td(tmp_path, [{'type': {'@type': 'chatTypeSupergroup', 'supergroup_id': 7, 'is_channel': True}},
                                   {'linked_chat_id': -1009}])
    assert await adapter.thread_target('1') == '-1009'
    assert client.calls == [{'@type': 'getChat', 'chat_id': 1},
                            {'@type': 'getSupergroupFullInfo', 'supergroup_id': 7}]


async def test_td_reaction_replaces_chosen_ordinary_never_paid(tmp_path):
    chosen = {'interaction_info': {'reactions': {'reactions': [
        {'type': {'@type': 'reactionTypeEmoji', 'emoji': '👍'}, 'is_chosen': True},
        {'type': {'@type': 'reactionTypeCustomEmoji', 'custom_emoji_id': '7'}, 'is_chosen': True},
        {'type': {'@type': 'reactionTypePaid'}, 'is_chosen': True}]}}}
    adapter, client = td(tmp_path, [chosen, {}, {}, {}, chosen, {}, {}])
    await adapter.reaction('1', '10', '❤')
    assert [c['@type'] for c in client.calls] == ['getMessage', 'addMessageReaction',
                                                'removeMessageReaction', 'removeMessageReaction']
    assert client.calls[1]['reaction_type'] == {'@type': 'reactionTypeEmoji', 'emoji': '❤'}
    await adapter.reaction('1', '10', None)
    assert all(c.get('reaction_type', {}).get('@type') != 'reactionTypePaid' for c in client.calls)
    assert len([c for c in client.calls if c['@type'] == 'removeMessageReaction']) == 4


async def test_forward_commit_retry_denies_revoked_source_even_after_preview_expiry(navigation):
    svc, adapter = navigation
    preview = await svc.action_preview('p', '1', 'forward', {'source_chat_id': '2', 'message_id': '5'})
    receipt = await svc.commit(preview['preview_id'], 'forward-key')
    assert receipt['source_chat_id'] == '2'
    svc.store.db.execute('UPDATE previews SET expires=0')
    svc.profiles['p'] = Profile(id='p', mode='user', read_chats=['1'], send_chats=['1'])
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        await svc.commit(preview['preview_id'], 'forward-key')
    assert len([c for c in adapter.calls if c[0] == 'forward']) == 1


async def test_reaction_requires_explicit_scope_before_transport(navigation):
    svc, adapter = navigation
    with pytest.raises(TelegramError, match='PERMISSION_DENIED'):
        await svc.action_preview('p', '1', 'reaction', {'message_id': '10', 'emoji': '👍'})
    assert adapter.calls == []


async def test_partial_reaction_replacement_remains_reserved_without_retry(navigation, monkeypatch):
    svc, existing = navigation
    svc.profiles['p'] = Profile(id='p', mode='user', read_chats=['1'], react_chats=['1'])
    adapter, _ = td(svc.config.state_dir, [])
    calls = []
    async def request(query):
        calls.append(query['@type'])
        if query['@type'] == 'getMessage':
            return {'interaction_info': {'reactions': {'reactions': [
                {'type': {'@type': 'reactionTypeEmoji', 'emoji': '👍'}, 'is_chosen': True}]}}}
        if query['@type'] == 'removeMessageReaction':
            raise TelegramError('NETWORK_ERROR', 'Synthetic interrupted removal')
        return {}
    monkeypatch.setattr(adapter, 'request', request)
    monkeypatch.setattr(adapter, 'chat', existing.chat)
    svc.adapters['p'] = adapter
    preview = await svc.action_preview('p', '1', 'reaction', {'message_id': '10', 'emoji': '❤'})
    with pytest.raises(TelegramError, match='NETWORK_ERROR'):
        await svc.commit(preview['preview_id'], 'reaction-key')
    with pytest.raises(TelegramError, match='OUTCOME_UNKNOWN'):
        await svc.commit(preview['preview_id'], 'reaction-key')
    assert calls == ['getMessage', 'addMessageReaction', 'removeMessageReaction']
