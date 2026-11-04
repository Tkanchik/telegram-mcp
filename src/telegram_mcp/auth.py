import asyncio
import base64

from .config import Config, Profile, private_directory
from .errors import TelegramError


def td_parameters(config: Config, profile: Profile) -> dict:
    try:
        api_id = int(profile.secret("api_id"))
        if api_id <= 0:
            raise ValueError
    except ValueError:
        raise TelegramError("CONFIG_ERROR", "Telegram API ID must be a positive integer.") from None
    directory = private_directory(private_directory(config.state_dir) / profile.id)
    database = private_directory(directory / "tdlib")
    files = private_directory(directory / "files")
    return {
        "@type": "setTdlibParameters",
        "database_directory": str(database),
        "files_directory": str(files),
        "database_encryption_key": base64.b64encode(profile.secret("database_key").encode()).decode(),
        "use_message_database": True,
        "use_chat_info_database": True,
        "use_file_database": True,
        "use_secret_chats": False,
        "api_id": api_id,
        "api_hash": profile.secret("api_hash"),
        "system_language_code": "ru",
        "device_model": "Telegram Local MCP",
        "system_version": "Linux",
        "application_version": "0.1.0",
        "use_test_dc": False,
    }


class Login:
    def __init__(self, client, config: Config, profile: Profile, ask):
        self.client = client
        self.config = config
        self.profile = profile
        self.ask = ask

    async def handle(self, state: dict) -> bool:
        kind = state["@type"]
        if kind == "authorizationStateReady":
            return True
        if kind == "authorizationStateWaitTdlibParameters":
            await self.client.request(td_parameters(self.config, self.profile))
            return False
        questions = {
            "authorizationStateWaitPhoneNumber": ("Phone number: ", "setAuthenticationPhoneNumber", "phone_number"),
            "authorizationStateWaitCode": ("Telegram code: ", "checkAuthenticationCode", "code"),
            "authorizationStateWaitPassword": ("2FA password: ", "checkAuthenticationPassword", "password"),
            "authorizationStateWaitEmailAddress": ("Email address: ", "setAuthenticationEmailAddress", "email_address"),
            "authorizationStateWaitEmailCode": ("Email code: ", "checkAuthenticationEmailCode", "code"),
        }
        if kind not in questions:
            raise TelegramError("AUTH_UNSUPPORTED", f"Complete this login step in Telegram: {kind}.")
        label, method, field = questions[kind]
        value = await asyncio.to_thread(self.ask, label, secret=True)
        if not value:
            raise TelegramError("AUTH_REQUIRED", "Login cancelled.")
        if kind == "authorizationStateWaitEmailCode":
            value = {"@type": "emailAddressAuthenticationCode", "code": value}
        await self.client.request({"@type": method, field: value})
        return False


async def terminal_login(config: Config, profile: Profile, ask) -> None:
    from .tdjson import TDClient

    events = asyncio.Queue()
    client = TDClient(config.tdlib_path, config.request_timeout, events.put_nowait)
    try:
        state = await client.request({"@type": "getAuthorizationState"})
        login = Login(client, config, profile, ask)
        while True:
            if await login.handle(state):
                return
            async with asyncio.timeout(300):
                while True:
                    event = await events.get()
                    if event.get("@type") == "updateAuthorizationState":
                        next_state = event["authorization_state"]
                        if next_state != state:
                            state = next_state
                            break
    finally:
        await client.close()
