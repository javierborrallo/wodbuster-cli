from datetime import date, time

import pytest

from wodbuster_cli.client import WodBusterClient
from wodbuster_cli.errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from stub_server import BOOK, CANCEL, LOAD, Failure
from wodbuster_cli.models import Action, Outcome
from wodbuster_cli.service import BookingService

DAY = date(2026, 11, 25)
AT = time(17, 30)
O = Outcome
BOOKED, FREE, FULL_STATE = "Borrable", "Inscribible", "Avisable"


def make(platform, action, **kw):
    """Add one class and return its id."""
    state = BOOKED if action is Action.CANCEL else None
    return platform.add_class(DAY, AT, "CrossFit", state=state, **kw)


def run(platform, action, timeout=5.0, weekday="Wednesday", late=False):
    with WodBusterClient(platform.session, timeout=timeout) as client:
        service = BookingService(client)
        if action is Action.BOOK:
            return service.book(DAY, weekday, AT, "crossfit*")
        return service.cancel(DAY, weekday, AT, "crossfit*", late=late)


@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
@pytest.mark.parametrize("weekday", ["Thursday", "", None, 3])
def test_date_mismatch_sends_nothing(platform, action, weekday):
    make(platform, action)
    result = run(platform, action, weekday=weekday)
    assert result.outcome is O.DATE_MISMATCH
    assert result.action is action
    assert platform.requests == []
    assert platform.write_count == 0
    assert all(word in result.message for word in ("crossfit*", "2026-11-25", "17:30"))


def test_weekday_is_case_insensitive(platform):
    cid = make(platform, Action.BOOK)
    assert run(platform, Action.BOOK, weekday="WEDNESDAY").outcome is O.DONE
    assert platform.state_of(cid) == BOOKED


@pytest.mark.parametrize("action, state, kw, outcome, writes, final", [
    (Action.BOOK, FREE, {}, O.DONE, 1, BOOKED),
    (Action.BOOK, FREE, {"capacity": 2, "booked": 2}, O.REJECTED, 1, FREE),
    (Action.BOOK, BOOKED, {}, O.ALREADY_BOOKED, 0, BOOKED),
    (Action.BOOK, FULL_STATE, {"capacity": 2, "booked": 2}, O.FULL, 0, FULL_STATE),
    (Action.BOOK, "Finalizada", {}, O.FINISHED, 0, "Finalizada"),
    (Action.BOOK, "NoPuntuable", {}, O.UNSUPPORTED_STATE, 0, "NoPuntuable"),
    (Action.CANCEL, BOOKED, {}, O.DONE, 1, FREE),
    (Action.CANCEL, FREE, {}, O.NOT_BOOKED, 0, FREE),
    (Action.CANCEL, FULL_STATE, {"capacity": 2, "booked": 2}, O.NOT_BOOKED, 0, FULL_STATE),
    (Action.CANCEL, "Finalizada", {}, O.FINISHED, 0, "Finalizada"),
    (Action.CANCEL, "NoPuntuable", {}, O.UNSUPPORTED_STATE, 0, "NoPuntuable"),
])
def test_state_table(platform, action, state, kw, outcome, writes, final):
    cid = platform.add_class(DAY, AT, "CrossFit", state=state, **kw)
    result = run(platform, action)
    assert (result.outcome, platform.write_count) == (outcome, writes)
    assert platform.state_of(cid) == final
    assert result.gym_class.label in result.message
    assert result.action is action


def test_full_class_message_denies_waiting_list(platform):
    platform.add_class(DAY, AT, "CrossFit", capacity=2, booked=2)
    assert "nobody was put on a waiting list" in run(platform, Action.BOOK).message


@pytest.mark.parametrize("booked, final", [(2, FREE), (3, FULL_STATE)])
def test_cancel_full(platform, booked, final):
    cid = platform.add_class(DAY, AT, "CrossFit", capacity=3, booked=booked, state=BOOKED)
    result = run(platform, Action.CANCEL)
    assert (result.outcome, platform.write_count, platform.state_of(cid)) == (O.DONE, 1, final)
    assert "The class was full, so you may not get the spot back." in result.message


def test_cancel_class_with_spots_has_no_warning(platform):
    platform.add_class(DAY, AT, "CrossFit", state=BOOKED)
    assert "full" not in run(platform, Action.CANCEL).message


@pytest.mark.parametrize("names, outcome, count", [
    (["CrossFit Kids"], O.NO_MATCH, 1), ([], O.NO_MATCH, 0), (["CrossFit", "Crossfit."], O.AMBIGUOUS, 2),
])
def test_no_match_and_ambiguous(platform, names, outcome, count):
    for name in names:
        platform.add_class(DAY, AT, name)
    result = run(platform, Action.BOOK)
    assert (result.outcome, len(result.alternatives), platform.write_count) == (outcome, count, 0)
    assert all(word in result.message for word in ("crossfit*", "Wednesday", "2026-11-25", "17:30"))


