"""Tests for automatic box detection at login and fallback handling."""

import io
import json
import threading
from datetime import UTC, date, datetime
from urllib.parse import urlsplit

import httpx
import pytest

from stub_server import ROADTOBOX_PATH, RoadToBoxMode
from wodbuster_cli import cli, store, web
from wodbuster_cli import login as platform_login
from wodbuster_cli.credentials import Credentials, ask_box
from wodbuster_cli.errors import Blocked, BoxNotFound, ConfigError, UnexpectedResponse
from wodbuster_cli.login import PLATFORM, parse_box, platform_box_from_url
from wodbuster_cli.session import Session

DAY = date(2026, 11, 27)
EMAIL = "member@example.test"
PASSWORD = "test-password"


class TtyIO(io.StringIO):
    def isatty(self):
        return True


def real_now() -> datetime:
    return datetime.now(UTC)


def one_json(text: str):
    assert text.endswith("\n") and text.count("\n") == 1
    return json.loads(text)


def error_of(text: str):
    body = one_json(text)
    assert set(body) == {"error"}
    return body["error"]


# --- Host validation and platform_box_from_url ---


@pytest.mark.parametrize("raw, expected", [
    ("mybox.wodbuster.com", "mybox.wodbuster.com"),
    ("https://MyBox.wodbuster.com/", "mybox.wodbuster.com"),
    ("  gym-1.wodbuster.com  ", "gym-1.wodbuster.com"),
])
def test_parse_box_accepts_valid_boxes(raw, expected):
    assert parse_box(raw) == expected


@pytest.mark.parametrize("bad", [
    "", "   ", "wodbuster.com", "www.wodbuster.com", "my.wodbuster.com",
    "https://www.wodbuster.com/", "https://MY.wodbuster.com",
    "a.b.wodbuster.com", "evil.example.test", "mybox.wodbuster.com:443",
])
def test_parse_box_rejects_reserved_and_invalid(bad):
    with pytest.raises(ConfigError):
        parse_box(bad)


@pytest.mark.parametrize("url, expected", [
    ("https://mybox.wodbuster.com/user", "mybox.wodbuster.com"),
    ("https://MYBOX.wodbuster.com/user?a=1", "mybox.wodbuster.com"),
    ("https://wodbuster.com/account/select.aspx", None),
    ("https://www.wodbuster.com/user", None),
    ("https://my.wodbuster.com/user", None),
    ("https://a.b.wodbuster.com/user", None),
    ("http://mybox.wodbuster.com/user", None),
    ("https://mybox.wodbuster.com:8443/user", None),
    ("https://user@mybox.wodbuster.com/user", None),
    ("https://evil.example.test/user", None),
])
def test_platform_box_from_url(url, expected):
    assert platform_box_from_url(url) == expected
    assert PLATFORM.box_from_url(url) == expected


# --- Login auto-detection and roadtobox modes ---


@pytest.mark.parametrize("mode", [RoadToBoxMode.OK, RoadToBoxMode.SCHEME_RELATIVE])
def test_login_auto_detects_box(platform, mode):
    platform.roadtobox_mode = mode
    platform.roadtobox_box = "detectedbox"
    saved = platform_login.login(
        None, EMAIL, PASSWORD, True,
        today=DAY, endpoints=platform.login_endpoints(),
    )
    assert saved.session.idu == platform.session.idu
    assert platform.used_boxes == ["detectedbox.wodbuster.com"]
    assert ("GET", ROADTOBOX_PATH) in platform.login_requests


def test_login_explicit_box_skips_roadtobox(platform):
    saved = platform_login.login(
        "explicit.wodbuster.com", EMAIL, PASSWORD, True,
        today=DAY, endpoints=platform.login_endpoints(),
    )
    assert saved.session.idu == platform.session.idu
    assert platform.used_boxes == ["explicit.wodbuster.com"]
    assert ("GET", ROADTOBOX_PATH) not in platform.login_requests


def test_login_picks_up_rotated_cookie_from_roadtobox(platform):
    platform.roadtobox_mode = RoadToBoxMode.ROTATE_COOKIE
    saved = platform_login.login(
        None, EMAIL, PASSWORD, True,
        today=DAY, endpoints=platform.login_endpoints(),
    )
    assert saved.session.auth == platform.rotated_auth


@pytest.mark.parametrize("mode", [RoadToBoxMode.NON_BOX_REDIRECT, RoadToBoxMode.CHOOSER_200])
def test_login_not_found_without_ask_box_raises_box_not_found(platform, mode):
    platform.roadtobox_mode = mode
    with pytest.raises(BoxNotFound) as exc:
        platform_login.login(
            None, EMAIL, PASSWORD, True,
            today=DAY, endpoints=platform.login_endpoints(),
        )
    assert exc.value.code == "box_not_found"
    assert platform.roadtobox_box not in str(exc.value)
    assert platform.used_boxes == []


