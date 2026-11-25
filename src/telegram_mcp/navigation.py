"""Scoped navigation and immutable action preparation."""
import re
import time
from datetime import UTC, datetime

from .adapters.common import decode_cursor, encode_cursor
from .errors import TelegramError
from .models import Page


def exact_id(value, *, chat=False):
    pattern = r'-?[1-9]\d{0,18}' if chat else r'[1-9]\d{0,18}'
    if not isinstance(value, str) or not re.fullmatch(pattern, value) or abs(int(value)) > 9223372036854775807:
        raise TelegramError('INVALID_INPUT', 'Use an exact nonzero decimal ID.')


def bounded_text(value, maximum):
    if not isinstance(value, str) or not value.strip() or len(value.encode('utf-16-le')) // 2 > maximum:
        raise TelegramError('INVALID_INPUT', f'Text must contain 1–{maximum} UTF-16 units.')


def parse_schedule_date(value) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise TelegramError('INVALID_INPUT', 'schedule_date must be a Unix timestamp or ISO-8601 UTC string.')
    if isinstance(value, int):
        ts = value
    elif isinstance(value, str):
        text = value.strip()
        if re.fullmatch(r'\d{1,12}', text):
            ts = int(text)
        else:
            normalized = text[:-1] + '+00:00' if text.endswith('Z') else text
            try:
                dt = datetime.fromisoformat(normalized)
            except ValueError:
                raise TelegramError('INVALID_INPUT', 'Invalid ISO-8601 schedule_date.') from None
            if dt.tzinfo is None:
                raise TelegramError('INVALID_INPUT', 'ISO-8601 schedule_date must include a timezone or Z.')
            ts = int(dt.astimezone(UTC).timestamp())
    else:
        raise TelegramError('INVALID_INPUT', 'schedule_date must be a Unix timestamp or ISO-8601 UTC string.')
    now = int(time.time())
    if ts <= now + 10 or ts > now + 365 * 86400:
        raise TelegramError('INVALID_INPUT', 'schedule_date must be between 10 seconds and 365 days in the future.')
    return ts


