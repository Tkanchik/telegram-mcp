import base64
import json
import queue

import pytest

from telegram_mcp.auth import Login, td_parameters
from telegram_mcp.config import Config, Profile
from telegram_mcp.errors import TelegramError


def test_parameters_disable_secret_chats_and_use_encryption_key(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEGRAM_API_ID", "12345")
    monkeypatch.setenv("TELEGRAM_API_HASH", "example-hash")
    monkeypatch.setenv("TELEGRAM_DATABASE_KEY", "example-key")
    p = Profile(id="p", mode="user")
    params = td_parameters(Config(state_dir=tmp_path), p)
    assert params["database_encryption_key"] == base64.b64encode(b"example-key").decode()
    assert params["use_secret_chats"] is False
    assert params["database_directory"] == str(tmp_path / "p" / "tdlib")


class Client:
    def __init__(self):
        self.queries = []

    async def request(self, query):
        self.queries.append(query)
        return {"@type": "ok"}


async def test_login_codes_and_password_are_prompted_as_secrets(tmp_path):
    prompts = []
    def ask(label, secret=False):
        prompts.append((label, secret))
        return "private"
    client = Client()
    login = Login(client, Config(state_dir=tmp_path), Profile(id="p", mode="user"), ask)
    await login.handle({"@type": "authorizationStateWaitCode"})
    await login.handle({"@type": "authorizationStateWaitPassword"})
    assert all(secret for _, secret in prompts)
    assert client.queries == [{"@type": "checkAuthenticationCode", "code": "private"},
                              {"@type": "checkAuthenticationPassword", "password": "private"}]


async def test_login_will_not_register_new_account(tmp_path):
    login = Login(Client(), Config(state_dir=tmp_path), Profile(id="p", mode="user"),
                  lambda *args, **kwargs: "")
    with pytest.raises(TelegramError, match="AUTH_UNSUPPORTED"):
        await login.handle({"@type": "authorizationStateWaitRegistration"})


async def test_login_does_not_repeat_initialization_for_transport_metadata(tmp_path, monkeypatch):
    from telegram_mcp.auth import terminal_login
    from telegram_mcp.tdjson import TDClient
    for name, value in [("TELEGRAM_API_ID", "12345"), ("TELEGRAM_API_HASH", "fake-hash"),
                        ("TELEGRAM_DATABASE_KEY", "fake-database-key")]:
        monkeypatch.setenv(name, value)
    class Native:
        def __init__(self):
            self.events = queue.Queue()
            self.methods = []
            self.destroyed = False
        def send(self, data):
            query = json.loads(data)
            method = query["@type"]
            self.methods.append(method)
            if method == "getAuthorizationState":
                state = {"@type": "authorizationStateWaitTdlibParameters"}
                self.events.put({"@type": "updateAuthorizationState", "authorization_state": state})
                self.events.put({**state, "@extra": query["@extra"]})
                return
            if method == "setTdlibParameters":
                if self.methods.count(method) > 1:
                    self.events.put({"@type": "error", "code": 400,
                        "message": "Initialization parameters are already set", "@extra": query["@extra"]})
                    return
                state = {"@type": "authorizationStateWaitPhoneNumber"}
            else:
                state = {"@type": "authorizationStateReady"}
            self.events.put({"@type": "updateAuthorizationState", "authorization_state": state})
            self.events.put({"@type": "ok", "@extra": query["@extra"]})
        def receive(self, timeout):
            try:
                return json.dumps(self.events.get(timeout=timeout)).encode()
            except queue.Empty:
                return None
        def destroy(self):
            self.destroyed = True
    native = Native()
    monkeypatch.setattr("telegram_mcp.tdjson.TDClient", lambda library, timeout, on_update:
                        TDClient(timeout=timeout, on_update=on_update, native=native))
    await terminal_login(Config(state_dir=tmp_path), Profile(id="p", mode="user"),
                         lambda *args, **kw: "fake-phone")
    assert native.methods == ["getAuthorizationState", "setTdlibParameters", "setAuthenticationPhoneNumber"]
    assert native.destroyed
