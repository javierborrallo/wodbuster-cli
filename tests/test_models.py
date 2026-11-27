from datetime import date, time

from wodbuster_cli.models import Action, DayBoards, GymClass, Outcome, Result, Wod, WodStatus


def make(booked: int, capacity: int = 4) -> GymClass:
    return GymClass("c1", date(2026, 11, 25), time(17, 30), "CrossFit", capacity, booked, "Inscribible")


def test_full_at_capacity():
    assert make(4).full


def test_full_above_capacity():
    assert make(5).full
    assert make(1, capacity=0).full


def test_not_full_below_capacity():
    assert not make(3).full


def test_label():
    assert make(1).label == "CrossFit, Wednesday 2026-11-25 17:30"


def test_label_pads_time():
    c = GymClass("c1", date(2026, 11, 23), time(7, 5), "Yoga", 4, 0, "Inscribible")
    assert c.label == "Yoga, Monday 2026-11-23 07:05"


def test_label_ignores_locale():
    import locale

    try:
        locale.setlocale(locale.LC_TIME, "es_ES.UTF-8")
    except locale.Error:
        pass
    try:
        assert make(1).label == "CrossFit, Wednesday 2026-11-25 17:30"
    finally:
        locale.setlocale(locale.LC_TIME, "")


def test_outcome_values():
    assert Outcome.ALREADY_BOOKED.value == "already_booked"
    assert {o.value for o in Outcome} == {
        "done", "rejected", "unknown", "already_booked", "full", "finished",
        "not_booked", "already_waiting", "not_full", "not_waiting", "unsupported_state", "date_mismatch",
        "no_match", "ambiguous", "late_cancel", "not_published",
    }


def test_action_values():
    assert Action.BOOK == "book" and Action.CANCEL == "cancel"
    assert Action.JOIN == "waitlist_join" and Action.LEAVE == "waitlist_leave"


def test_result_defaults():
    r = Result(Outcome.DONE, Action.BOOK)
    assert r.gym_class is None and r.alternatives == () and r.message == ""


def test_wod_status_values():
    assert {s.value for s in WodStatus} == {"found", "no_board", "not_published", "class_not_found"}


def test_day_boards_wods_of():
    wod = Wod(("Board Sport",), "Board A", "text", (), ())
    boards = DayBoards((), (("1", (wod,)),))
    assert boards.wods_of("1") == (wod,)
    assert boards.wods_of("2") == ()
