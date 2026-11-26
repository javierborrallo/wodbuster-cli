import json
from datetime import date, time

import pytest

from stub_server import JOIN, LEAVE, LOAD, Failure
from test_cli import env_of, one_json, run as run_cli
from wodbuster_cli.client import WodBusterClient
from wodbuster_cli.errors import UnexpectedResponse
from wodbuster_cli.models import Action, Outcome
from wodbuster_cli.service import BookingService

DAY = date(2026, 11, 25)
AT = time(17, 30)
O = Outcome
BOOKED, FREE, FULL_STATE, WAITING = "Borrable", "Inscribible", "Avisable", ""
JOIN_ARGS = ["waitlist", "join", "2026-11-25", "Wednesday", "17:30", "CrossFit"]
LEAVE_ARGS = ["waitlist", "leave", "2026-11-25", "Wednesday", "17:30", "CrossFit"]


def full_class(platform, **kw):
    return platform.add_class(DAY, AT, "CrossFit", capacity=2, booked=2, **kw)


def run(platform, action):
    with WodBusterClient(platform.session, timeout=5.0) as client:
        service = BookingService(client)
        method = {Action.JOIN: service.join, Action.LEAVE: service.leave,
                  Action.BOOK: service.book, Action.CANCEL: service.cancel}[action]
        return method(DAY, "Wednesday", AT, "crossfit")


def test_list_reads_waiting(platform):
    full_class(platform, waiting=True)
    full_class(platform)
    with WodBusterClient(platform.session) as client:
        waiting, other = client.load_day(DAY)
    assert (waiting.waiting, waiting.state) == (True, WAITING)
    assert (other.waiting, other.state) == (False, FULL_STATE)


@pytest.mark.parametrize("state", ["Borrable", "Avisable", "Inscribible", "Finalizada"])
def test_flag_without_empty_state_is_not_waiting(platform, monkeypatch, state):
    cid = platform.add_class(DAY, AT, "CrossFit", state=state)
    original = platform._value
    monkeypatch.setattr(platform, "_value", lambda item: {**original(item), "BorrableAviso": True})
    with WodBusterClient(platform.session) as client:
        assert client.load_day(DAY)[0].waiting is False
    if state == "Borrable":
        assert run(platform, Action.CANCEL).outcome is O.DONE
        assert platform.state_of(cid) == FREE


@pytest.mark.parametrize("value", [1, "true", None])
def test_waiting_must_be_bool(platform, monkeypatch, value):
    full_class(platform)
    original = platform._value
    monkeypatch.setattr(platform, "_value", lambda item: {**original(item), "BorrableAviso": value})
    with WodBusterClient(platform.session) as client, pytest.raises(UnexpectedResponse):
        client.load_day(DAY)


def test_missing_waiting_is_false(platform, monkeypatch):
    full_class(platform)
    original = platform._value
    monkeypatch.setattr(platform, "_value",
                        lambda item: {k: v for k, v in original(item).items() if k != "BorrableAviso"})
    with WodBusterClient(platform.session) as client:
        assert client.load_day(DAY)[0].waiting is False


@pytest.mark.parametrize("action, setup, outcome, writes, waiting, state", [
    (Action.JOIN, {"capacity": 2, "booked": 2}, O.DONE, 1, True, WAITING),
    (Action.JOIN, {"capacity": 2, "booked": 2, "waiting": True}, O.ALREADY_WAITING, 0, True, WAITING),
    (Action.JOIN, {}, O.NOT_FULL, 0, False, FREE),
    (Action.JOIN, {"state": BOOKED}, O.ALREADY_BOOKED, 0, False, BOOKED),
    (Action.JOIN, {"state": "Finalizada"}, O.FINISHED, 0, False, "Finalizada"),
    (Action.JOIN, {"state": "NoPuntuable"}, O.UNSUPPORTED_STATE, 0, False, "NoPuntuable"),
    (Action.LEAVE, {"capacity": 2, "booked": 2, "waiting": True}, O.DONE, 1, False, FULL_STATE),
    (Action.LEAVE, {"capacity": 2, "booked": 2}, O.NOT_WAITING, 0, False, FULL_STATE),
    (Action.LEAVE, {}, O.NOT_WAITING, 0, False, FREE),
    (Action.LEAVE, {"state": BOOKED}, O.NOT_WAITING, 0, False, BOOKED),
    (Action.LEAVE, {"state": "Finalizada"}, O.FINISHED, 0, False, "Finalizada"),
    (Action.BOOK, {"capacity": 2, "booked": 2, "waiting": True}, O.FULL, 0, True, WAITING),
    (Action.CANCEL, {"capacity": 2, "booked": 2, "waiting": True}, O.NOT_BOOKED, 0, True, WAITING),
])
def test_state_table(platform, action, setup, outcome, writes, waiting, state):
    cid = platform.add_class(DAY, AT, "CrossFit", **setup)
    result = run(platform, action)
    assert (result.outcome, platform.write_count) == (outcome, writes)
    assert (platform.waiting_of(cid), platform.state_of(cid)) == (waiting, state)
    assert result.action is action and result.gym_class.label in result.message