def lose_spot(platform, cid):
    platform.before_write(lambda: platform.fill(cid))


def last_read_fails(platform, failure):
    platform.before_write(lambda: platform.fail_next(LOAD, failure))


def remove_class(platform, cid):
    platform.after_write(lambda: platform.remove(cid))


def set_state(state):
    return lambda platform, cid: platform.before_write(lambda: platform.edit(cid, state=state))


def edit(**kw):
    return lambda platform, cid: platform.before_write(lambda: platform.edit(cid, **kw))


def fail(handler_of, failure):
    return lambda platform, cid: platform.fail_next(handler_of, failure)


def both(*steps):
    return lambda platform, cid: [step(platform, cid) for step in steps]


@pytest.mark.parametrize("action, setup, outcome, final", [
    (Action.BOOK, fail(BOOK, Failure.DROP_AFTER), O.DONE, BOOKED),
    (Action.CANCEL, fail(CANCEL, Failure.DROP_AFTER), O.DONE, FREE),
    (Action.BOOK, fail(BOOK, Failure.DROP_BEFORE), O.UNKNOWN, FREE),
    (Action.CANCEL, fail(CANCEL, Failure.DROP_BEFORE), O.UNKNOWN, BOOKED),
    (Action.CANCEL, both(fail(CANCEL, Failure.DROP_BEFORE), set_state("Finalizada")), O.UNKNOWN, "Finalizada"),
    (Action.CANCEL, both(fail(CANCEL, Failure.DROP_BEFORE), set_state("NoPuntuable")), O.UNKNOWN, "NoPuntuable"),
    (Action.BOOK, fail(BOOK, Failure.REJECT), O.REJECTED, FREE),
    (Action.CANCEL, fail(CANCEL, Failure.REJECT), O.REJECTED, BOOKED),
    (Action.BOOK, both(fail(BOOK, Failure.REJECT), set_state(BOOKED)), O.UNKNOWN, BOOKED),
    (Action.CANCEL, both(fail(CANCEL, Failure.REJECT), set_state(FREE)), O.UNKNOWN, FREE),
    (Action.CANCEL, both(fail(CANCEL, Failure.REJECT), set_state("NoPuntuable")), O.UNKNOWN, "NoPuntuable"),
    (Action.BOOK, fail(BOOK, Failure.ADMIN_REJECT), O.UNKNOWN, FREE),
    (Action.CANCEL, fail(CANCEL, Failure.ADMIN_REJECT), O.UNKNOWN, BOOKED),
    (Action.BOOK, fail(BOOK, Failure.ADMIN_FLAG), O.UNKNOWN, BOOKED),
    (Action.CANCEL, fail(CANCEL, Failure.ADMIN_FLAG), O.UNKNOWN, FREE),
    (Action.BOOK, fail(BOOK, Failure.FALSE_SUCCESS), O.UNKNOWN, FREE),
    (Action.CANCEL, fail(CANCEL, Failure.FALSE_SUCCESS), O.UNKNOWN, BOOKED),
    (Action.BOOK, fail(BOOK, Failure.BAD_JSON), O.UNKNOWN, BOOKED),
    (Action.CANCEL, fail(CANCEL, Failure.BAD_JSON), O.UNKNOWN, FREE),
    (Action.BOOK, edit(time=time(18, 0)), O.UNKNOWN, BOOKED),
    (Action.CANCEL, edit(activity="Hyrox"), O.UNKNOWN, FREE),
    (Action.BOOK, fail(BOOK, Failure.EXPIRED), O.UNKNOWN, FREE),
    (Action.CANCEL, fail(CANCEL, Failure.EXPIRED), O.UNKNOWN, BOOKED),
    (Action.BOOK, fail(BOOK, Failure.CHALLENGE), O.UNKNOWN, FREE),
    (Action.BOOK, lambda p, c: last_read_fails(p, Failure.EXPIRED), O.UNKNOWN, BOOKED),
    (Action.CANCEL, lambda p, c: last_read_fails(p, Failure.BAD_JSON), O.UNKNOWN, FREE),
    (Action.BOOK, lambda p, c: last_read_fails(p, Failure.CHALLENGE), O.UNKNOWN, BOOKED),
    (Action.BOOK, remove_class, O.UNKNOWN, None),
    (Action.CANCEL, remove_class, O.UNKNOWN, None),
    (Action.BOOK, lose_spot, O.REJECTED, FULL_STATE),
])
def test_write_outcomes(platform, action, setup, outcome, final):
    cid = make(platform, action, capacity=3, booked=1)
    setup(platform, cid)
    result = run(platform, action)
    assert (result.outcome, platform.write_count) == (outcome, 1)
    if final is not None:
        assert platform.state_of(cid) == final
    if outcome is O.UNKNOWN:
        assert "Check the platform before trying again." in result.message
        assert result.gym_class is not None


