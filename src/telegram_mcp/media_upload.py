"""Private immutable upload copies; no user source path enters a preview."""
import hashlib
import os
import stat
import uuid
from pathlib import Path

from .config import private_directory
from .errors import TelegramError
from .media import _absolute, _parent, _within


def validate_items(items: list[dict]) -> None:
    if not 1 <= len(items) <= 10:
        raise TelegramError("INVALID_MEDIA", "Provide one attachment or an album of 2–10 attachments.")
    kinds = {item.get("kind") for item in items}
    if not kinds <= {"document", "photo", "video", "audio", "voice"}:
        raise TelegramError("INVALID_MEDIA", "Unsupported attachment kind.")
    if len(items) > 1 and not (kinds <= {"photo", "video"} or kinds == {"document"} or kinds == {"audio"}):
        raise TelegramError("INVALID_MEDIA", "Albums support photos/videos together, documents together, or audio together.")


def _mime(header: bytes, kind: str) -> str:
    detected = None
    if header.startswith(b'\x89PNG\r\n\x1a\n'):
        detected = 'image/png'
    elif header.startswith(b'\xff\xd8\xff'):
        detected = 'image/jpeg'
    elif header.startswith((b'GIF87a', b'GIF89a')):
        detected = 'image/gif'
    elif header.startswith(b'RIFF') and header[8:12] == b'WEBP':
        detected = 'image/webp'
    elif header[4:8] == b'ftyp' and len(header) >= 12:
        if header[8:12] in (b'M4A ', b'M4B '):
            detected = 'audio/mp4'
        elif header[8:12] in (b'isom', b'iso2', b'iso5', b'iso6', b'mp41', b'mp42', b'avc1', b'M4V ', b'dash', b'MSNV'):
            detected = 'video/mp4'
    elif header.startswith(b'\x1a\x45\xdf\xa3') and b'webm' in header:
        detected = 'video/webm'
    elif header.startswith(b'OggS'):
        detected = 'audio/ogg'
    elif header.startswith(b'fLaC'):
        detected = 'audio/flac'
    elif header.startswith(b'RIFF') and header[8:12] == b'WAVE':
        detected = 'audio/wav'
    elif header.startswith(b'ID3') or (len(header) > 1 and header[0] == 255 and header[1] & 0xe0 == 0xe0):
        detected = 'audio/mpeg'
    if kind == 'document':
        return detected or 'application/octet-stream'
    valid = {'photo': {'image/jpeg', 'image/png'}, 'video': {'video/mp4'},
             'audio': {'audio/mpeg', 'audio/mp4'}, 'voice': {'audio/ogg', 'audio/mpeg', 'audio/mp4'}}
    if kind not in valid or detected not in valid[kind]:
        raise TelegramError('INVALID_MEDIA', 'Attachment signature does not match a supported format for its kind.')
    if kind == 'voice' and detected == 'audio/ogg' and b'OpusHead' not in header:
        raise TelegramError('INVALID_MEDIA', 'OGG voice attachments must contain Opus audio.')
    return detected


def _read_file(path: Path, max_bytes: int, output=None) -> tuple[int, str, bytes]:
    with _parent(path) as parent:
        fd = os.open(path.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise TelegramError('PATH_DENIED', 'Attachment must be a regular file.')
        if info.st_size > max_bytes:
            raise TelegramError('MEDIA_TOO_LARGE', 'Attachment exceeds the configured byte limit.')
        digest, size, header = hashlib.sha256(), 0, b''
        while block := stream.read(min(65536, max_bytes - size + 1)):
            size += len(block)
            if size > max_bytes:
                raise TelegramError('MEDIA_TOO_LARGE', 'Attachment exceeds the configured byte limit.')
            digest.update(block)
            if len(header) < 4096:
                header += block[:4096 - len(header)]
            if output:
                output.write(block)
        if size == 0:
            raise TelegramError('INVALID_MEDIA', 'Attachment is empty.')
        return size, digest.hexdigest(), header


def snapshot_upload(config, path: str, kind: str) -> dict:
    source = _absolute(Path(path))
    _within(source, config.upload_roots)
    state = _absolute(config.state_dir)
    if source.is_relative_to(state) or '.state' in source.parts:
        raise TelegramError('PATH_DENIED', 'Private application state cannot be uploaded.')
    validate_items([{'kind': kind}])
    destination = None
    try:
        with _parent(state):
            private_directory(state)
        root = private_directory(state / 'uploads')
        # Pin every parent before creating a private randomly named container.
        container = root / uuid.uuid4().hex
        with _parent(container) as parent:
            os.mkdir(container.name, mode=0o700, dir_fd=parent)
        destination = container / source.name
        with _parent(destination) as parent:
            fd = os.open(destination.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=parent)
        with os.fdopen(fd, 'wb') as output:
            size, digest, header = _read_file(source, config.max_upload_bytes, output)
        mime_type = _mime(header, kind)
        return {'path': str(destination), 'source_path': str(source), 'name': source.name, 'kind': kind,
                'size': size, 'mime_type': mime_type, 'sha256': digest}
    except OSError:
        raise TelegramError('PATH_DENIED', 'Cannot access the attachment safely.') from None
    finally:
        if destination is not None and 'mime_type' not in locals():
            try:
                with _parent(destination) as parent:
                    os.unlink(destination.name, dir_fd=parent)
                with _parent(destination.parent) as parent:
                    os.rmdir(destination.parent.name, dir_fd=parent)
            except OSError:
                pass


def verify_upload(config, item: dict) -> Path:
    try:
        path = _absolute(Path(item['path']))
        _within(_absolute(Path(item['source_path'])), config.upload_roots)
        _within(path, [_absolute(config.state_dir) / 'uploads'])
        size, digest, header = _read_file(path, config.max_upload_bytes)
        if size != item['size'] or digest != item['sha256'] or path.name != item['name']:
            raise TelegramError('UPLOAD_CHANGED', 'The prepared attachment changed; prepare a new preview.')
        if _mime(header, item['kind']) != item['mime_type']:
            raise TelegramError('UPLOAD_CHANGED', 'The prepared attachment changed; prepare a new preview.')
        return path
    except (OSError, KeyError, TypeError, ValueError):
        raise TelegramError('PATH_DENIED', 'Cannot access the prepared attachment safely.') from None


def cleanup_uploads(config, referenced_paths: set[str], older_than: float) -> int:
    """Remove expired copies not referenced by a live or uncertain write preview."""
    root = _absolute(config.state_dir) / 'uploads'
    removed = 0
    try:
        with _parent(root / 'entry') as root_fd:
            for name in os.listdir(root_fd):
                if len(name) != 32 or any(c not in '0123456789abcdef' for c in name):
                    continue
                try:
                    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
                    try:
                        for filename in os.listdir(fd):
                            path = root / name / filename
                            info = os.stat(filename, dir_fd=fd, follow_symlinks=False)
                            if str(path) not in referenced_paths and stat.S_ISREG(info.st_mode) and info.st_mtime < older_than:
                                os.unlink(filename, dir_fd=fd)
                                removed += 1
                    finally:
                        os.close(fd)
                    os.rmdir(name, dir_fd=root_fd)
                except OSError:
                    continue
    except OSError:
        pass
    return removed


def discard_upload(item: dict) -> None:
    path = Path(item['path'])
    try:
        with _parent(path) as parent:
            os.unlink(path.name, dir_fd=parent)
        with _parent(path.parent) as parent:
            os.rmdir(path.parent.name, dir_fd=parent)
    except OSError:
        pass
