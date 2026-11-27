import getpass
import io
import json
import os
import stat
import threading
from datetime import UTC, date, datetime, time, timedelta
from urllib.parse import urlsplit

import httpx
import pytest

from stub_server import LOAD, Failure, LoginMode
from wodbuster_cli import cli, store
from wodbuster_cli import login as platform_login
from wodbuster_cli.login import EMAIL_FIELD, PASSWORD_FIELD
from wodbuster_cli.errors import (
    Blocked, ConfigError, LoginRejected, SessionExpired, UnexpectedResponse, Unreachable,
)
from wodbuster_cli.models import Action, Outcome, Result
from wodbuster_cli.service import BookingService
from wodbuster_cli.session import Session

DAY = date(2026, 11, 25)
AT = time(17, 30)
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CLASS_KEYS = {"date", "weekday", "time", "activity", "capacity", "booked", "full", "state", "waiting"}
BOOKED, FREE = "Borrable", "Inscribible"


class TtyIO(io.StringIO):
    def isatty(self):
        return True


def env_of(platform, **extra):
    s = platform.session
    return {"WODBUSTER_BASE_URL": s.base_url, "WODBUSTER_WBAUTH": s.auth,
            "WODBUSTER_IDU": s.idu, **extra}


def run(argv, env, now=NOW, stdin="", **extra):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, env, out, err, io.StringIO(stdin), lambda: now, **extra)
    return code, out.getvalue(), err.getvalue()


def one_json(text):
    assert text.endswith("\n") and text.count("\n") == 1
    return json.loads(text)


def error_of(text):
    body = one_json(text)
    assert set(body) == {"error"}
    assert set(body["error"]) >= {"code", "message"}
    return body["error"]


def test_list(platform):
    platform.add_class(DAY, AT, "CrossFit", capacity=8, booked=3)
    code, out, err = run(["list", "2026-11-25"], env_of(platform))
    body = one_json(out)
    assert code == 0 and err == ""
    assert body["today"] == "2026-11-25" and body["date"] == "2026-11-25"
    assert len(body["classes"]) == 1
    item = body["classes"][0]
    assert set(item) == CLASS_KEYS
    assert item == {"date": "2026-11-25", "weekday": "Wednesday", "time": "17:30",
                    "activity": "CrossFit", "capacity": 8, "booked": 3, "full": False,
                    "state": FREE, "waiting": False}
    assert "Test User" not in out


def test_list_empty_day(platform):
    code, out, _ = run(["list", "2026-11-25"], env_of(platform))
    assert code == 0 and one_json(out)["classes"] == []


def test_non_ascii_escaped(platform):
    platform.add_class(DAY, AT, "Ni\u00f1os")
    _, out, _ = run(["list", "2026-11-25"], env_of(platform))
    assert out.isascii()
    assert one_json(out)["classes"][0]["activity"] == "Ni\u00f1os"


def test_today_zone(platform):
    late = datetime(2026, 11, 25, 23, 30, tzinfo=UTC)
    _, out, _ = run(["list", "2026-11-25"], env_of(platform), now=late)
    assert one_json(out)["today"] == "2026-11-26"
    _, out, _ = run(["list", "2026-11-25"], env_of(platform, WODBUSTER_TZ="UTC"), now=late)
    assert one_json(out)["today"] == "2026-11-25"


def test_empty_zone_counts_as_unset(platform):
    late = datetime(2026, 11, 25, 23, 30, tzinfo=UTC)
    _, out, _ = run(["list", "2026-11-25"], env_of(platform, WODBUSTER_TZ=""), now=late)
    assert one_json(out)["today"] == "2026-11-26"


@pytest.mark.parametrize("zone", ["Nowhere/City", "../etc/passwd", "America", "/etc/passwd", "a\x00b"])
def test_bad_zone(platform, zone):
    code, out, err = run(["list", "2026-11-25"], env_of(platform, WODBUSTER_TZ=zone))
    assert code == 3 and out == ""
    assert error_of(err)["code"] == "config_error"
    assert platform.requests == []