@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
def test_last_read_of_another_day_is_unknown(platform, action):
    make(platform, action)
    platform.after_write(lambda: setattr(platform, "today_shift", 86400))
    result = run(platform, action)
    handler = BOOK if action is Action.BOOK else CANCEL
    assert result.outcome is O.UNKNOWN
    assert platform.requests == [LOAD, handler, LOAD]


@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
def test_first_read_of_another_day_sends_nothing(platform, action):
    make(platform, action)
    platform.today_shift = 86400
    with pytest.raises(UnexpectedResponse):
        run(platform, action)
    assert platform.requests == [LOAD]


@pytest.mark.parametrize("action, word, state, booked", [
    (Action.BOOK, "Booked", BOOKED, 2), (Action.CANCEL, "Cancelled", FREE, 1),
])
def test_done_carries_the_fresh_class(platform, action, word, state, booked):
    cid = make(platform, action, capacity=4, booked=1)
    result = run(platform, action)
    assert result.outcome is O.DONE
    assert (result.gym_class.id, result.gym_class.state, result.gym_class.booked) == (cid, state, booked)
    assert result.message == f"{word}: {result.gym_class.label}."


@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
def test_bad_json_on_write_makes_no_read(platform, action):
    make(platform, action, capacity=3, booked=1)
    handler = BOOK if action is Action.BOOK else CANCEL
    platform.fail_next(handler, Failure.BAD_JSON)
    assert run(platform, action).outcome is O.UNKNOWN
    assert platform.requests == [LOAD, handler]


@pytest.mark.parametrize("action, change, field, value", [
    (Action.BOOK, {"time": time(18, 0)}, "time", time(18, 0)),
    (Action.CANCEL, {"activity": "Hyrox"}, "activity", "Hyrox"),
])
def test_unknown_after_identity_change_carries_latest_class(platform, action, change, field, value):
    cid = make(platform, action, capacity=3, booked=1)
    edit(**change)(platform, cid)
    result = run(platform, action)
    assert result.outcome is O.UNKNOWN
    assert getattr(result.gym_class, field) == value
    assert result.gym_class.id == cid
    assert result.gym_class.label in result.message


def test_rejected_cancel_on_a_full_class_has_no_full_now(platform):
    cid = platform.add_class(DAY, AT, "CrossFit", capacity=3, booked=3, state=BOOKED)
    platform.fail_next(CANCEL, Failure.REJECT)
    result = run(platform, Action.CANCEL)
    assert (result.outcome, platform.state_of(cid)) == (O.REJECTED, BOOKED)
    assert result.gym_class.full
    assert result.message == f"The platform rejected the request: {result.gym_class.label}."


@pytest.mark.parametrize("activity", [None, 5, b"CrossFit", ["CrossFit"], 1.5])
@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
def test_non_string_activity_is_no_match_with_no_request(platform, action, activity):
    make(platform, action)
    with WodBusterClient(platform.session) as client:
        service = BookingService(client)
        if action is Action.BOOK:
            result = service.book(DAY, "Wednesday", AT, activity)
        else:
            result = service.cancel(DAY, "Wednesday", AT, activity)
    assert (result.outcome, result.action) == (O.NO_MATCH, action)
    assert platform.requests == []
    assert "Wednesday" in result.message and "2026-11-25" in result.message


def test_unknown_after_removal_keeps_pre_write_class(platform):
    cid = make(platform, Action.BOOK, capacity=3, booked=1)
    remove_class(platform, cid)
    result = run(platform, Action.BOOK)
    assert (result.outcome, result.gym_class.state, result.gym_class.id) == (O.UNKNOWN, FREE, cid)


def test_last_spot_taken_is_rejected_with_current_data(platform):
    cid = make(platform, Action.BOOK, capacity=3, booked=1)
    lose_spot(platform, cid)
    result = run(platform, Action.BOOK)
    assert result.outcome is O.REJECTED
    assert (result.gym_class.state, result.gym_class.booked) == (FULL_STATE, 3)
    assert "full now" in result.message
    assert platform.write_count == 1


def test_write_hang_is_done_after_read(platform):
    cid = make(platform, Action.BOOK)
    platform.fail_next(BOOK, Failure.HANG_AFTER)
    result = run(platform, Action.BOOK, timeout=0.2)
    assert (result.outcome, platform.write_count, platform.state_of(cid)) == (O.DONE, 1, BOOKED)


