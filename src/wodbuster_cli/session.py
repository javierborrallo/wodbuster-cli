"""Session values loaded from the environment."""

import re
from collections.abc import Mapping
from dataclasses import dataclass
from urllib.parse import urlsplit

from .errors import ConfigError

ENV_BASE_URL = "BOOKING_BASE_URL"
ENV_AUTH = "BOOKING_WBAUTH"
ENV_IDU = "BOOKING_IDU"
LOOPBACK_HOSTS = ("127.0.0.1", "localhost")
IDU_PATTERN = re.compile(r"[0-9a-fA-F]{32}")
AUTH_FORBIDDEN = re.compile(r'[^\x21-\x7e]|[;"]')
URL_FORBIDDEN = re.compile(r"[^\x21-\x7e]|[?#@\\]")
NETLOC_FORBIDDEN = re.compile(r"[^A-Za-z0-9.\-:\[\]]")


@dataclass(frozen=True, repr=False)
class Session:
    base_url: str
    auth: str
    idu: str

    def __repr__(self) -> str:
        return "Session()"


def _required(env: Mapping[str, str], name: str) -> str:
    value = env.get(name, "")
    if not value:
        raise ConfigError(f"{name} is missing or empty")
    return value


def _base_url(raw: str) -> str:
    bad = ConfigError(f"{ENV_BASE_URL} is not a valid base URL")
    if raw.endswith("/"):
        raw = raw[:-1]
    if URL_FORBIDDEN.search(raw):
        raise bad
    parts = None
    try:
        parts = urlsplit(raw)
        host = parts.hostname
        port = parts.port
    except ValueError:
        parts = None
    if parts is None:
        raise bad
    if NETLOC_FORBIDDEN.search(parts.netloc) or parts.netloc.endswith(":") or port == 0:
        raise bad
    if parts.scheme not in ("http", "https") or not host:
        raise bad
    if parts.scheme == "http" and host not in LOOPBACK_HOSTS:
        raise bad
    if parts.path:
        raise bad
    return raw


def load_session(env: Mapping[str, str]) -> Session:
    """Build a Session from environment values or raise ConfigError."""
    base_url = _base_url(_required(env, ENV_BASE_URL))
    auth = _required(env, ENV_AUTH)
    idu = _required(env, ENV_IDU)
    if AUTH_FORBIDDEN.search(auth):
        raise ConfigError(f"{ENV_AUTH} has a forbidden character")
    if not IDU_PATTERN.fullmatch(idu):
        raise ConfigError(f"{ENV_IDU} is not 32 hexadecimal characters")
    return Session(base_url, auth, idu)
