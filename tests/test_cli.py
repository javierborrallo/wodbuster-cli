import io
import json
from datetime import UTC, date, datetime, time, timedelta

import pytest

from stub_server import LOAD, Failure
from wodbuster_cli import cli, store
from wodbuster_cli.errors import (
    Blocked, ConfigError, LoginRejected, SessionExpired, UnexpectedResponse, Unreachable,
)
from wodbuster_cli.models import Action, Outcome, Result
from wodbuster_cli.service import BookingService
from wodbuster_cli.session import Session

DAY = date(2026, 11, 25)
AT = time(17, 30)
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
CLASS_KEYS = {"date", "weekday", "time", "activity", "capacity", "booked", "full", "state"}
BOOKED, FREE = "Borrable", "Inscribible"


def env_of(platform, **extra):
    s = platform.session
    return {"WODBUSTER_BASE_URL": s.base_url, "WODBUSTER_WBAUTH": s.auth,
            "WODBUSTER_IDU": s.idu, **extra}


def run(argv, env, now=NOW, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, env, out, err, io.StringIO(stdin), lambda: now)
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
                    "state": FREE}
    assert "Test User" not in out


def test_list_empty_day(platform):
    code, out, _ = run(["list", "2026-11-25"], env_of(platform))
    assert code == 0 and one_json(out)["classes"] == []


def test_non_ascii_not_escaped(platform):
    platform.add_class(DAY, AT, "Niños")
    _, out, _ = run(["list", "2026-11-25"], env_of(platform))
    assert "Niños" in out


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
    assert set(body) == {"outcome", "action", "message", "class", "alternatives"}
    assert body["class"] is None and len(body["alternatives"]) == 2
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
    assert code == 1 and one_json(out)["outcome"] == "needs_consent"
    assert platform.write_count == 0
    code, out, _ = run([*argv, "--accept-losing-spot"], env)
    assert code == 0 and one_json(out)["outcome"] == "done"
    assert platform.write_count == 1


@pytest.mark.parametrize("error, code", [(Blocked, 4), (Unreachable, 4), (UnexpectedResponse, 4),
                                          (SessionExpired, 3), (ConfigError, 3), (LoginRejected, 3)])
def test_error_exit(platform, monkeypatch, error, code):
    def boom(self, *a, **k):
        raise error("text")

    monkeypatch.setattr(BookingService, "list_classes", boom)
    got, out, err = run(["list", "2026-11-25"], env_of(platform))
    assert got == code and out == ""
    assert error_of(err) == {"code": error.code, "message": "text"}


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

    monkeypatch.setattr(BookingService, "list_classes", boom)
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
    for word in ("0", "1", "2", "3", "4", "5", "--accept-losing-spot", "ask", "auth login --web",
                 "Inscribible", "Borrable", "Avisable", "Finalizada", "unknown"):
        assert word in out
    code, out, err = run(["book", "--help"], {})
    assert code == 0 and err == "" and "ACTIVITY" in out


def test_unrecognized_value_not_echoed(platform):
    code, out, err = run(["list", "2026-11-25", "--password", "TOPSECRET"], env_of(platform))
    assert code == 2 and out == "" and "TOPSECRET" not in err