@pytest.mark.parametrize("mode", [RoadToBoxMode.NON_BOX_REDIRECT, RoadToBoxMode.CHOOSER_200])
def test_login_not_found_calls_ask_box_reusing_session(platform, mode):
    platform.roadtobox_mode = mode
    asked: list[bool] = []

    def fallback():
        asked.append(True)
        return "askedbox.wodbuster.com"

    saved = platform_login.login(
        None, EMAIL, PASSWORD, True,
        today=DAY, endpoints=platform.login_endpoints(), ask_box=fallback,
    )
    assert saved.session.idu == platform.session.idu
    assert asked == [True]
    assert platform.used_boxes == ["askedbox.wodbuster.com"]
    # Single login POST + single remember POST (no second login).
    assert len(platform.login_posts) == 2


@pytest.mark.parametrize("mode, exc_type", [
    (RoadToBoxMode.LOGIN_200, UnexpectedResponse),
    (RoadToBoxMode.LOGIN_REDIRECT, UnexpectedResponse),
    (RoadToBoxMode.REDIRECT_AWAY, UnexpectedResponse),
    (RoadToBoxMode.MISSING_LOCATION, UnexpectedResponse),
    (RoadToBoxMode.SERVER_ERROR, UnexpectedResponse),
    (RoadToBoxMode.CHALLENGE, Blocked),
])
def test_login_roadtobox_protocol_errors_do_not_call_ask_box(platform, mode, exc_type):
    platform.roadtobox_mode = mode
    called: list[bool] = []
    with pytest.raises(exc_type) as exc:
        platform_login.login(
            None, EMAIL, PASSWORD, True,
            today=DAY, endpoints=platform.login_endpoints(),
            ask_box=lambda: (called.append(True), "fallback.wodbuster.com")[1],
        )
    assert called == []
    assert platform.redirect_target not in str(exc.value)


def test_login_detected_reserved_box_is_rejected_by_shared_helper(platform):
    platform.roadtobox_box = "www"
    with pytest.raises(UnexpectedResponse):
        platform_login.login(
            None, EMAIL, PASSWORD, True,
            today=DAY, endpoints=platform.login_endpoints(),
        )
    assert platform.used_boxes == []


# --- Terminal fallback ask_box ---


class _ScriptedTerminal:
    def __init__(self, answers):
        self.interactive = True
        self._answers = list(answers)
        self.prompts: list[str] = []

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if not self._answers:
            raise ConfigError("eof")
        answer = self._answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    ask_hidden = ask


def test_ask_box_reprompts_on_empty_invalid_and_reserved():
    term = _ScriptedTerminal(["", "bad.example", "www.wodbuster.com", "my.wodbuster.com", "good.wodbuster.com"])
    assert ask_box(term) == "good.wodbuster.com"
    assert len(term.prompts) == 5


def test_ask_box_eof_raises_box_not_found():
    term = _ScriptedTerminal([])
    with pytest.raises(BoxNotFound):
        ask_box(term)


# --- CLI integration ---


def test_cli_non_interactive_without_box_auto_detects(tmp_path, platform):
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "WODBUSTER_BOX": "   ",  # whitespace counts as unset
        "WODBUSTER_EMAIL": EMAIL,
        "WODBUSTER_PASSWORD": PASSWORD,
    }
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["auth", "login"], env, out, err, io.StringIO(""), real_now,
                    endpoints=platform.login_endpoints())
    body = one_json(out.getvalue())
    assert code == 0 and err.getvalue() == ""
    assert set(body) == {"logged_in", "expires", "days_left"} and body["logged_in"] is True
    assert platform.used_boxes == ["stubbox.wodbuster.com"]
    assert "stubbox" not in out.getvalue() + err.getvalue()


def test_cli_non_interactive_box_not_found_exits_3_and_keeps_old_session(tmp_path, platform):
    platform.roadtobox_mode = RoadToBoxMode.CHOOSER_200
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "WODBUSTER_EMAIL": EMAIL,
        "WODBUSTER_PASSWORD": PASSWORD,
    }
    path = store.session_path(env)
    store.save(path, store.SavedSession(Session("https://old.wodbuster.com", "b" * 40, "a" * 32), None))
    before = path.read_bytes()

    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["auth", "login"], env, out, err, io.StringIO(""), real_now,
                    endpoints=platform.login_endpoints())
    assert code == 3 and out.getvalue() == ""
    assert error_of(err.getvalue())["code"] == "box_not_found"
    assert path.read_bytes() == before


def test_cli_interactive_fallback_reprompts_and_succeeds(tmp_path, platform):
    platform.roadtobox_mode = RoadToBoxMode.CHOOSER_200
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    stdin = TtyIO(f"{EMAIL}\n{PASSWORD}\n\n\nwww.wodbuster.com\nfallback.wodbuster.com\n")
    out, err = io.StringIO(), TtyIO()
    code = cli.main(["auth", "login"], env, out, err, stdin, real_now,
                    endpoints=platform.login_endpoints())
    assert code == 0 and one_json(out.getvalue())["logged_in"] is True
    assert platform.used_boxes == ["fallback.wodbuster.com"]
    assert len(platform.login_posts) == 2