@pytest.mark.parametrize("outcome", list(Outcome))
def test_exit_code(platform, monkeypatch, outcome):
    result = Result(outcome, Action.BOOK, message="text")
    monkeypatch.setattr(BookingService, "book", lambda self, *a, **k: result)
    code, out, err = run(["book", "2026-11-25", "Wednesday", "17:30", "X"], env_of(platform))
    expected = {Outcome.DONE: 0, Outcome.UNKNOWN: 5}.get(outcome, 1)
    body = one_json(out)
    assert code == expected and err == ""
    assert body["outcome"] == outcome.value and body["action"] == "book"


def test_result_shape(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.add_class(DAY, AT, "CrossFit")
    code, out, _ = run(["book", "2026-11-25", "Wednesday", "17:30", "crossfit"], env_of(platform))
    body = one_json(out)
    assert code == 1 and body["outcome"] == "ambiguous"
    assert set(body) == {"outcome", "action", "message", "class", "alternatives", "opens_at", "opens_in_seconds"}
    assert body["class"] is None and len(body["alternatives"]) == 2
    assert body["opens_at"] is None and body["opens_in_seconds"] is None
    assert all(set(c) == CLASS_KEYS for c in body["alternatives"])


def test_book_and_cancel(platform):
    cid = platform.add_class(DAY, AT, "CrossFit")
    env = env_of(platform)
    code, out, _ = run(["book", "2026-11-25", "wednesday", "17:30", "CrossFit"], env)
    body = one_json(out)
    assert code == 0 and body["outcome"] == "done" and body["class"]["state"] == BOOKED
    assert platform.state_of(cid) == BOOKED
    code, out, _ = run(["cancel", "2026-11-25", "Wednesday", "17:30", "CrossFit"], env)
    body = one_json(out)
    assert code == 0 and body["outcome"] == "done" and body["action"] == "cancel"
    assert platform.write_count == 2


def test_bad_weekday_is_date_mismatch(platform):
    platform.add_class(DAY, AT, "CrossFit")
    code, out, _ = run(["book", "2026-11-25", "Funday", "17:30", "CrossFit"], env_of(platform))
    assert code == 1 and one_json(out)["outcome"] == "date_mismatch"
    assert platform.requests == []


def test_cancel_full(platform):
    cid = platform.add_class(DAY, time(9, 0), "Full", capacity=1, booked=0, state=BOOKED)
    platform.fill(cid)
    env = env_of(platform)
    argv = ["cancel", "2026-11-25", "Wednesday", "09:00", "Full"]
    code, out, _ = run(argv, env)
    assert code == 0 and one_json(out)["outcome"] == "done"
    assert platform.write_count == 1


@pytest.mark.parametrize("error, code", [(Blocked, 4), (Unreachable, 4), (UnexpectedResponse, 4),
                                          (SessionExpired, 3), (ConfigError, 3), (LoginRejected, 3)])
def test_error_exit(platform, monkeypatch, error, code):
    def boom(self, *a, **k):
        raise error("text")

    monkeypatch.setattr(BookingService, "list_day", boom)
    got, out, err = run(["list", "2026-11-25"], env_of(platform))
    assert got == code and out == ""
    expected = {"code": error.code, "message": "text"}
    if error is LoginRejected:
        expected["attempts_left"] = None
    assert error_of(err) == expected


@pytest.mark.parametrize("failure, code, name", [(Failure.EXPIRED, 3, "session_expired"),
                                                  (Failure.CHALLENGE, 4, "blocked")])
def test_book_first_read_keeps_exit_code(platform, failure, code, name):
    platform.add_class(DAY, AT, "CrossFit")
    platform.fail_next(LOAD, failure)
    got, out, err = run(["book", "2026-11-25", "Wednesday", "17:30", "CrossFit"], env_of(platform))
    assert got == code and out == ""
    assert error_of(err)["code"] == name
    assert platform.write_count == 0


@pytest.mark.parametrize("argv", [
    [], ["list"], ["list", "tomorrow"], ["list", "20261125"], ["list", "2026-02-30"],
    ["list", "2026-11-25", "extra"], ["nothing"], ["list", "2026-11-2٥"],
    ["book", "2026-11-25", "Wednesday", "9", "X"],
    ["book", "2026-11-25", "Wednesday", "17:30:00", "X"],
    ["book", "2026-11-25", "Wednesday", "25:00", "X"],
    ["book", "2026-11-25", "Wednesday", "17:61", "X"],
    ["book", "2026-11-25", "Wednesday", "17:30"],
    ["book", "2026-11-25", "Wednesday", "17:30", "X", "--accept-losing-spot"],
    ["cancel", "2026-11-25", "Wednesday", "17:30", "X", "--accept-losing-spot"],
    ["auth"], ["auth", "status", "--bad"], ["cancel", "--accept", "2026-11-25"],
])
def test_usage(platform, argv):
    code, out, err = run(argv, env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert platform.requests == []


def test_abbreviation_refused(platform):
    argv = ["cancel", "2026-11-25", "Wednesday", "17:30", "X", "--accept"]
    code, _, err = run(argv, env_of(platform))
    assert code == 2 and error_of(err)["code"] == "usage_error"


@pytest.mark.parametrize("raised", [KeyboardInterrupt, RuntimeError("SECRET")])
@pytest.mark.parametrize("command", ["book", "cancel"])
def test_interrupted_write(platform, monkeypatch, raised, command):
    def boom(self, *a, **k):
        raise raised

    monkeypatch.setattr(BookingService, command, boom)
    code, out, err = run([command, "2026-11-25", "Wednesday", "17:30", "X"], env_of(platform))
    assert code == 5 and out == ""
    assert error_of(err)["code"] == "unknown"
    assert "SECRET" not in out + err


@pytest.mark.parametrize("raised", [KeyboardInterrupt, RuntimeError("SECRET")])
def test_interrupted_list(platform, monkeypatch, raised):
    def boom(self, *a, **k):
        raise raised

    monkeypatch.setattr(BookingService, "list_day", boom)
    code, out, err = run(["list", "2026-11-25"], env_of(platform))
    assert code == 4 and out == ""
    assert error_of(err)["code"] == ("interrupted" if raised is KeyboardInterrupt else "internal_error")
    assert "SECRET" not in out + err


def file_env(tmp_path, expires):
    env = {"XDG_CONFIG_HOME": str(tmp_path)}
    path = store.session_path(env)
    store.save(path, store.SavedSession(Session("https://demo.wodbuster.com", "b" * 40, "a" * 32), expires))
    return env


def test_status_file(tmp_path, platform):
    expires = NOW + timedelta(days=44, hours=23)
    code, out, err = run(["auth", "status"], file_env(tmp_path, expires))
    assert code == 0 and err == ""
    assert one_json(out) == {"logged_in": True, "source": "file",
                             "expires": expires.isoformat(), "days_left": 44}
    assert platform.requests == []


def test_status_environment(platform):
    code, out, _ = run(["auth", "status"], env_of(platform))
    assert code == 0
    assert one_json(out) == {"logged_in": True, "source": "environment",
                             "expires": None, "days_left": None}
    assert platform.requests == []


def test_status_none(tmp_path):
    code, out, err = run(["auth", "status"], {"XDG_CONFIG_HOME": str(tmp_path)})
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"


def test_status_expired(tmp_path):
    env = file_env(tmp_path, NOW - timedelta(seconds=1))
    code, out, err = run(["auth", "status"], env)
    assert code == 3 and out == "" and error_of(err)["code"] == "session_expired"


def test_help():
    code, out, err = run(["--help"], {})
    assert code == 0 and err == ""
    assert not out.lstrip().startswith("{")
    for word in ("0", "1", "2", "3", "4", "5", "ask", "auth login --web",
                 "Inscribible", "Borrable", "Avisable", "Finalizada", "unknown",
                 "background", "URL", "10-minute"):
        assert word in out
    code, out, err = run(["book", "--help"], {})
    assert code == 0 and err == "" and "ACTIVITY" in out


def test_unrecognized_value_not_echoed(platform):
    code, out, err = run(["list", "2026-11-25", "--password", "TOPSECRET"], env_of(platform))
    assert code == 2 and out == "" and "TOPSECRET" not in err


@pytest.mark.parametrize("argv", [["TOPSECRET"], ["auth", "TOPSECRET"]])
def test_invalid_choice_not_echoed(argv):
    code, out, err = run(argv, {})
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert "TOPSECRET" not in err


@pytest.mark.parametrize("argv", [
    ["auth", "login", "--web=TOPSECRET"], ["auth", "login", "--no-remember=TOPSECRET"],
    ["cancel", "--accept-losing-spot=TOPSECRET"], ["--help=TOPSECRET"],
    ["auth", "login", "--help=TOPSECRET"], ["auth", "login", "--web=TOPSECRET invalid choice"],
    ["TOPSECRET ignored explicit argument"],
])
def test_flag_value_not_echoed(argv):
    code, out, err = run(argv, {})
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert "TOPSECRET" not in err


@pytest.mark.parametrize("argv", [
    [], ["list"], ["book"], ["cancel"], ["auth"], ["auth", "login"], ["auth", "status"]])
def test_help_is_ascii(argv):
    code, out, _ = run([*argv, "--help"], {})
    assert code == 0 and out.isascii()


# Terminal login

EMAIL = "member@example.test"
PASSWORD = "test-password"
BOX = "demo.wodbuster.com"
LOGIN_MODES = [mode for mode in LoginMode if mode not in (
    LoginMode.OK, LoginMode.NO_REMEMBER_PAGE, LoginMode.REPEATED_IDU, LoginMode.SESSION_COOKIE)]


def login_env(tmp_path, **extra):
    return {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "WODBUSTER_BOX": BOX,
            "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD, **extra}


def real_now():
    return datetime.now(UTC)


class BrokenOut(io.StringIO):
    def write(self, text):
        raise BrokenPipeError("no reader")


class FullOut(io.StringIO):
    def flush(self):
        raise OSError(28, "full")


def closed_out():
    out = io.StringIO()
    out.close()
    return out


OUTS = {"none": lambda: None, "broken": BrokenOut, "full": FullOut, "closed": closed_out}


@pytest.mark.parametrize("make_out", OUTS.values(), ids=OUTS.keys())
def test_auth_login_saved_without_stdout_exits_0(tmp_path, platform, make_out):
    env, err = login_env(tmp_path), io.StringIO()
    code = cli.main(["auth", "login"], env, make_out(), err, io.StringIO(""), real_now,
                    endpoints=platform.login_endpoints())
    assert (code, err.getvalue()) == (0, "")
    assert store.read(store.session_path(env)).session.auth


def test_auth_login_not_saved_without_stdout_is_an_error(tmp_path, platform):
    platform.login_mode = LoginMode.REJECT
    env, err = login_env(tmp_path), io.StringIO()
    code = cli.main(["auth", "login"], env, None, err, io.StringIO(""), real_now,
                    endpoints=platform.login_endpoints())
    assert code == 3 and not store.session_path(env).exists()


def test_auth_login(tmp_path, platform):
    env = login_env(tmp_path)
    code, out, err = run(["auth", "login"], env, now=real_now(), endpoints=platform.login_endpoints())
    body = one_json(out)
    assert code == 0 and err == ""
    assert set(body) == {"logged_in", "expires", "days_left"} and body["logged_in"] is True
    assert body["days_left"] in (44, 45) and body["expires"] is not None
    path = store.session_path(env)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    for secret in (EMAIL, PASSWORD, platform.session.auth, platform.session.idu):
        assert secret not in out + err
    platform.add_class(DAY, AT, "CrossFit")
    code, out, _ = run(["list", "2026-11-25"], {"XDG_CONFIG_HOME": env["XDG_CONFIG_HOME"]}, now=real_now())
    assert code == 0 and len(one_json(out)["classes"]) == 1


def test_auth_login_no_remember(tmp_path, platform):
    code, _, _ = run(["auth", "login", "--no-remember"], login_env(tmp_path), now=real_now(),
                     endpoints=platform.login_endpoints())
    assert code == 0
    assert platform.login_posts[1]["ctl00$ctl00$body$body$CtlConfiar$dispositivo"] == "CtlNoSeguro"


def test_auth_login_files_win(tmp_path, platform):
    email_file, password_file = tmp_path / "e", tmp_path / "p"
    email_file.write_text("file@example.test\n")
    password_file.write_text(" file pw \r\n")
    argv = ["auth", "login", "--email-file", str(email_file), "--password-file", str(password_file),
            "--box", "Other.wodbuster.com"]
    code, _, _ = run(argv, login_env(tmp_path), now=real_now(), endpoints=platform.login_endpoints())
    assert code == 0
    assert platform.login_posts[0][EMAIL_FIELD] == "file@example.test"
    assert platform.login_posts[0][PASSWORD_FIELD] == " file pw "


def test_auth_login_rejected(tmp_path, platform):
    platform.login_mode = LoginMode.REJECT
    code, out, err = run(["auth", "login"], login_env(tmp_path), now=real_now(),
                         endpoints=platform.login_endpoints())
    error = error_of(err)
    assert code == 3 and out == ""
    assert error["code"] == "login_rejected" and error["attempts_left"] == 4
    assert "ask the person" in error["message"]
    assert len(platform.login_posts) == 1
    assert PASSWORD not in err


@pytest.mark.parametrize("left", [0, None])
def test_auth_login_rejected_count(tmp_path, platform, monkeypatch, left):
    def boom(*a, **k):
        raise LoginRejected("login rejected; ask the person before trying again", attempts_left=left)

    monkeypatch.setattr(platform_login, "login", boom)
    code, _, err = run(["auth", "login"], login_env(tmp_path), endpoints=platform.login_endpoints())
    error = error_of(err)
    assert code == 3 and "attempts_left" in error and error["attempts_left"] == left


@pytest.mark.parametrize("mode", LOGIN_MODES)
def test_auth_login_keeps_old_session(tmp_path, platform, mode):
    env = login_env(tmp_path)
    path = store.session_path(env)
    store.save(path, store.SavedSession(Session("https://demo.wodbuster.com", "b" * 40, "a" * 32), None))
    before = path.read_bytes()
    platform.login_mode = mode
    code, out, err = run(["auth", "login"], env, now=real_now(), endpoints=platform.login_endpoints())
    assert code in (3, 4) and out == ""
    assert path.read_bytes() == before
    assert PASSWORD not in err


def test_auth_login_prompts(tmp_path, platform, monkeypatch):
    def stray(*a, **k):
        raise AssertionError("stray terminal read")

    monkeypatch.setattr("builtins.input", stray)
    monkeypatch.setattr(getpass, "getpass", stray)
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    stdin = TtyIO(f"{EMAIL}\n{PASSWORD}\n\n")
    out, err = io.StringIO(), TtyIO()
    code = cli.main(["auth", "login"], env, out, err, stdin, real_now,
                    endpoints=platform.login_endpoints())
    assert code == 0 and one_json(out.getvalue())["logged_in"] is True
    prompts = err.getvalue()
    for word in ("Email", "Password", "Remember"):
        assert word in prompts
    assert "Box" not in prompts
    assert PASSWORD not in prompts and PASSWORD not in out.getvalue()
    assert stdin.read() == ""
    assert platform.login_posts[0][PASSWORD_FIELD] == PASSWORD
    assert platform.login_posts[1]["ctl00$ctl00$body$body$CtlConfiar$dispositivo"] == "CtlSeguro"
    assert platform.used_boxes == ["stubbox.wodbuster.com"]


def test_auth_login_not_interactive(tmp_path, platform):
    code, out, err = run(["auth", "login"], {"XDG_CONFIG_HOME": str(tmp_path / "cfg")},
                         endpoints=platform.login_endpoints())
    error = error_of(err)
    assert code == 2 and out == "" and error["code"] == "usage_error"
    assert "--web" in error["message"]
    assert platform.login_requests == []


class NoTerminal:
    interactive = True

    def ask(self, prompt):
        raise AssertionError("prompted")

    ask_hidden = ask


def test_auth_login_zone_checked_before_prompt(tmp_path, platform):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "WODBUSTER_TZ": "Nowhere/City"}
    code, out, err = run(["auth", "login"], env, terminal=NoTerminal(), endpoints=platform.login_endpoints())
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert platform.login_requests == []


@pytest.mark.parametrize("env", [
    {}, {"HOME": "relative"}, {"XDG_CONFIG_HOME": "relative"}, {"HOME": "", "XDG_CONFIG_HOME": ""},
])
def test_auth_login_unusable_session_path(platform, env):
    env = {**env, "WODBUSTER_BOX": BOX, "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
    code, out, err = run(["auth", "login"], env, terminal=NoTerminal(), endpoints=platform.login_endpoints())
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert platform.login_requests == []


@pytest.mark.parametrize("which", ["--email-file", "--password-file"])
def test_auth_login_empty_file_sends_nothing(tmp_path, platform, which):
    empty = tmp_path / "empty"
    empty.write_text("")
    code, out, err = run(["auth", "login", which, str(empty)], login_env(tmp_path),
                         endpoints=platform.login_endpoints())
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert platform.login_requests == []


def test_auth_login_bad_box_sends_nothing(tmp_path, platform):
    code, out, err = run(["auth", "login", "--box", "demo.example.test"], login_env(tmp_path),
                         endpoints=platform.login_endpoints())
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert platform.login_requests == []


@pytest.mark.parametrize("argv", [
    ["auth", "login", "--password", "x"], ["auth", "login", "--email", "x"],
    ["auth", "login", "--password=x"], ["auth", "login", "--pass", "x"],
])
def test_no_password_option(platform, argv):
    code, out, err = run(argv, {}, endpoints=platform.login_endpoints())
    assert code == 2 and out == "" and error_of(err)["code"] == "usage_error"
    assert platform.login_requests == []


def test_auth_login_unwritable_directory_sends_nothing(tmp_path, platform):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    cfg.chmod(0o500)
    try:
        env = {"XDG_CONFIG_HOME": str(cfg), "WODBUSTER_BOX": BOX,
               "WODBUSTER_EMAIL": EMAIL, "WODBUSTER_PASSWORD": PASSWORD}
        code, out, err = run(["auth", "login"], env, terminal=NoTerminal(),
                             endpoints=platform.login_endpoints())
        assert code == 3 and out == ""
        assert error_of(err)["code"] == "config_error"
        assert platform.login_requests == []
    finally:
        cfg.chmod(0o700)


def test_auth_login_collects_before_session_path(platform):
    code, out, err = run(["auth", "login"], {}, endpoints=platform.login_endpoints())
    assert code == 2 and out == "" and error_of(err)["code"] == "usage_error"
    assert platform.login_requests == []


def test_auth_login_collects_before_prepare(tmp_path, platform):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    code, _, _ = run(["auth", "login"], env, endpoints=platform.login_endpoints())
    assert code == 2
    assert not (tmp_path / "cfg").exists()


@pytest.mark.parametrize("argv", [["auth", "login"], ["auth", "login", "--web"]])
def test_auth_login_zone_checked_first(platform, argv):
    opened: list[str] = []
    code, _, err = run(argv, {"WODBUSTER_TZ": "Nowhere/City"}, endpoints=platform.login_endpoints(),
                       open_url=opened.append)
    assert code == 3 and "WODBUSTER_TZ" in error_of(err)["message"]
    assert opened == [] and platform.login_requests == []


# Web login


class _BrokenErr(io.StringIO):
    def write(self, s):
        raise BrokenPipeError


@pytest.mark.parametrize("err", [None, _BrokenErr()])
def test_web_without_stderr(tmp_path, platform, err):
    opened: list[str] = []
    code = cli.main(["auth", "login", "--web"], {"XDG_CONFIG_HOME": str(tmp_path / "cfg")},
                    io.StringIO(), err, io.StringIO(""), real_now,
                    endpoints=platform.login_endpoints(), open_url=opened.append, web_timeout=0.1)
    assert code == 3 and len(opened) == 1


class _WatchingErr(io.StringIO):
    def __init__(self):
        super().__init__()
        self.url_ready = threading.Event()
        self.url: str | None = None

    def write(self, s):
        res = super().write(s)
        for line in self.getvalue().splitlines():
            if line.startswith("http://127.0.0.1:"):
                self.url = line.strip()
                self.url_ready.set()
        return res


def _run_web_cli(argv, env, platform, *, now=real_now, web_timeout=5.0, make_out=io.StringIO):
    out = make_out()
    err = _WatchingErr()
    opened: list[str] = []
    result: list[int] = []

    def target():
        code = cli.main(
            argv,
            env,
            out,
            err,
            io.StringIO(""),
            now,
            endpoints=platform.login_endpoints(),
            open_url=opened.append,
            web_timeout=web_timeout,
        )
        result.append(code)

    thread = threading.Thread(target=target, daemon=True)
    thread.start()
    return thread, err, out, opened, result


def test_web_login(tmp_path, platform):
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    thread, err, out, opened, result = _run_web_cli(["auth", "login", "--web"], env, platform)
    assert err.url_ready.wait(timeout=5.0)
    url = err.url
    assert url is not None
    parts = urlsplit(url)
    origin = f"http://127.0.0.1:{parts.port}"

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        assert client.get(url).status_code == 200
        page = client.post(
            url,
            data={"box": BOX, "email": EMAIL, "password": PASSWORD, "remember": "1"},
            headers={"Origin": origin},
        )
        assert page.status_code == 200
        assert "Logged in" in page.text
        # Session is saved before the result page says "Logged in".
        path = store.session_path(env)
        assert path.exists()
        assert stat.S_IMODE(path.stat().st_mode) == 0o600

    thread.join(timeout=5.0)
    assert result == [0]
    assert opened == [url]
    body = one_json(out.getvalue())
    assert set(body) == {"logged_in", "expires", "days_left"} and body["logged_in"] is True
    assert err.getvalue().strip() == url
    for secret in (EMAIL, PASSWORD, platform.session.auth, platform.session.idu):
        assert secret not in out.getvalue() + err.getvalue()


@pytest.mark.parametrize(
    "option_args",
    [
        ["--email-file", "e"],
        ["--password-file", "p"],
        ["--box", BOX],
        ["--no-remember"],
    ],
)
def test_web_refuses_options(tmp_path, platform, option_args):
    opened: list[str] = []
    code, out, err = run(
        ["auth", "login", "--web", *option_args],
        {"XDG_CONFIG_HOME": str(tmp_path / "cfg")},
        endpoints=platform.login_endpoints(),
        open_url=opened.append,
    )
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert opened == []
    assert platform.login_requests == []


def test_web_ignores_environment_credentials(tmp_path, platform):
    env = {
        "XDG_CONFIG_HOME": str(tmp_path / "cfg"),
        "WODBUSTER_BOX": "invalid.example.test",
        "WODBUSTER_EMAIL": "env@example.test",
        "WODBUSTER_PASSWORD": "env-password",
    }
    thread, err, out, opened, result = _run_web_cli(["auth", "login", "--web"], env, platform)
    assert err.url_ready.wait(timeout=5.0)
    url = err.url
    origin = f"http://127.0.0.1:{urlsplit(url).port}"

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        page = client.post(
            url,
            data={"box": BOX, "email": EMAIL, "password": PASSWORD, "remember": "1"},
            headers={"Origin": origin},
        )
        assert "Logged in" in page.text

    thread.join(timeout=5.0)
    assert result == [0]
    assert platform.login_posts[0][EMAIL_FIELD] == EMAIL
    assert platform.login_posts[0][PASSWORD_FIELD] == PASSWORD
    assert opened == [url]


def test_web_timeout_exit_3(tmp_path, platform):
    code, out, err = run(
        ["auth", "login", "--web"],
        {"XDG_CONFIG_HOME": str(tmp_path / "cfg")},
        endpoints=platform.login_endpoints(),
        open_url=lambda _u: None,
        web_timeout=0.1,
    )
    assert code == 3 and out == ""
    lines = err.strip().splitlines()
    assert lines[0].startswith("http://127.0.0.1:")
    assert error_of(lines[1] + "\n")["code"] == "login_timeout"


def test_web_rejected_exit_3(tmp_path, platform):
    platform.login_mode = LoginMode.REJECT
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    path = store.session_path(env)
    store.save(path, store.SavedSession(Session("https://demo.wodbuster.com", "b" * 40, "a" * 32), None))
    before = path.read_bytes()

    thread, err, out, _, result = _run_web_cli(["auth", "login", "--web"], env, platform)
    assert err.url_ready.wait(timeout=5.0)
    url = err.url
    origin = f"http://127.0.0.1:{urlsplit(url).port}"

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        page = client.post(
            url,
            data={"box": BOX, "email": EMAIL, "password": PASSWORD},
            headers={"Origin": origin},
        )
        assert "Login failed: login_rejected" in page.text
        assert "4" in page.text

    thread.join(timeout=5.0)
    assert result == [3]
    assert out.getvalue() == ""
    lines = err.getvalue().strip().splitlines()
    error = error_of(lines[1] + "\n")
    assert error["code"] == "login_rejected" and error["attempts_left"] == 4
    assert path.read_bytes() == before


@pytest.mark.parametrize("mode, expected", [(LoginMode.OK, 0), (LoginMode.REJECT, 3)])
@pytest.mark.parametrize("make_out", OUTS.values(), ids=OUTS.keys())
def test_web_login_without_stdout(tmp_path, platform, make_out, mode, expected):
    platform.login_mode = mode
    env = {"XDG_CONFIG_HOME": str(tmp_path / "cfg")}
    thread, err, _, _, result = _run_web_cli(["auth", "login", "--web"], env, platform, make_out=make_out)
    assert err.url_ready.wait(timeout=5.0)
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        client.post(err.url, data={"box": BOX, "email": EMAIL, "password": PASSWORD},
                    headers={"Origin": f"http://127.0.0.1:{urlsplit(err.url).port}"})
    thread.join(timeout=5.0)
    assert result == [expected]
    assert store.session_path(env).exists() is (expected == 0)


def test_web_prepare_and_zone_before_server(tmp_path, platform):
    opened: list[str] = []
    code, out, err = run(
        ["auth", "login", "--web"],
        {"XDG_CONFIG_HOME": str(tmp_path / "cfg"), "WODBUSTER_TZ": "Nowhere/City"},
        endpoints=platform.login_endpoints(),
        open_url=opened.append,
    )
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert opened == []

    if os.geteuid() != 0:
        cfg = tmp_path / "locked"
        cfg.mkdir()
        cfg.chmod(0o500)
        try:
            code, out, err = run(
                ["auth", "login", "--web"],
                {"XDG_CONFIG_HOME": str(cfg)},
                endpoints=platform.login_endpoints(),
                open_url=opened.append,
            )
            assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
            assert opened == []
        finally:
            cfg.chmod(0o700)


# Late cancel.

LATE_ARGV = ["cancel", "2026-11-25", "Wednesday", "17:30", "CrossFit"]


def test_cancel_late_exit_1(platform):
    platform.add_class(DAY, AT, "CrossFit", state=BOOKED, late=True)
    code, out, _ = run(LATE_ARGV, env_of(platform))
    assert code == 1 and one_json(out)["outcome"] == "late_cancel"


def test_cancel_late_flag_exit_0(platform):
    platform.add_class(DAY, AT, "CrossFit", state=BOOKED, late=True)
    code, out, _ = run([*LATE_ARGV, "--late"], env_of(platform))
    assert code == 0 and one_json(out)["outcome"] == "done"


@pytest.mark.parametrize("argv", [
    ["book", "2026-11-25", "Wednesday", "17:30", "CrossFit", "--late"],
    ["waitlist", "join", "2026-11-25", "Wednesday", "17:30", "CrossFit", "--late"],
])
def test_late_flag_only_on_cancel(platform, argv):
    code, out, err = run(argv, env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert platform.requests == []


def test_help_mentions_late():
    code, out, _ = run(["--help"], {})
    assert code == 0 and "late_cancel" in out and "--late" in out
