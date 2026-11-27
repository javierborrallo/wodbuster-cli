"""Collect box, email, password and the remember choice for a login."""

import argparse
import getpass
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol, TextIO

from .errors import BoxNotFound, ConfigError, UsageError
from .login import parse_box

ENV_BOX = "WODBUSTER_BOX"
ENV_EMAIL = "WODBUSTER_EMAIL"
ENV_PASSWORD = "WODBUSTER_PASSWORD"
MAX_FILE_BYTES = 4 * 1024
YES_ANSWERS = ("", "y", "yes")
NO_ANSWERS = ("n", "no")
NOT_INTERACTIVE = (
    "no terminal for prompts. Use `wodbuster auth login --web`, or give "
    "--email-file and --password-file (or WODBUSTER_EMAIL and WODBUSTER_PASSWORD); "
    "--box (or WODBUSTER_BOX) is optional and only needed if auto-detection fails"
)
BOX_NOT_FOUND_MESSAGE = (
    "Could not detect your box automatically. Run auth login again with --box HOST or WODBUSTER_BOX."
)


@dataclass(frozen=True, repr=False)
class Credentials:
    box: str | None
    email: str
    password: str
    remember: bool

    def __repr__(self) -> str:
        return "Credentials()"


class Terminal(Protocol):
    interactive: bool

    def ask(self, prompt: str) -> str: ...

    def ask_hidden(self, prompt: str) -> str: ...


class StreamTerminal:
    """Prompts on one stream and reads answers from another."""

    def __init__(self, stdin: TextIO | None, err: TextIO | None) -> None:
        self._stdin = stdin
        self._err = err

    @property
    def interactive(self) -> bool:
        if self._stdin is None or self._err is None:
            return False
        try:
            return bool(self._stdin.isatty() and self._err.isatty())
        except (OSError, ValueError):
            return False

    def _line(self) -> str:
        line = self._stdin.readline()
        if line == "":
            raise ConfigError("input ended before all values were given")
        return line.rstrip("\r\n")

    def ask(self, prompt: str) -> str:
        self._err.write(prompt)
        self._err.flush()
        return self._line()

    def ask_hidden(self, prompt: str) -> str:
        if self._stdin is not sys.stdin:
            return self.ask(prompt)
        ended = False
        answer = ""
        try:
            answer = getpass.getpass(prompt, stream=self._err)
        except EOFError:
            ended = True
        if ended:
            raise ConfigError("input ended before all values were given")
        return answer


def _read_file(path: str, what: str) -> str:
    """Return the text of a small UTF-8 file without its trailing line break."""
    data = b""
    problem = None
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_FILE_BYTES + 1)
    except OSError:
        problem = f"the {what} file cannot be read"
    if problem is None and len(data) > MAX_FILE_BYTES:
        problem = f"the {what} file is larger than {MAX_FILE_BYTES} bytes"
    text = ""
    if problem is None:
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            problem = f"the {what} file is not UTF-8"
    if problem is not None:
        raise ConfigError(problem)
    return text.rstrip("\r\n")


def _from_sources(option: str | None, env_name: str, env: Mapping[str, str], what: str) -> str | None:
    """Return the file text or the variable value, or None when neither is set."""
    if option is not None:
        return _read_file(option, what)
    return env.get(env_name) or None


def _non_empty(value: str, what: str) -> str:
    if not value:
        raise ConfigError(f"{what} is empty")
    return value


def _remember(terminal: Terminal) -> bool:
    while True:
        answer = terminal.ask("Remember this device? [Y/n] ").strip().lower()
        if answer in YES_ANSWERS:
            return True
        if answer in NO_ANSWERS:
            return False


def ask_box(terminal: Terminal) -> str:
    """Prompt on an interactive terminal for the box host until valid; raise BoxNotFound on EOF."""
    prompt = "Could not detect your box automatically. Box host (for example mybox.wodbuster.com): "
    while True:
        try:
            answer = terminal.ask(prompt)
        except ConfigError:
            raise BoxNotFound(BOX_NOT_FOUND_MESSAGE) from None
        try:
            return parse_box(answer)
        except ConfigError:
            prompt = "Enter a valid box host (for example mybox.wodbuster.com): "


def collect(args: argparse.Namespace, env: Mapping[str, str], terminal: Terminal) -> Credentials:
    """Return the login values from options, the environment or the terminal."""
    if args.box is not None:
        box: str | None = parse_box(args.box)
    else:
        raw_env_box = env.get(ENV_BOX, "")
        box = parse_box(raw_env_box) if raw_env_box.strip() else None
    email = _from_sources(args.email_file, ENV_EMAIL, env, "email")
    password = _from_sources(args.password_file, ENV_PASSWORD, env, "password")
    if email is not None:
        email = _non_empty(email.strip(), "email")
    if password is not None:
        password = _non_empty(password, "password")
    if email is None or password is None:
        if not terminal.interactive:
            raise UsageError(NOT_INTERACTIVE)
    asked = False
    if email is None:
        asked = True
        email = _non_empty(terminal.ask("Email: ").strip(), "email")
    if password is None:
        asked = True
        password = _non_empty(terminal.ask_hidden("Password: "), "password")
    if args.no_remember:
        remember = False
    else:
        remember = _remember(terminal) if asked else True
    return Credentials(box, email, password, remember)