def test_waiting_messages_name_the_list(platform):
    full_class(platform, waiting=True)
    assert "waiting list" in run(platform, Action.BOOK).message
    assert "waitlist leave" in run(platform, Action.CANCEL).message


def test_join_sends_once_to_the_join_handler(platform):
    full_class(platform)
    run(platform, Action.JOIN)
    assert platform.requests == [LOAD, JOIN, LOAD]


def test_leave_sends_once_to_the_leave_handler(platform):
    full_class(platform, waiting=True)
    run(platform, Action.LEAVE)
    assert platform.requests == [LOAD, LEAVE, LOAD]


def test_join_that_gets_the_spot_is_done_and_says_so(platform):
    cid = full_class(platform)
    platform.after_write(lambda: platform.edit(cid, state=BOOKED))
    result = run(platform, Action.JOIN)
    assert result.outcome is O.DONE and result.gym_class.state == BOOKED
    assert "you are booked" in result.message


def test_leave_after_a_freed_spot_is_done(platform):
    cid = full_class(platform, waiting=True)
    platform.after_write(lambda: platform.edit(cid, state=FREE))
    assert run(platform, Action.LEAVE).outcome is O.DONE


@pytest.mark.parametrize("action, waiting", [(Action.JOIN, False), (Action.LEAVE, True)])
def test_unchanged_state_after_reply_is_unknown(platform, monkeypatch, action, waiting):
    full_class(platform, waiting=waiting)
    monkeypatch.setattr(platform, "_write", lambda *a: None)
    result = run(platform, action)
    assert result.outcome is O.UNKNOWN and platform.write_count == 1


@pytest.mark.parametrize("failure, outcome, reads", [
    (Failure.DROP_AFTER, O.DONE, 2), (Failure.HANG_AFTER, O.DONE, 2),
    (Failure.DROP_BEFORE, O.UNKNOWN, 2), (Failure.BAD_JSON, O.UNKNOWN, 1),
    (Failure.EXPIRED, O.UNKNOWN, 1), (Failure.CHALLENGE, O.UNKNOWN, 1),
])
def test_join_failures(platform, failure, outcome, reads):
    full_class(platform)
    platform.fail_next(JOIN, failure)
    with WodBusterClient(platform.session, timeout=0.3) as client:
        result = BookingService(client).join(DAY, "Wednesday", AT, "crossfit")
    assert result.outcome is outcome
    assert (platform.write_count, platform.requests.count(LOAD)) == (1, reads)


def test_reply_for_another_day_is_unknown(platform, monkeypatch):
    full_class(platform)
    original = platform._day
    calls = []

    def day(ticks):
        calls.append(ticks)
        body = original(ticks)
        return {**body, "ToDay": 0} if len(calls) == 2 else body

    monkeypatch.setattr(platform, "_day", day)
    assert run(platform, Action.JOIN).outcome is O.UNKNOWN


def test_cli_join_and_leave(platform):
    cid = full_class(platform)
    env = env_of(platform)
    code, out, _ = run_cli(JOIN_ARGS, env)
    body = one_json(out)
    assert code == 0 and body["outcome"] == "done" and body["action"] == "waitlist_join"
    assert body["class"]["waiting"] is True and platform.waiting_of(cid)
    code, out, _ = run_cli(JOIN_ARGS, env)
    assert code == 1 and one_json(out)["outcome"] == "already_waiting"
    code, out, _ = run_cli(LEAVE_ARGS, env)
    body = one_json(out)
    assert code == 0 and body["action"] == "waitlist_leave" and body["class"]["waiting"] is False
    assert platform.write_count == 2


def test_cli_list_shows_waiting(platform):
    full_class(platform, waiting=True)
    code, out, _ = run_cli(["list", "2026-11-25"], env_of(platform))
    assert code == 0 and one_json(out)["classes"][0]["waiting"] is True


def test_cli_unknown_join_exits_5(platform):
    full_class(platform)
    platform.fail_next(JOIN, Failure.BAD_JSON)
    code, out, _ = run_cli(JOIN_ARGS, env_of(platform))
    assert code == 5 and one_json(out)["outcome"] == "unknown"


@pytest.mark.parametrize("argv", [["waitlist"], ["waitlist", "join"], ["waitlist", "wait", *JOIN_ARGS[2:]],
                                  [*JOIN_ARGS, "--accept-losing-spot"]])
def test_cli_waitlist_usage(platform, argv):
    code, out, _ = run_cli(argv, env_of(platform))
    assert code == 2 and out == "" and platform.requests == []


def test_help_names_the_waiting_list():
    code, out, _ = run_cli(["--help"], {})
    assert code == 0
    for word in ("waitlist join", "waitlist leave", "already_waiting", "not_full", "not_waiting", '"waiting"'):
        assert word in out
    code, out, _ = run_cli(["waitlist", "--help"], {})
    assert code == 0 and "join" in out and "leave" in out
    json.dumps(out)