class NavigationService:
    def _navigation_profile(self, profile_id, chat_id=None, limit=100):
        if type(limit) is not int or not 1 <= limit <= 100:
            raise TelegramError('INVALID_INPUT', 'Limit must be between 1 and 100.')
        profile = self.profile(profile_id)
        if chat_id is not None:
            exact_id(chat_id, chat=True)
            profile.require(chat_id, 'read')
        return profile

    async def folders(self, profile_id):
        profile = self.profile(profile_id)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API does not have chat folders.')
        return {'profile_id': profile_id, 'mode': profile.mode, 'items': await self.adapter(profile_id).folders()}

    async def recent_stickers(self, profile_id, limit=50):
        profile = self._navigation_profile(profile_id, limit=limit)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot list personal recent stickers.')
        return {'profile_id': profile_id, 'mode': profile.mode,
                'items': await self.adapter(profile_id).recent_stickers(limit)}

    async def search_stickers(self, profile_id, query, limit=20, chat_id=None):
        profile = self._navigation_profile(profile_id, chat_id=chat_id, limit=limit)
        if not isinstance(query, str) or not query.strip() or len(query) > 64:
            raise TelegramError('INVALID_INPUT', 'Provide a sticker emoji or short search query.')
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot search personal stickers by emoji.')
        return {'profile_id': profile_id, 'mode': profile.mode,
                'items': await self.adapter(profile_id).search_stickers(query.strip(), limit, chat_id)}

    async def sticker_sets(self, profile_id):
        profile = self.profile(profile_id)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot list installed sticker sets.')
        return {'profile_id': profile_id, 'mode': profile.mode,
                'items': await self.adapter(profile_id).sticker_sets()}

    async def sticker_set(self, profile_id, set_id):
        profile = self.profile(profile_id)
        if not isinstance(set_id, str) or not re.fullmatch(r'[1-9]\d{0,19}', set_id):
            raise TelegramError('INVALID_INPUT', 'Use an exact positive sticker set ID.')
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot read personal sticker set IDs.')
        return {'profile_id': profile_id, 'mode': profile.mode,
                **await self.adapter(profile_id).sticker_set(set_id)}

    async def topics(self, profile_id, chat_id, limit=50, cursor=None):
        profile = self._navigation_profile(profile_id, chat_id, limit)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot enumerate forum topics.')
        return await self.adapter(profile_id).topics(chat_id, limit, cursor)

    async def thread(self, profile_id, chat_id, message_id, limit=50, cursor=None):
        profile = self._navigation_profile(profile_id, chat_id, limit)
        exact_id(message_id)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot enumerate message threads.')
        adapter = self.adapter(profile_id)
        target = await adapter.thread_target(chat_id)
        self.profile(profile_id).require(target, 'read')
        page = await adapter.thread(chat_id, message_id, limit, cursor)
        current = self.profile(profile_id)
        current.require(chat_id, 'read')
        current.require(target, 'read')
        for item in page.items:
            if (item.get('profile_id') != profile_id or item.get('mode') != current.mode
                    or not current.permits(item.get('chat_id', ''), 'read')):
                raise TelegramError('PERMISSION_DENIED', 'Thread contains messages outside the readable scope.')
        if hasattr(self, '_annotate_messages'):
            self._annotate_messages(profile_id, page.items)
        return page

    async def message_link(self, profile_id, chat_id, message_id):
        self._navigation_profile(profile_id, chat_id)
        exact_id(message_id)
        return {'profile_id': profile_id, 'mode': self.profile(profile_id).mode,
                'chat_id': chat_id, 'message_id': message_id,
                **await self.adapter(profile_id).message_link(chat_id, message_id)}

    async def unread(self, profile_id, limit=50, cursor=None):
        profile = self._navigation_profile(profile_id, limit=limit)
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API has no unread-chat state.')
        scope = [profile_id, 'unread', profile.read_chats]
        underlying = decode_cursor(cursor, scope, None)
        page = await self.chats(profile_id, limit, underlying)
        return Page(items=[item for item in page.items if item.get('unread_count', 0) > 0],
                    next_cursor=encode_cursor(scope, page.next_cursor) if page.next_cursor else None,
                    warnings=page.warnings, incomplete=page.incomplete)

    async def resolve(self, profile_id, reference):
        profile = self.profile(profile_id)
        if not isinstance(reference, str):
            raise TelegramError('INVALID_INPUT', 'Provide an exact chat ID or @username.')
        if re.fullmatch(r'-?\d+', reference):
            exact_id(reference, chat=True)
            profile.require(reference, 'read')
            candidates = [await self.chat(profile_id, reference)]
        elif re.fullmatch(r'@[A-Za-z][A-Za-z0-9_]{3,31}', reference):
            found = await self.adapter(profile_id).resolve(reference)
            candidates = [c.model_dump() for c in found if profile.permits(c.chat_id, 'read')]
        else:
            raise TelegramError('INVALID_INPUT', 'Provide an exact chat ID or @username.')
        return {'profile_id': profile_id, 'mode': profile.mode, 'candidates': candidates,
                'ambiguous': len(candidates) > 1,
                'warnings': ['Only readable matching chats are exposed.']}

    async def members(self, profile_id, chat_id, query='', limit=50):
        profile = self._navigation_profile(profile_id, chat_id, limit)
        if not isinstance(query, str) or len(query) > 256:
            raise TelegramError('INVALID_INPUT', 'Member query is limited to 256 characters.')
        if profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bot API cannot enumerate chat members.')
        return await self.adapter(profile_id).members(chat_id, query, limit)

    def require_action_permissions(self, profile, chat_id, operation, details):
        profile.require(chat_id, {'reaction': 'react', 'forward': 'send', 'poll': 'send',
                                  'pin': 'manage', 'unpin': 'manage', 'sticker': 'send',
                                  'poll_vote': 'send'}[operation])
        if operation in {'reaction', 'poll_vote'}:
            profile.require(chat_id, 'read')
        if operation == 'forward':
            profile.require(details['source_chat_id'], 'read')

    async def action_preview(self, profile_id, chat_id, operation, details, *, auto_commit=False):
        allowed = {
            'reaction': {'message_id', 'emoji'},
            'forward': {'source_chat_id', 'message_id', 'topic_id', 'schedule_date'},
            'pin': {'message_id'},
            'unpin': {'message_id'},
            'poll': {'question', 'options', 'is_anonymous', 'topic_id'},
            'sticker': {'sticker_id', 'emoji', 'message_id', 'topic_id', 'schedule_date'},
            'poll_vote': {'message_id', 'option_ids'},
        }
        if operation not in allowed or not isinstance(details, dict) or set(details) - allowed[operation]:
            raise TelegramError('INVALID_INPUT', 'Unsupported action fields.')
        exact_id(chat_id, chat=True)
        if operation not in {'poll', 'sticker'}:
            exact_id(details.get('message_id'))
        elif operation == 'sticker' and details.get('message_id') is not None:
            exact_id(details['message_id'])
        if operation == 'forward':
            exact_id(details.get('source_chat_id'), chat=True)
        if details.get('topic_id') is not None:
            exact_id(details['topic_id'])
            if int(details['topic_id']) > 2147483647:
                raise TelegramError('INVALID_INPUT', 'Forum topic ID is out of range.')
        if details.get('schedule_date') is not None:
            details = {**details, 'schedule_date': parse_schedule_date(details['schedule_date'])}
        if operation == 'reaction' and ('emoji' not in details or (details['emoji'] is not None and
                (not isinstance(details['emoji'], str) or not details['emoji'].strip()
                 or len(details['emoji'].encode('utf-16-le')) // 2 > 16))):
            raise TelegramError('INVALID_INPUT', 'Provide an ordinary emoji or null to clear reactions.')
        if operation == 'poll':
            bounded_text(details.get('question'), 300)
            options = details.get('options')
            if not isinstance(options, list) or not 2 <= len(options) <= 10:
                raise TelegramError('INVALID_INPUT', 'Poll requires 2–10 text options.')
            for option in options:
                bounded_text(option, 100)
            if type(details.get('is_anonymous', True)) is not bool:
                raise TelegramError('INVALID_INPUT', 'is_anonymous must be boolean.')
            details = {**details, 'is_anonymous': details.get('is_anonymous', True)}
        if operation == 'sticker':
            sticker_id = details.get('sticker_id')
            if not isinstance(sticker_id, str) or not sticker_id.strip() or len(sticker_id) > 256:
                raise TelegramError('INVALID_INPUT', 'Provide a valid sticker_id.')
            emoji = details.get('emoji', '')
            if not isinstance(emoji, str) or len(emoji.encode('utf-16-le')) // 2 > 16:
                raise TelegramError('INVALID_INPUT', 'Invalid sticker emoji.')
            details = {**details, 'emoji': emoji}
        if operation == 'poll_vote':
            option_ids = details.get('option_ids')
            if (not isinstance(option_ids, list) or len(option_ids) > 10
                    or any(type(item) is not int or not 0 <= item <= 9 for item in option_ids)
                    or len(set(option_ids)) != len(option_ids)):
                raise TelegramError('INVALID_INPUT', 'option_ids must be unique integers in 0..9.')
        profile = self.profile(profile_id)
        if details.get('schedule_date') is not None and profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Scheduled messages require a personal TDLib profile.')
        if operation == 'poll_vote' and profile.mode == 'bot':
            raise TelegramError('UNSUPPORTED_BY_MODE', 'Bots cannot vote in polls.')
        self.require_action_permissions(profile, chat_id, operation, details)
        if auto_commit:
            profile.require(chat_id, 'auto_commit')
        if operation == 'forward':
            await self.message(profile_id, details['source_chat_id'], details['message_id'])
        if operation == 'poll_vote':
            await self.message(profile_id, chat_id, details['message_id'])
        chat = await self.adapter(profile_id).chat(chat_id)
        result = self.store.preview({'profile_id': profile_id, 'mode': profile.mode, 'chat_id': chat_id,
            'chat_title': chat.title, 'operation': operation, **details}, self.config.preview_ttl)
        if auto_commit:
            return await self.commit(result['preview_id'], f"auto:{result['preview_id']}")
        return result

    async def execute_action(self, payload):
        operation, chat_id = payload['operation'], payload['chat_id']
        profile = self.profile(payload['profile_id'])
        self.require_action_permissions(profile, chat_id, operation, payload)
        adapter = self.adapter(profile.id)
        receipt = {'profile_id': profile.id, 'mode': profile.mode, 'chat_id': chat_id, 'operation': operation}
        if operation == 'forward':
            kwargs = {'schedule_date': payload['schedule_date']} if payload.get('schedule_date') is not None else {}
            message = await adapter.forward(chat_id, payload['source_chat_id'], payload['message_id'],
                                            payload.get('topic_id'), **kwargs)
            receipt.update(source_chat_id=payload['source_chat_id'], message_id=message.message_id, delivery=message.delivery)
        elif operation == 'poll':
            message = await adapter.poll(chat_id, payload['question'], payload['options'], payload['is_anonymous'], payload.get('topic_id'))
            receipt.update(message_id=message.message_id, delivery=message.delivery)
        elif operation == 'sticker':
            kwargs = {'schedule_date': payload['schedule_date']} if payload.get('schedule_date') is not None else {}
            message = await adapter.send_sticker(chat_id, payload['sticker_id'], payload.get('emoji', ''),
                                                 payload.get('message_id'), payload.get('topic_id'), **kwargs)
            receipt.update(message_id=message.message_id, delivery=message.delivery)
        elif operation == 'poll_vote':
            result = await adapter.vote_poll(chat_id, payload['message_id'], payload['option_ids'])
            receipt.update(message_id=payload['message_id'], poll_voted=result.get('poll_voted', True))
        elif operation == 'reaction':
            await adapter.reaction(chat_id, payload['message_id'], payload['emoji'])
            receipt.update(message_id=payload['message_id'], reaction_updated=True)
        else:
            await adapter.pin(chat_id, payload['message_id'], unpin=operation == 'unpin')
            receipt.update(message_id=payload['message_id'], pinned=operation == 'pin')
        return receipt
