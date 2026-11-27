"""Tests for wod --activity and wod --booked (CLI, service and select through the stub server)."""

import io
import json
from datetime import UTC, date, datetime, time

import pytest

from stub_server import LOAD, SERVICES, Failure
from wodbuster_cli import cli
from wodbuster_cli.client import WodBusterClient
from wodbuster_cli.models import WodStatus
from wodbuster_cli.service import BookingService

TODAY = date(2026, 11, 27)
TOMORROW = date(2026, 11, 28)
LATER = date(2026, 11, 30)
YESTERDAY = date(2026, 11, 26)
NOW = datetime(2026, 11, 27, 8, 30, 0, tzinfo=UTC)  # 09:30 in Europe/Madrid
BOOKED = "Borrable"


def env_of(platform, **extra):
    s = platform.session
    return {"WODBUSTER_BASE_URL": s.base_url, "WODBUSTER_WBAUTH": s.auth,
            "WODBUSTER_IDU": s.idu, **extra}


def run_cli(argv, env, now=NOW):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, env, out, err, io.StringIO(""), lambda: now)
    return code, out.getvalue(), err.getvalue()


def body_of(text):
    assert text.endswith("\n") and text.count("\n") == 1
    return json.loads(text)


def error_of(text):
    body = body_of(text)
    assert set(body) == {"error"}
    return body["error"]


def board(board_id, name, text="<p>WOD</p>"):
    return {"IdPizarra": str(board_id), "Nombre": name, "Descripcion": text}


def wods_json(body):
    return body["wods"]


# --- CLI parsing ---


def test_neither_date_nor_booked(platform):
    code, out, err = run_cli(["wod"], env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err) == {"code": "usage_error", "message": "give DATE or --booked"}
    assert platform.requests == []


def test_both_date_and_booked(platform):
    code, out, err = run_cli(["wod", "2026-11-28", "--booked"], env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err)["message"] == "DATE and --booked cannot be used together"
    assert platform.requests == []


@pytest.mark.parametrize("argv", [["wod", "2026-11-28"], ["wod", "--booked"]])
@pytest.mark.parametrize("activity", ["", "  ", "---"])
def test_empty_activity(platform, argv, activity):
    code, out, err = run_cli([*argv, f"--activity={activity}"], env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err)["message"] == "ACTIVITY must contain a letter or a digit"
    assert platform.requests == []


def test_usage_errors_come_before_the_session(platform):
    code, out, err = run_cli(["wod"], {})
    assert code == 2 and error_of(err)["code"] == "usage_error"


def test_bad_date(platform):
    code, out, err = run_cli(["wod", "not-a-date", "--activity", "X"], env_of(platform))
    assert code == 2 and out == "" and error_of(err)["code"] == "usage_error"
    assert platform.requests == []


# --- wod DATE --activity ---


def day_with_boards(platform, day=TOMORROW):
    platform.add_class(day, time(9, 0), "Board Sport", board_id=1)
    platform.add_class(day, time(10, 0), "Free Training", board_id=2)
    platform.set_day_wods(day, [board(1, "Board A", "<p>AMRAP 12</p>"), board(2, "Board B"),
                                board(3, "Board Orphan")])


def test_activity_one_match(platform):
    day_with_boards(platform)
    code, out, err = run_cli(["wod", "2026-11-28", "--activity", "Board Sport"], env_of(platform))
    body = body_of(out)
    assert code == 0 and err == ""
    assert [w["board"] for w in body["wods"]] == ["Board A"]
    assert body["opens_at"] is None and body["opens_in_seconds"] is None
    assert set(body) == {"today", "date", "wods", "opens_at", "opens_in_seconds"}
    assert platform.requests == [LOAD]


def test_activity_normalised_match(platform):
    day_with_boards(platform)
    code, out, _ = run_cli(["wod", "2026-11-28", "--activity", "board  SPORT"], env_of(platform))
    assert code == 0 and [w["board"] for w in body_of(out)["wods"]] == ["Board A"]


