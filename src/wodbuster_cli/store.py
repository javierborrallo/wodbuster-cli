"""Session file and session choice."""

import json
import os
import stat
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from .errors import ConfigError, SessionExpired
from .session import ENV_AUTH, ENV_BASE_URL, ENV_IDU, Session, load_session, make_session

MAX_BYTES = 64 * 1024
APP_DIR = "wodbuster-cli"
FILE_NAME = "session.json"
LOGIN_HINT = "run `wodbuster auth login`"
ENV_NAMES = (ENV_BASE_URL, ENV_AUTH, ENV_IDU)


@dataclass(frozen=True, repr=False)
class SavedSession:
    session: Session
    expires: datetime | None

    def __repr__(self) -> str:
        return "SavedSession()"


@dataclass(frozen=True, repr=False)
class Resolved:
    session: Session
    source: str
    expires: datetime | None

    def __repr__(self) -> str:
        return "Resolved()"


def _absolute(value: str) -> bool:
    return bool(value) and os.path.isabs(value)


def session_path(env: Mapping[str, str]) -> Path:
    """Return the session file path from XDG_CONFIG_HOME or HOME."""
    xdg = env.get("XDG_CONFIG_HOME", "")
    if _absolute(xdg):
        return Path(xdg) / APP_DIR / FILE_NAME
    home = env.get("HOME", "")
    if _absolute(home):
        return Path(home) / ".config" / APP_DIR / FILE_NAME
    raise ConfigError("no usable configuration directory: set HOME or XDG_CONFIG_HOME to an absolute path")


def prepare(path: Path) -> None:
    """Ensure the session directory is private and writable."""
    problem = _prepare_dir(path.parent)
    if problem is not None:
        raise ConfigError(problem)


def _prepare_dir(directory: Path) -> str | None:
    """Create and test the session directory with a temporary file."""
    if directory.is_symlink():
        return "the session directory is a symbolic link"
    descriptor: int | None = None
    temporary: str | None = None
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        if directory.is_symlink() or not directory.is_dir():
            return "the session directory is not a directory"
        directory.chmod(0o700)
        descriptor, temporary = tempfile.mkstemp(dir=directory, prefix=".session-", suffix=".tmp")
        os.close(descriptor)
        descriptor = None
        os.unlink(temporary)
        temporary = None
    except OSError:
        return "the session directory cannot be written"
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError:
                pass
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return None


def save(path: Path, saved: SavedSession) -> None:
    """Write the session file atomically with mode 0600 in a directory with mode 0700."""
    if saved.expires is not None and saved.expires.utcoffset() is None:
        raise ConfigError("the expiry has no time zone")
    prepare(path)
    problem = _write(path, saved)
    if problem is not None:
        raise ConfigError(problem)


def _write(path: Path, saved: SavedSession) -> str | None:
    expires = saved.expires
    document = {
        "base_url": saved.session.base_url,
        "auth": saved.session.auth,
        "idu": saved.session.idu,
        "expires": None if expires is None else expires.astimezone(UTC).isoformat(),
    }
    text = json.dumps(document)
    temporary = None
    try:
        descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".session-", suffix=".tmp")
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError:
        return "the session file cannot be written"
    finally:
        if temporary is not None:
            try:
                os.unlink(temporary)
            except OSError:
                pass
    return None


def _open(path: Path) -> tuple[bytes | None, str | None]:
    """Return the file bytes or a problem text."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None, f"no session found; {LOGIN_HINT}"
    except OSError:
        return None, "the session file cannot be opened"
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode):
            return None, "the session file is not a regular file"
        if info.st_uid != os.getuid():
            return None, "the session file belongs to another user"
        if info.st_mode & 0o077:
            return None, "the session file is open to other users"
        if info.st_size > MAX_BYTES:
            return None, "the session file is too large"
        data = os.read(descriptor, MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            return None, "the session file is too large"
        return data, None
    except OSError:
        return None, "the session file cannot be read"
    finally:
        os.close(descriptor)


def _parse(data: bytes) -> SavedSession | None:
    """Return the saved session or None when the content is not valid."""
    try:
        document = json.loads(data.decode("utf-8"))
    except (ValueError, RecursionError):
        return None
    if not isinstance(document, dict):
        return None
    base_url, auth, idu = (document.get(key) for key in ("base_url", "auth", "idu"))
    if not all(type(value) is str for value in (base_url, auth, idu)):
        return None
    if "expires" not in document:
        return None
    raw_expires = document["expires"]
    expires = None
    if raw_expires is not None:
        if type(raw_expires) is not str:
            return None
        try:
            expires = datetime.fromisoformat(raw_expires)
        except ValueError:
            return None
        if expires.utcoffset() is None:
            return None
        try:
            expires = expires.astimezone(UTC)
        except (OverflowError, ValueError):
            return None
    try:
        session = make_session(base_url, auth, idu)
    except ConfigError:
        return None
    return SavedSession(session, expires)


def read(path: Path) -> SavedSession:
    """Read the session file or raise ConfigError."""
    data, problem = _open(path)
    if data is None:
        raise ConfigError(problem)
    saved = _parse(data)
    if saved is None:
        raise ConfigError("the session file is not valid")
    return saved


def resolve(env: Mapping[str, str], *, now: datetime | None = None) -> Resolved:
    """Choose the session: the environment when complete, else the file."""
    present = [name for name in ENV_NAMES if env.get(name, "")]
    if len(present) == len(ENV_NAMES):
        return Resolved(load_session(env), "environment", None)
    if present:
        raise ConfigError("set all of " + ", ".join(ENV_NAMES) + " or none of them")
    saved = read(session_path(env))
    current = now if now is not None else datetime.now(UTC)
    if saved.expires is not None and saved.expires <= current:
        raise SessionExpired(f"the session has expired; {LOGIN_HINT}")
    return Resolved(saved.session, "file", saved.expires)
