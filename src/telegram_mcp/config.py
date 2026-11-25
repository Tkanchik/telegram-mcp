import os
import re
import stat
import tomllib
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .errors import TelegramError


class Profile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    id: str = Field(pattern=r"^[a-zA-Z0-9_-]{1,40}$")
    mode: Literal["user", "bot"]
    read_chats: list[str] = Field(default_factory=list)
    send_chats: list[str] = Field(default_factory=list)
    manage_chats: list[str] = Field(default_factory=list)
    download_chats: list[str] = Field(default_factory=list)
    mark_read_chats: list[str] = Field(default_factory=list)
    react_chats: list[str] = Field(default_factory=list)
    auto_commit_chats: list[str] = Field(default_factory=list)
    api_id_env: str = "TELEGRAM_API_ID"
    api_hash_env: str = "TELEGRAM_API_HASH"
    database_key_env: str = "TELEGRAM_DATABASE_KEY"
    bot_token_env: str = "TELEGRAM_BOT_TOKEN"

    @field_validator("read_chats", "send_chats", "manage_chats", "download_chats",
                     "mark_read_chats", "react_chats", "auto_commit_chats")
    @classmethod
    def valid_chats(cls, values: list[str]) -> list[str]:
        if any(v != "*" and not re.fullmatch(r"-?[1-9]\d{0,19}", v) for v in values):
            raise ValueError("Chat IDs must be nonzero decimal strings or '*'.")
        return values

    def permits(self, chat_id: str, action: str) -> bool:
        allowed = {"read": self.read_chats, "send": self.send_chats,
                   "manage": self.manage_chats, "download": self.download_chats,
                   "mark_read": self.mark_read_chats, "react": self.react_chats,
                   "auto_commit": self.auto_commit_chats}[action]
        return "*" in allowed or str(chat_id) in allowed

    def require(self, chat_id: str, action: str) -> None:
        if not self.permits(chat_id, action):
            raise TelegramError("PERMISSION_DENIED", f"Chat is not allowed for '{action}'.")

    def secret(self, name: str) -> str:
        env_name = getattr(self, f"{name}_env")
        value = os.environ.get(env_name)
        if not value:
            raise TelegramError("CONFIG_REQUIRED", f"Set environment variable {env_name}.")
        return value


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state_dir: Path
    tdlib_path: str | None = None
    request_timeout: float = Field(default=30, ge=1, le=300)
    preview_ttl: int = Field(default=300, ge=10, le=3600)
    download_roots: list[Path] = Field(default_factory=list)
    max_download_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=2 * 1024 * 1024 * 1024)
    upload_roots: list[Path] = Field(default_factory=list)
    max_upload_bytes: int = Field(default=20 * 1024 * 1024, ge=1, le=50 * 1024 * 1024)
    transcribe_engine: Literal["auto", "faster_whisper", "whisper_cli", "disabled"] = "auto"
    transcribe_model: str = "base"
    transcribe_command: str | None = None
    transcribe_device: Literal["auto", "cpu", "cuda"] = "auto"
    transcribe_language: str | None = None
    daemon_socket: Path | None = None
    profiles: list[Profile] = Field(default_factory=list)

    @model_validator(mode="after")
    def unique_profiles(self):
        if len({p.id for p in self.profiles}) != len(self.profiles):
            raise ValueError("Profile IDs must be unique.")
        return self

    def effective_daemon_socket(self) -> Path:
        return self.daemon_socket or (self.state_dir / "daemon.sock")


def private_directory(path: Path) -> Path:
    if path.is_symlink():
        raise TelegramError("CONFIG_ERROR", "State directory must not be a symbolic link.")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise TelegramError("CONFIG_ERROR", "State directory must be owned by you with mode 0700.")
    return path


def load_config(path: Path) -> Config:
    with path.open("rb") as stream:
        data = tomllib.load(stream)
    state = Path(data.get("state_dir", ".state")).expanduser()
    data["state_dir"] = state if state.is_absolute() else path.absolute().parent / state
    if data.get("daemon_socket"):
        sock = Path(data["daemon_socket"]).expanduser()
        data["daemon_socket"] = sock if sock.is_absolute() else path.absolute().parent / sock
    if data.get("tdlib_path"):
        library = Path(data["tdlib_path"]).expanduser()
        data["tdlib_path"] = str(library if library.is_absolute() else path.absolute().parent / library)
    for key in ("download_roots", "upload_roots"):
        if key not in data:
            continue
        data[key] = [Path(os.path.abspath(Path(root).expanduser()
                                  if Path(root).expanduser().is_absolute()
                                  else path.absolute().parent / Path(root).expanduser()))
                                  for root in data[key]]
    return Config.model_validate(data)