def test_activity_two_boards_with_one_id(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", board_id=1)
    platform.set_day_wods(TOMORROW, [board(1, "Part A"), board(1, "Part B")])
    code, out, _ = run_cli(["wod", "2026-11-28", "--activity", "Board Sport"], env_of(platform))
    assert code == 0 and [w["board"] for w in body_of(out)["wods"]] == ["Part A", "Part B"]


def test_activity_skips_board_without_activities(platform):
    day_with_boards(platform)
    code, out, _ = run_cli(["wod", "2026-11-28", "--activity", "Board Orphan"], env_of(platform))
    assert code == 0 and body_of(out)["wods"] == []


def test_activity_no_match_exit_zero(platform):
    day_with_boards(platform)
    code, out, err = run_cli(["wod", "2026-11-28", "--activity", "Nothing"], env_of(platform))
    body = body_of(out)
    assert code == 0 and err == "" and body["wods"] == []
    assert body["opens_at"] is None


def test_activity_unpublished_day_keeps_opens_at(platform):
    platform.set_day_opening(LATER, 212400.0)
    platform.set_day_wods(LATER, raw="[]")
    code, out, _ = run_cli(["wod", "2026-11-30", "--activity", "Board Sport"], env_of(platform))
    body = body_of(out)
    assert code == 0 and body["wods"] == []
    assert body["opens_at"] == "2026-11-29T20:30:00+01:00" and body["opens_in_seconds"] == 212400


def test_activity_tiers_across_boards(platform):
    platform.add_class(TOMORROW, time(9, 0), "Hyrox", board_id=1)
    platform.add_class(TOMORROW, time(10, 0), "Hyrox.", board_id=2)
    platform.set_day_wods(TOMORROW, [board(1, "Board A"), board(2, "Board B")])
    code, out, _ = run_cli(["wod", "2026-11-28", "--activity", "Hyrox"], env_of(platform))
    assert [w["board"] for w in body_of(out)["wods"]] == ["Board A"]


# --- service ---


def test_service_list_wods_filter(platform):
    day_with_boards(platform)
    with WodBusterClient(platform.session) as client:
        service = BookingService(client)
        assert len(service.list_wods(TOMORROW).wods) == 3
        filtered = service.list_wods(TOMORROW, "Free Training")
    assert [w.board for w in filtered.wods] == ["Board B"]
    assert filtered.opens_in is None


def test_service_booked_wods_without_bookings_sends_one_request(platform):
    with WodBusterClient(platform.session) as client:
        services, items = BookingService(client).booked_wods(TODAY)
    assert items == () and services.start == date(2026, 10, 26)
    assert platform.requests == [SERVICES]


def test_service_booked_wods_statuses(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.set_day_wods(TOMORROW, [board(1, "Board A")])
    with WodBusterClient(platform.session) as client:
        _, items = BookingService(client).booked_wods(TODAY, "board sport")
    assert [(i.activity, i.status, i.waiting) for i in items] == [("Board Sport", WodStatus.FOUND, False)]


# --- wod --booked ---


def booked(platform, *args, now=NOW, **env):
    return run_cli(["wod", "--booked", *args], env_of(platform, **env), now=now)


def test_booked_no_bookings(platform):
    code, out, err = booked(platform)
    assert code == 0 and err == ""
    assert body_of(out) == {"today": "2026-11-27", "from": "2026-11-27", "to": "2026-12-05", "bookings": []}
    assert platform.requests == [SERVICES]


def test_booked_output_shape(platform):
    platform.add_class(TOMORROW, time(10, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.set_day_wods(TOMORROW, [{
        "IdPizarra": "1", "Nombre": "Board A", "ScriptBenchmark": ["x"],
        "Descripcion": '<p>AMRAP 12</p><img src="https://images.invalid/a.jpg">'}])
    code, out, err = booked(platform)
    assert code == 0 and err == "" and out.isascii()
    assert body_of(out) == {
        "today": "2026-11-27", "from": "2026-11-27", "to": "2026-12-05",
        "bookings": [{
            "date": "2026-11-28", "weekday": "Saturday", "time": "10:00",
            "activity": "Board Sport", "waiting": False, "wod_status": "found",
            "wods": [{"activities": ["Board Sport"], "board": "Board A", "text": "AMRAP 12",
                      "images": ["https://images.invalid/a.jpg"], "links": []}],
        }],
    }
    for hidden in ("IdPizarra", '"Id"', "ScriptBenchmark", "opens_at"):
        assert hidden not in out
    assert platform.requests == [SERVICES, LOAD]


def test_booked_past_day_excluded_today_included_even_after_class_time(platform):
    platform.add_class(YESTERDAY, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(TODAY, time(7, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.set_day_wods(TODAY, [board(1, "Board A")])
    late = datetime(2026, 11, 27, 20, 0, tzinfo=UTC)
    code, out, _ = booked(platform, now=late)
    items = body_of(out)["bookings"]
    assert code == 0 and [(i["date"], i["time"]) for i in items] == [("2026-11-27", "07:00")]
    assert platform.requests == [SERVICES, LOAD]


def test_booked_today_follows_time_zone_near_midnight(platform):
    platform.add_class(TODAY, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    near_midnight = datetime(2026, 11, 27, 23, 30, tzinfo=UTC)
    _, out, _ = booked(platform, now=near_midnight, WODBUSTER_TZ="Europe/Madrid")
    body = body_of(out)
    assert body["today"] == "2026-11-28" and [i["date"] for i in body["bookings"]] == ["2026-11-28"]
    _, out, _ = booked(platform, now=near_midnight, WODBUSTER_TZ="UTC")
    body = body_of(out)
    assert body["today"] == "2026-11-27" and [i["date"] for i in body["bookings"]] == ["2026-11-27", "2026-11-28"]


def test_booked_all_statuses(platform):
    platform.add_class(TOMORROW, time(8, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(TOMORROW, time(9, 0), "Open Box", state=BOOKED, board_id=None)
    platform.add_class(TOMORROW, time(10, 0), "Free Training", state=BOOKED, board_id=2)
    platform.add_ghost_booking(TOMORROW, time(11, 0))
    platform.set_day_wods(TOMORROW, [board(1, "Board A")])
    code, out, _ = booked(platform)
    items = body_of(out)["bookings"]
    assert code == 0
    assert [(i["time"], i["activity"], i["wod_status"], len(i["wods"])) for i in items] == [
        ("08:00", "Board Sport", "found", 1),
        ("09:00", "Open Box", "no_board", 0),
        ("10:00", "Free Training", "not_published", 0),
        ("11:00", None, "class_not_found", 0),
    ]


def test_booked_two_entries_with_one_board(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.set_day_wods(TOMORROW, [board(1, "Part A"), board(1, "Part B"), board(2, "Other")])
    _, out, _ = booked(platform)
    item = body_of(out)["bookings"][0]
    assert item["wod_status"] == "found" and [w["board"] for w in item["wods"]] == ["Part A", "Part B"]


def test_booked_wait_and_same_id_twice(platform):
    waiting = platform.add_class(TOMORROW, time(9, 0), "Board Sport", capacity=1, booked=1, waiting=True,
                                 board_id=1)
    both = platform.add_class(TOMORROW, time(10, 0), "Free Training", capacity=1, booked=1, waiting=True,
                              board_id=1)
    platform.listed(both)
    platform.set_day_wods(TOMORROW, [board(1, "Board A")])
    assert waiting
    _, out, _ = booked(platform)
    items = body_of(out)["bookings"]
    assert [(i["time"], i["waiting"]) for i in items] == [("09:00", True), ("10:00", False), ("10:00", True)]


def test_booked_load_class_time_wins(platform, monkeypatch):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    original = platform._services

    def patched():
        body = original()
        body["Reservas"][0]["Clases"][0]["Hora"] = "06:15:00"
        return body

    monkeypatch.setattr(platform, "_services", patched)
    _, out, _ = booked(platform)
    assert body_of(out)["bookings"][0]["time"] == "09:00"


def test_booked_ghost_time_from_services(platform):
    platform.add_ghost_booking(TOMORROW, time(11, 45))
    _, out, _ = booked(platform)
    item = body_of(out)["bookings"][0]
    assert item["time"] == "11:45" and item["activity"] is None and item["wods"] == []


def test_booked_one_load_per_day(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(TOMORROW, time(10, 0), "Free Training", state=BOOKED, board_id=1)
    platform.add_class(LATER, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    _, out, _ = booked(platform)
    assert len(body_of(out)["bookings"]) == 3
    assert platform.requests == [SERVICES, LOAD, LOAD]


def test_booked_activity_drops_class_not_found_and_filters(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(TOMORROW, time(10, 0), "Free Training", state=BOOKED, board_id=1)
    platform.add_ghost_booking(TOMORROW, time(11, 0))
    platform.set_day_wods(TOMORROW, [board(1, "Board A")])
    _, out, _ = booked(platform, "--activity", "Board Sport")
    assert [i["activity"] for i in body_of(out)["bookings"]] == ["Board Sport"]
    _, out, _ = booked(platform, "--activity", "Nothing")
    assert body_of(out)["bookings"] == []


def test_booked_activity_tiers_across_items(platform):
    platform.add_class(TOMORROW, time(9, 0), "Hyrox", state=BOOKED, board_id=1)
    platform.add_class(TOMORROW, time(10, 0), "Hyrox.", state=BOOKED, board_id=1)
    _, out, _ = booked(platform, "--activity", "Hyrox")
    assert [i["time"] for i in body_of(out)["bookings"]] == ["09:00"]
    _, out, _ = booked(platform, "--activity", "hyrox")
    assert [i["time"] for i in body_of(out)["bookings"]] == ["09:00", "10:00"]


def test_booked_services_failure(platform):
    platform.fail_next(SERVICES, Failure.CHALLENGE)
    code, out, err = booked(platform)
    assert code == 4 and out == "" and error_of(err)["code"] == "blocked"


def test_booked_one_load_failure_prints_nothing(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.add_class(LATER, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.fail_next(LOAD, Failure.CHALLENGE)
    platform.fail_next(LOAD, Failure.CHALLENGE)
    code, out, err = booked(platform)
    assert code == 4 and out == "" and error_of(err)["code"] == "blocked"


def test_booked_malformed_clases_desc(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    platform.set_day_wods(TOMORROW, raw="{broken")
    code, out, err = booked(platform)
    assert code == 4 and out == "" and error_of(err)["code"] == "unexpected_response"


def test_booked_repeated_valor_id(platform):
    platform.add_class(TOMORROW, time(9, 0), "Board Sport", state=BOOKED, board_id=1)
    value = {"Valor": {"Id": 7, "Nombre": "Board Sport", "IdPizarra": 1}}
    platform.set_day_wods(TOMORROW, raw_data=[{"Hora": "09:00:00", "Valores": [value, value]}])
    code, out, err = booked(platform)
    assert code == 4 and out == "" and error_of(err)["code"] == "unexpected_response"


def test_booked_session_missing(platform, tmp_path):
    code, out, err = run_cli(["wod", "--booked"], {"WODBUSTER_SESSION_FILE": str(tmp_path / "none.json"),
                                                   "HOME": str(tmp_path)})
    assert code == 3 and out == "" and error_of(err)["code"] == "config_error"
    assert platform.requests == []
