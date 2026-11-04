import json
import os
import secrets
import stat
import tempfile

from .config import Config, Profile, private_directory
from .errors import TelegramError


def _read(config: Config) -> dict[str, str]:
    path = config.state_dir / "credentials.json"
    if path.is_symlink():
        raise TelegramError("CREDENTIALS_UNSAFE", "Credential file must not be a symbolic link.")
    if not path.exists():
        return {}
    private_directory(config.state_dir)
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077 or info.st_size > 65536:
        raise TelegramError("CREDENTIALS_UNSAFE", "Credential file must be owned by you with mode 0600.")
    try:
        saved = json.loads(path.read_text())
    except (ValueError, UnicodeError):
        raise TelegramError("CONFIG_ERROR", "Credential file is not valid JSON.") from None
    if not isinstance(saved, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in saved.items()):
        raise TelegramError("CONFIG_ERROR", "Credential file must contain string environment values.")
    return saved


def load_credentials(config: Config) -> None:
    saved = _read(config)
    allowed = {getattr(p, f"{field}_env") for p in config.profiles
               for field in ["api_id", "api_hash", "database_key", "bot_token"]}
    for name, value in saved.items():
        if name in allowed:
            os.environ.setdefault(name, value)


def setup_credentials(config: Config, profile: Profile, ask) -> None:
    private_directory(config.state_dir)
    saved = _read(config)
    fields = ["api_id", "api_hash"] if profile.mode == "user" else ["bot_token"]
    for field in fields:
        name = getattr(profile, f"{field}_env")
        if name in saved:
            continue
        value = os.environ.get(name) or ask(f"{name}: ", secret=True)
        if not value:
            raise TelegramError("CONFIG_REQUIRED", "Credential setup cancelled.")
        if field == "api_id" and (not value.isdecimal() or int(value) <= 0):
            raise TelegramError("CONFIG_ERROR", "API ID must be a positive integer.")
        saved[name] = value
    if profile.mode == "user" and profile.database_key_env not in saved:
        saved[profile.database_key_env] = os.environ.get(profile.database_key_env) or secrets.token_urlsafe(48)
    with tempfile.NamedTemporaryFile(mode="w", dir=config.state_dir, delete=False) as stream:
        temporary = stream.name
        try:
            json.dump(saved, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(temporary, config.state_dir / "credentials.json")
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