def test_cli_interactive_fallback_eof_exits_3_box_not_found(tmp_path, platform):
    platform.roadtobox_mode = RoadToBoxMode.CHOOSER_200
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    stdin = TtyIO(f"{EMAIL}\n{PASSWORD}\n\n")
    out, err = io.StringIO(), TtyIO()
    code = cli.main(["auth", "login"], env, out, err, stdin, real_now,
                    endpoints=platform.login_endpoints())
    assert code == 3 and out.getvalue() == ""
    err_text = err.getvalue()
    assert error_of(err_text[err_text.index("{"):])["code"] == "box_not_found"


def test_cli_interactive_fallback_ctrl_c_exits_4_and_keeps_old_session(tmp_path, platform):
    platform.roadtobox_mode = RoadToBoxMode.CHOOSER_200
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "WODBUSTER_EMAIL": EMAIL,
        "WODBUSTER_PASSWORD": PASSWORD,
    }
    path = store.session_path(env)
    store.save(path, store.SavedSession(Session("https://old.wodbuster.com", "b" * 40, "a" * 32), None))
    before = path.read_bytes()

    term = _ScriptedTerminal([KeyboardInterrupt()])
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(["auth", "login"], env, out, err, io.StringIO(""), real_now,
                    terminal=term, endpoints=platform.login_endpoints())
    assert code == 4 and out.getvalue() == ""
    assert error_of(err.getvalue())["code"] == "interrupted"
    assert path.read_bytes() == before


# --- Web login with optional box ---


def test_web_blank_box_auto_detects(tmp_path, platform):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    out = io.StringIO()
    url_ready = threading.Event()
    url_holder: list[str] = []

    class _Err(io.StringIO):
        def write(self, s):
            res = super().write(s)
            for line in self.getvalue().splitlines():
                if line.startswith("http://127.0.0.1:"):
                    url_holder.append(line.strip())
                    url_ready.set()
            return res

    err = _Err()
    codes: list[int] = []
    t = threading.Thread(
        target=lambda: codes.append(cli.main(
            ["auth", "login", "--web"], env, out, err, io.StringIO(""), real_now,
            endpoints=platform.login_endpoints(), open_url=lambda _u: None, web_timeout=5.0,
        )),
        daemon=True,
    )
    t.start()
    assert url_ready.wait(timeout=5.0)
    url = url_holder[0]
    origin = f"http://127.0.0.1:{urlsplit(url).port}"

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        form = client.get(url)
        assert form.status_code == 200
        assert 'name="box"' in form.text
        assert 'name="box" value="" placeholder="mybox.wodbuster.com" required' not in form.text

        # Reserved box re-renders form without submitting
        bad = client.post(
            url,
            data={"box": "www.wodbuster.com", "email": EMAIL, "password": PASSWORD, "remember": "1"},
            headers={"Origin": origin},
        )
        assert bad.status_code == 200 and "Logged in" not in bad.text and platform.login_requests == []

        # Blank/whitespace box succeeds via auto-detection
        ok = client.post(
            url,
            data={"box": "   ", "email": EMAIL, "password": PASSWORD, "remember": "1"},
            headers={"Origin": origin},
        )
        assert ok.status_code == 200 and "Logged in" in ok.text

    t.join(timeout=5.0)
    assert codes == [0]
    assert platform.used_boxes == ["stubbox.wodbuster.com"]
    assert one_json(out.getvalue())["logged_in"] is True


def test_web_blank_box_not_found_shows_hint_and_exits_3(tmp_path, platform):
    platform.roadtobox_mode = RoadToBoxMode.CHOOSER_200
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    out = io.StringIO()
    url_ready = threading.Event()
    url_holder: list[str] = []

    class _Err(io.StringIO):
        def write(self, s):
            res = super().write(s)
            for line in self.getvalue().splitlines():
                if line.startswith("http://127.0.0.1:"):
                    url_holder.append(line.strip())
                    url_ready.set()
            return res

    err = _Err()
    codes: list[int] = []
    t = threading.Thread(
        target=lambda: codes.append(cli.main(
            ["auth", "login", "--web"], env, out, err, io.StringIO(""), real_now,
            endpoints=platform.login_endpoints(), open_url=lambda _u: None, web_timeout=5.0,
        )),
        daemon=True,
    )
    t.start()
    assert url_ready.wait(timeout=5.0)
    url = url_holder[0]
    origin = f"http://127.0.0.1:{urlsplit(url).port}"

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        resp = client.post(
            url,
            data={"box": "", "email": EMAIL, "password": PASSWORD, "remember": "1"},
            headers={"Origin": origin},
        )
        assert resp.status_code == 200
        assert "Login failed: box_not_found" in resp.text
        assert "enter your box host" in resp.text

    t.join(timeout=5.0)
    assert codes == [3] and out.getvalue() == ""
    lines = err.getvalue().strip().splitlines()
    assert error_of(lines[-1] + "\n")["code"] == "box_not_found"