def test_lost_reply_after_apply_is_done_with_one_write(platform):
    cid = make(platform, Action.BOOK)
    platform.fail_next(BOOK, Failure.DROP_AFTER)
    result = run(platform, Action.BOOK)
    assert (result.outcome, platform.write_count, platform.state_of(cid)) == (O.DONE, 1, BOOKED)
    assert platform.requests == [LOAD, BOOK, LOAD]


def test_expired_session_on_write_makes_no_read(platform):
    make(platform, Action.BOOK)
    platform.fail_next(BOOK, Failure.EXPIRED)
    assert run(platform, Action.BOOK).outcome is O.UNKNOWN
    assert platform.requests == [LOAD, BOOK]


def test_challenge_on_write_is_last_request(platform):
    make(platform, Action.CANCEL)
    platform.fail_next(CANCEL, Failure.CHALLENGE)
    assert run(platform, Action.CANCEL).outcome is O.UNKNOWN
    assert platform.requests[-1] == CANCEL


@pytest.mark.parametrize("failure, error", [
    (Failure.EXPIRED, SessionExpired), (Failure.CHALLENGE, Blocked),
    (Failure.BAD_JSON, UnexpectedResponse), (Failure.DROP_BEFORE, Unreachable),
])
@pytest.mark.parametrize("action", [Action.BOOK, Action.CANCEL])
def test_first_read_errors_propagate(platform, action, failure, error):
    make(platform, action)
    platform.fail_next(LOAD, failure)
    with pytest.raises(error):
        run(platform, action)
    assert platform.write_count == 0


def test_list_classes(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.add_class(DAY, time(9, 0), "Hyrox")
    with WodBusterClient(platform.session) as client:
        listed = BookingService(client).list_classes(DAY)
    assert [c.activity for c in listed] == ["Hyrox", "CrossFit"]


# Late cancel.


def test_late_without_flag(platform):
    cid = make(platform, Action.CANCEL, late=True)
    result = run(platform, Action.CANCEL)
    assert result.outcome is O.LATE_CANCEL
    assert (platform.write_count, platform.state_of(cid)) == (1, BOOKED)
    assert "--late" in result.message and result.gym_class.label in result.message
    assert result.message == ("Cancelling now is late: the class counts as attended and uses a credit. "
                              f"Run cancel again with --late to cancel anyway: {result.gym_class.label}.")


def test_late_with_flag(platform):
    cid = make(platform, Action.CANCEL, late=True)
    result = run(platform, Action.CANCEL, late=True)
    assert result.outcome is O.DONE
    assert (platform.write_count, platform.state_of(cid)) == (2, FREE)
    assert "confirm" not in platform.write_params[0]
    assert platform.write_params[1]["confirm"] == "1"


def test_flag_on_time(platform):
    cid = make(platform, Action.CANCEL)
    result = run(platform, Action.CANCEL, late=True)
    assert result.outcome is O.DONE
    assert (platform.write_count, platform.state_of(cid)) == (1, FREE)
    assert "confirm" not in platform.write_params[0]


def test_second_need_confirm(platform):
    cid = make(platform, Action.CANCEL)
    platform.fail_next(CANCEL, Failure.NEED_CONFIRM)
    platform.after_write(lambda: platform.fail_next(CANCEL, Failure.NEED_CONFIRM))
    result = run(platform, Action.CANCEL, late=True)
    assert result.outcome is O.UNKNOWN
    assert (platform.write_count, platform.state_of(cid)) == (2, BOOKED)
    assert platform.requests[-1] == CANCEL


def test_late_reply_but_state_moved(platform):
    cid = make(platform, Action.CANCEL, late=True)
    platform.after_write(lambda: platform.edit(cid, state=FREE))
    assert run(platform, Action.CANCEL).outcome is O.UNKNOWN


@pytest.mark.parametrize("failure, outcome", [
    (Failure.DROP_BEFORE, O.UNKNOWN), (Failure.DROP_AFTER, O.DONE),
    (Failure.BAD_JSON, O.UNKNOWN), (Failure.CHALLENGE, O.UNKNOWN),
])
def test_second_send_failure(platform, failure, outcome):
    make(platform, Action.CANCEL, late=True)
    platform.after_write(lambda: platform.fail_next(CANCEL, failure))
    result = run(platform, Action.CANCEL, late=True)
    assert result.outcome is outcome
    assert platform.write_count == 2
    if failure in (Failure.BAD_JSON, Failure.CHALLENGE):
        assert platform.requests[-1] == CANCEL
    else:
        assert platform.requests[-1] == LOAD
