import argparse
import io

import pytest

from wodbuster_cli.credentials import Credentials, StreamTerminal, collect
from wodbuster_cli.errors import ConfigError, UsageError

BOX = "demo.wodbuster.com"
EMAIL = "member@example.test"
PASSWORD = "test-password"


class FakeTerminal:
    """Terminal with scripted answers. It raises ConfigError at the end of input."""

    def __init__(self, answers=(), interactive=True):
        self.interactive = interactive
        self.answers = list(answers)
        self.prompts = []
        self.hidden_prompts = []

    def _next(self):
        if not self.answers:
            raise ConfigError("input ended")
        return self.answers.pop(0)

    def ask(self, prompt):
        self.prompts.append(prompt)
        return self._next()

    def ask_hidden(self, prompt):
        self.hidden_prompts.append(prompt)
        return self._next()


def namespace(**over):
    values = {"box": None, "email_file": None, "password_file": None, "no_remember": False}
    values.update(over)
    return argparse.Namespace(**values)


def write(tmp_path, name, content):
    path = tmp_path / name
    path.write_bytes(content if isinstance(content, bytes) else content.encode())
    return str(path)


def test_precedence_option_over_environment_over_terminal(tmp_path):
    env = {"WODBUSTER_BOX": "env.wodbuster.com", "WODBUSTER_EMAIL": "env@example.test",
           "WODBUSTER_PASSWORD": "env-pass"}
    args = namespace(box="Opt.wodbuster.com", email_file=write(tmp_path, "e", "file@example.test"),
                     password_file=write(tmp_path, "p", "file-pass"))
    terminal = FakeTerminal()
    got = collect(args, env, terminal)
    assert got == Credentials("opt.wodbuster.com", "file@example.test", "file-pass", True)
    assert terminal.prompts == [] and terminal.hidden_prompts == []
    got = collect(namespace(), env, terminal)
    assert got == Credentials("env.wodbuster.com", "env@example.test", "env-pass", True)
    assert terminal.prompts == [] and terminal.hidden_prompts == []
    terminal = FakeTerminal([BOX, EMAIL, PASSWORD, "y"])
    got = collect(namespace(), {}, terminal)
    assert got == Credentials(BOX, EMAIL, PASSWORD, True)


def test_precedence_is_per_value(tmp_path):
    env = {"WODBUSTER_BOX": BOX}
    terminal = FakeTerminal([PASSWORD, ""])
    got = collect(namespace(email_file=write(tmp_path, "e", EMAIL)), env, terminal)
    assert got == Credentials(BOX, EMAIL, PASSWORD, True)
    assert terminal.hidden_prompts and len(terminal.prompts) == 1


def test_password_kept(tmp_path):
    args = namespace(password_file=write(tmp_path, "p", " p w \n"))
    got = collect(args, {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL}, FakeTerminal())
    assert got.password == " p w "
    args = namespace(password_file=write(tmp_path, "q", " p w \r\n"))
    assert collect(args, {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL}, FakeTerminal()).password == " p w "


def test_email_stripped(tmp_path):
    args = namespace(email_file=write(tmp_path, "e", "  member@example.test  \n"))
    got = collect(args, {"WODBUSTER_BOX": BOX, "WODBUSTER_PASSWORD": PASSWORD}, FakeTerminal())
    assert got.email == EMAIL
    got = collect(namespace(), {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": f" {EMAIL} ",
                                "WODBUSTER_PASSWORD": PASSWORD}, FakeTerminal())
    assert got.email == EMAIL


