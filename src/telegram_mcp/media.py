import os
import stat
from contextlib import contextmanager
from pathlib import Path

from .errors import TelegramError


def _absolute(path: Path) -> Path:
    if not path.is_absolute() or ".." in path.parts:
        raise TelegramError("PATH_DENIED", "Use an absolute path within a configured directory.")
    return path


def _within(path: Path, roots: list[Path]) -> None:
    _absolute(path)
    if not any(path.is_relative_to(_absolute(root)) and path != root for root in roots):
        raise TelegramError("PATH_DENIED", "Path is outside configured directories.")


@contextmanager
def _parent(path: Path):
    """Walk each directory without following symlinks and pin the parent inode."""
    _absolute(path)
    descriptor = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
    try:
        for part in path.parent.parts[1:]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = child
        yield descriptor
    finally:
        os.close(descriptor)


@contextmanager
def destination_file(path: Path, roots: list[Path]):
    _within(path, roots)
    try:
        with _parent(path) as parent:
            descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                                 0o600, dir_fd=parent)
            try:
                with os.fdopen(descriptor, "wb") as output:
                    yield output
            except BaseException:
                os.unlink(path.name, dir_fd=parent)
                raise
    except FileExistsError:
        raise TelegramError("FILE_EXISTS", "Destination already exists; choose a new filename.") from None
    except OSError:
        raise TelegramError("PATH_DENIED", "Cannot access the destination safely.") from None


def copy_cached_file(source: Path, cache_root: Path, output, max_bytes: int) -> int:
    _within(source, [cache_root])
    try:
        with _parent(source) as parent:
            descriptor = os.open(source.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as incoming:
            info = os.fstat(incoming.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise TelegramError("PATH_DENIED", "The cache entry is not a regular file.")
            if info.st_size > max_bytes:
                raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
            count = 0
            while block := incoming.read(min(65536, max_bytes - count + 1)):
                count += len(block)
                if count > max_bytes:
                    raise TelegramError("MEDIA_TOO_LARGE", "Attachment exceeds the configured byte limit.")
                output.write(block)
            return count
    except OSError:
        raise TelegramError("PATH_DENIED", "Cannot access the managed cache file safely.") from None