@pytest.mark.parametrize("make", [
    lambda tmp: str(tmp / "missing"),
    lambda tmp: str(tmp),
    lambda tmp: write(tmp, "big", "x" * 4097),
    lambda tmp: write(tmp, "bad", b"\xff\xfeSECRETCONTENT"),
])
@pytest.mark.parametrize("option", ["email_file", "password_file"])
def test_unreadable_file(tmp_path, make, option):
    path = make(tmp_path)
    env = {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
    with pytest.raises(ConfigError) as exc:
        collect(namespace(**{option: path}), env, FakeTerminal())
    assert "SECRETCONTENT" not in str(exc.value) and path not in str(exc.value)
    assert exc.value.__context__ is None and exc.value.__cause__ is None


def test_file_at_limit_is_read(tmp_path):
    args = namespace(password_file=write(tmp_path, "p", "x" * 4096))
    got = collect(args, {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL}, FakeTerminal())
    assert got.password == "x" * 4096


def test_fifo_is_read(tmp_path):
    import os
    import threading

    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    writer = threading.Thread(target=lambda: fifo.write_text(PASSWORD + "\n"))
    writer.start()
    got = collect(namespace(password_file=str(fifo)), {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL},
                  FakeTerminal())
    writer.join()
    assert got.password == PASSWORD


@pytest.mark.parametrize("option", ["email_file", "password_file"])
def test_empty_file_is_error(tmp_path, option):
    env = {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
    terminal = FakeTerminal()
    with pytest.raises(ConfigError):
        collect(namespace(**{option: write(tmp_path, "empty", "")}), env, terminal)
    with pytest.raises(ConfigError):
        collect(namespace(**{option: write(tmp_path, "nl", "\r\n")}), env, terminal)
    assert terminal.prompts == [] and terminal.hidden_prompts == []


def test_empty_variable_counts_as_unset():
    env = {"WODBUSTER_BOX": "", "WODBUSTER_EMAIL": "", "WODBUSTER_PASSWORD": ""}
    terminal = FakeTerminal([BOX, EMAIL, PASSWORD, ""])
    got = collect(namespace(), env, terminal)
    assert got == Credentials(BOX, EMAIL, PASSWORD, True)


@pytest.mark.parametrize("answers", [["", EMAIL, PASSWORD], [BOX, "", PASSWORD], [BOX, EMAIL, ""]])
def test_empty_answer_is_error(answers):
    with pytest.raises(ConfigError):
        collect(namespace(), {}, FakeTerminal(answers))


def test_not_interactive():
    terminal = FakeTerminal(interactive=False)
    with pytest.raises(UsageError) as exc:
        collect(namespace(), {}, terminal)
    message = str(exc.value)
    for word in ("--web", "--email-file", "--password-file", "WODBUSTER_EMAIL", "WODBUSTER_PASSWORD",
                 "WODBUSTER_BOX"):
        assert word in message
    assert terminal.prompts == [] and terminal.hidden_prompts == []


def test_not_interactive_with_all_values(tmp_path):
    env = {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
    assert collect(namespace(), env, FakeTerminal(interactive=False)).remember is True


@pytest.mark.parametrize("answer, expected", [
    ("", True), ("y", True), ("yes", True), ("Y", True), ("YES", True), ("Yes", True),
    ("n", False), ("no", False), ("N", False), ("NO", False), ("No", False),
])
def test_remember_answer(answer, expected):
    terminal = FakeTerminal([BOX, EMAIL, PASSWORD, answer])
    assert collect(namespace(), {}, terminal).remember is expected
    assert len(terminal.prompts) == 3


def test_remember_asks_again():
    terminal = FakeTerminal([BOX, EMAIL, PASSWORD, "maybe", "yep", "n"])
    assert collect(namespace(), {}, terminal).remember is False
    assert len(terminal.prompts) == 5


def test_remember_end_of_input():
    with pytest.raises(ConfigError):
        collect(namespace(), {}, FakeTerminal([BOX, EMAIL, PASSWORD]))


def test_remember_not_asked_without_prompt():
    env = {"WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
    terminal = FakeTerminal()
    assert collect(namespace(), env, terminal).remember is True
    assert terminal.prompts == []


def test_no_remember_wins():
    terminal = FakeTerminal([BOX, EMAIL, PASSWORD])
    assert collect(namespace(no_remember=True), {}, terminal).remember is False
    assert len(terminal.prompts) == 2


@pytest.mark.parametrize("box", ["", "demo.example.test", "wodbuster.com", "a.b.wodbuster.com"])
def test_bad_box_before_password(box):
    terminal = FakeTerminal([box, EMAIL, PASSWORD])
    with pytest.raises(ConfigError):
        collect(namespace(), {}, terminal)
    assert terminal.hidden_prompts == []


def test_bad_box_option_before_prompts():
    terminal = FakeTerminal([EMAIL, PASSWORD])
    with pytest.raises(ConfigError):
        collect(namespace(box="demo.example.test"), {}, terminal)
    assert terminal.prompts == [] and terminal.hidden_prompts == []


def test_credentials_repr_hides_values():
    text = repr(Credentials(BOX, EMAIL, PASSWORD, True))
    assert PASSWORD not in text and EMAIL not in text


def test_stream_terminal():
    stdin, err = io.StringIO("first\r\nsecond\n"), io.StringIO()
    terminal = StreamTerminal(stdin, err)
    assert terminal.interactive is False
    assert terminal.ask("Q1: ") == "first"
    assert terminal.ask_hidden("Q2: ") == "second"
    assert err.getvalue() == "Q1: Q2: "
    with pytest.raises(ConfigError):
        terminal.ask("Q3: ")
    with pytest.raises(ConfigError):
        terminal.ask_hidden("Q4: ")
