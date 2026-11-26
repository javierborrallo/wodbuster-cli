from datetime import date, time

import pytest

from stub_server import LOAD, SERVICES, Failure
from test_cli import env_of, error_of, one_json, run
from test_client import assert_clean
from wodbuster_cli.client import WodBusterClient
from wodbuster_cli.errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from wodbuster_cli.models import Booking
from wodbuster_cli.service import BookingService

DAY = date(2026, 11, 26)
NEXT = date(2026, 11, 27)
MARKERS = ("marker-feedback", "marker-valoraciones", "marker-puntuacion", "marker-url", "marker-coach")


def read(platform):
    with WodBusterClient(platform.session, timeout=5.0) as client:
        return client.read_services()


def patch_services(platform, monkeypatch, change):
    original = platform._services

    def patched():
        body = original()
        result = change(body)
        return body if result is None else result

    monkeypatch.setattr(platform, "_services", patched)


# Client: read_services.


def test_read_services(platform):
    first = platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    second = platform.add_class(NEXT, time(17, 30), "CrossFit", capacity=1, booked=1, waiting=True)
    services = read(platform)
    assert services.start == date(2026, 10, 26)
    assert services.end == date(2026, 12, 6)
    assert services.credits == 2 and type(services.credits) is int
    assert services.credits_end == date(2026, 11, 28)
    assert services.bookings == (Booking(first, DAY, time(13, 30), False),
                                 Booking(second, NEXT, time(17, 30), True))


def test_read_services_sends_only_id(platform):
    read(platform)
    assert platform.services_params == [{"id": platform.session.idu}]


@pytest.mark.parametrize("raw, expected", [(0.0, 0), (0, 0), (3.0, 3), (-1.0, -1), (-1, -1)])
def test_bonos_whole_float_and_int(platform, raw, expected):
    platform.bonos = raw
    credits = read(platform).credits
    assert credits == expected and type(credits) is int


def test_repeated_id(platform):
    class_id = platform.add_class(DAY, time(13, 30), "Open Box", capacity=1, booked=1, waiting=True)
    platform.listed(class_id)
    bookings = read(platform).bookings
    assert bookings == (Booking(class_id, DAY, time(13, 30), False),
                        Booking(class_id, DAY, time(13, 30), True))


def day_item(body, key="Reservas"):
    return body[key][0]


def class_item(body, key="Reservas"):
    return body[key][0]["Clases"][0]


def set_top(name, value):
    def change(body):
        body[name] = value
    return change


def set_class(name, value, key="Reservas"):
    def change(body):
        class_item(body, key)[name] = value
    return change


def drop_class(name):
    def change(body):
        del class_item(body)[name]
    return change


def set_day(name, value):
    def change(body):
        day_item(body)[name] = value
    return change


def drop_day(name):
    def change(body):
        del day_item(body)[name]
    return change


def same_window(body):
    body["Hasta"] = body["Desde"]


BAD_SHAPES = {
    "bonos_true": set_top("Bonos", True),
    "bonos_fraction": set_top("Bonos", 1.5),
    "bonos_text": set_top("Bonos", "2"),
    "bonos_none": set_top("Bonos", None),
    "bonos_false": set_top("Bonos", False),
    "desde_text": set_top("Desde", "1792972800"),
    "desde_not_midnight": set_top("Desde", 1792972801),
    "desde_true": set_top("Desde", True),
    "desde_false": set_top("Desde", False),
    "desde_overflow": set_top("Desde", 86400 * 10**10),
    "desde_equals_hasta": same_window,
    "fin_none": set_top("BonosFechaFin", None),
    "reservas_not_list": set_top("Reservas", {}),
    "espera_none": set_top("Espera", None),
    "day_without_clases": drop_day("Clases"),
    "fecha_text": set_day("Fecha", "2026-11-26"),
    "id_empty": set_class("Id", ""),
    "id_none": set_class("Id", None),
    "id_float": set_class("Id", 1.0),
    "id_true": set_class("Id", True),
    "hora_hour": set_class("Hora", "25:00:00"),
    "hora_short": set_class("Hora", "13:30"),
    "perdida_true": set_class("Perdida", True),
    "borrada_true": set_class("Borrada", True),
    "perdida_missing": drop_class("Perdida"),
    "body_list": lambda body: [],
}


@pytest.mark.parametrize("change", BAD_SHAPES.values(), ids=BAD_SHAPES.keys())
def test_bad_shape(platform, monkeypatch, change):
    platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    patch_services(platform, monkeypatch, change)
    with pytest.raises(UnexpectedResponse) as info:
        read(platform)
    assert_clean(info.value, platform.session)


def test_bad_shape_in_waiting_item(platform, monkeypatch):
    platform.add_class(NEXT, time(17, 30), "CrossFit", capacity=1, booked=1, waiting=True)
    patch_services(platform, monkeypatch, set_class("Hora", "99:00:00", "Espera"))
    with pytest.raises(UnexpectedResponse):
        read(platform)


@pytest.mark.parametrize("failure, error", [
    (Failure.CHALLENGE, Blocked),
    (Failure.EXPIRED, SessionExpired),
    (Failure.BAD_JSON, UnexpectedResponse),
    (Failure.DROP_BEFORE, Unreachable),
])
def test_services_errors(platform, failure, error):
    platform.fail_next(SERVICES, failure)
    with pytest.raises(error) as info:
        read(platform)
    assert_clean(info.value, platform.session)
    assert platform.requests == [SERVICES]


def test_ignored_fields(platform, monkeypatch):
    class_id = platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    before = read(platform)
    feedback, valoraciones, puntuacion, url, coach = MARKERS

    def change(body):
        body["Feedback"] = feedback
        body["ValoracionesPosibles"] = valoraciones
        body["Unknown"] = "marker-unknown"
        item = class_item(body)
        item.update({"Puntuacion": puntuacion, "Url": url, "Coach": coach, "ValoracionesPosibles": valoraciones})

    patch_services(platform, monkeypatch, change)
    after = read(platform)
    assert after == before
    assert after.bookings[0].id == class_id
    for marker in (*MARKERS, "marker-unknown"):
        assert marker not in repr(after)


# Service: bookings and credits.

PAST = date(2026, 11, 24)


def bookings_of(platform):
    with WodBusterClient(platform.session, timeout=5.0) as client:
        return BookingService(client).bookings()


def expire_after_first_day(platform, monkeypatch):
    original = WodBusterClient.load_day

    def load_day(self, day):
        result = original(self, day)
        platform.fail_next(LOAD, Failure.EXPIRED)
        return result

    monkeypatch.setattr(WodBusterClient, "load_day", load_day)


def test_bookings_joins_loadclass(platform):
    past = platform.add_class(PAST, time(9, 0), "CrossFit", state="NoPuntuable")
    platform.listed(past)
    platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    platform.add_class(NEXT, time(17, 30), "CrossFit", capacity=1, booked=1, waiting=True)
    services, listed = bookings_of(platform)
    assert services.credits == 2
    assert [item.state for item in listed] == ["NoPuntuable", "Borrable", ""]
    assert [item.activity for item in listed] == ["CrossFit", "Open Box", "CrossFit"]
    assert [item.waiting for item in listed] == [False, False, True]
    assert platform.requests == [SERVICES, LOAD, LOAD, LOAD]


def test_one_loadclass_per_day(platform):
    platform.add_class(DAY, time(9, 0), "Alpha", state="Borrable")
    platform.add_class(DAY, time(13, 30), "Beta", state="Borrable")
    _, listed = bookings_of(platform)
    assert len(listed) == 2
    assert platform.requests.count(LOAD) == 1


def test_ghost_booking(platform):
    platform.add_ghost_booking(date(2026, 11, 25), time(21, 30))
    _, listed = bookings_of(platform)
    assert len(listed) == 1
    item = listed[0]
    assert (item.date, item.time) == (date(2026, 11, 25), time(21, 30))
    assert item.activity is None and item.state is None and item.waiting is False


def test_time_mismatch_uses_loadclass(platform, monkeypatch):
    platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    platform.add_ghost_booking(DAY, time(10, 0))

    def change(body):
        for item in body["Reservas"][0]["Clases"]:
            if item["Hora"] == "13:30:00":
                item["Hora"] = "08:00:00"

    patch_services(platform, monkeypatch, change)
    _, listed = bookings_of(platform)
    assert [item.time for item in listed] == [time(10, 0), time(13, 30)]
    assert listed[1].activity == "Open Box"


def test_repeated_id_listed_twice(platform):
    class_id = platform.add_class(DAY, time(13, 30), "Open Box", capacity=1, booked=1, waiting=True)
    platform.listed(class_id)
    _, listed = bookings_of(platform)
    assert [item.waiting for item in listed] == [False, True]
    assert [item.activity for item in listed] == ["Open Box", "Open Box"]
    assert platform.requests.count(LOAD) == 1


def test_sort_order(platform):
    platform.add_class(NEXT, time(9, 0), "Late wait", capacity=1, booked=1, waiting=True)
    platform.add_class(NEXT, time(9, 0), "Late booking", state="Borrable")
    platform.add_class(DAY, time(18, 0), "Evening", state="Borrable")
    platform.add_class(DAY, time(7, 0), "Early wait", capacity=1, booked=1, waiting=True)
    platform.add_class(PAST, time(12, 0), "Past", state="Borrable")
    _, listed = bookings_of(platform)
    assert [(item.activity, item.waiting) for item in listed] == [
        ("Past", False), ("Early wait", True), ("Evening", False),
        ("Late booking", False), ("Late wait", True)]


def test_empty_window(platform):
    _, listed = bookings_of(platform)
    assert listed == ()
    assert platform.requests == [SERVICES]


def test_expired_on_second_day(platform, monkeypatch):
    platform.add_class(DAY, time(9, 0), "Alpha", state="Borrable")
    platform.add_class(NEXT, time(9, 0), "Beta", state="Borrable")
    expire_after_first_day(platform, monkeypatch)
    with pytest.raises(SessionExpired):
        bookings_of(platform)


def test_credits_sends_one_request(platform):
    platform.add_class(DAY, time(9, 0), "Alpha", state="Borrable")
    with WodBusterClient(platform.session, timeout=5.0) as client:
        assert BookingService(client).credits().credits == 2
    assert platform.requests == [SERVICES]


# CLI: bookings and credits.

ITEM_KEYS = ["date", "weekday", "time", "activity", "state", "waiting"]
COMMANDS = [["bookings"], ["credits"]]


def assert_quiet(err, platform):
    session = platform.session
    for secret in (session.auth, session.idu, session.base_url, "127.0.0.1", "WBAuth"):
        assert secret not in err


def test_cli_bookings(platform):
    platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")
    platform.add_class(NEXT, time(17, 30), "CrossFit", capacity=1, booked=1, waiting=True)
    code, out, err = run(["bookings"], env_of(platform))
    assert code == 0 and err == ""
    body = one_json(out)
    assert list(body) == ["today", "from", "to", "bookings"]
    assert body == {
        "today": "2026-11-25", "from": "2026-10-26", "to": "2026-12-05",
        "bookings": [
            {"date": "2026-11-26", "weekday": "Thursday", "time": "13:30", "activity": "Open Box",
             "state": "Borrable", "waiting": False},
            {"date": "2026-11-27", "weekday": "Friday", "time": "17:30", "activity": "CrossFit",
             "state": "", "waiting": True},
        ],
    }
    assert all(list(item) == ITEM_KEYS for item in body["bookings"])


def test_cli_bookings_null_activity(platform):
    platform.add_ghost_booking(date(2026, 11, 25), time(21, 30))
    code, out, _ = run(["bookings"], env_of(platform))
    assert code == 0
    item = one_json(out)["bookings"][0]
    assert item["activity"] is None and item["state"] is None
    assert item["time"] == "21:30"


def test_cli_credits(platform):
    code, out, err = run(["credits"], env_of(platform))
    assert code == 0 and err == ""
    body = one_json(out)
    assert body == {"today": "2026-11-25", "credits": 2, "expires": "2026-11-28"}
    assert list(body) == ["today", "credits", "expires"]
    assert platform.requests == [SERVICES]


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("failure, bonos, status, code", [
    (Failure.EXPIRED, None, 3, "session_expired"),
    (Failure.CHALLENGE, None, 4, "blocked"),
    (None, 1.5, 4, "unexpected_response"),
])
def test_cli_errors(platform, command, failure, bonos, status, code):
    if failure is not None:
        platform.fail_next(SERVICES, failure)
    if bonos is not None:
        platform.bonos = bonos
    exit_code, out, err = run(command, env_of(platform))
    assert exit_code == status and out == ""
    assert error_of(err)["code"] == code
    assert_quiet(err, platform)


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_unreachable(platform, command):
    platform.fail_next(SERVICES, Failure.DROP_BEFORE)
    code, out, err = run(command, env_of(platform))
    assert code == 4 and out == ""
    assert error_of(err)["code"] == "unreachable"
    assert_quiet(err, platform)


def test_cli_expired_on_second_day(platform, monkeypatch):
    platform.add_class(DAY, time(9, 0), "Alpha", state="Borrable")
    platform.add_class(NEXT, time(9, 0), "Beta", state="Borrable")
    expire_after_first_day(platform, monkeypatch)
    code, out, err = run(["bookings"], env_of(platform))
    assert code == 3 and out == ""
    assert error_of(err)["code"] == "session_expired"
    assert_quiet(err, platform)


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_extra_argument(platform, command):
    code, out, err = run([*command, "2026-11-26"], env_of(platform))
    assert code == 2 and out == ""
    assert error_of(err)["code"] == "usage_error"
    assert_quiet(err, platform)
    assert platform.requests == []


def test_help_lists_commands(platform):
    code, out, _ = run(["--help"], env_of(platform))
    assert code == 0
    for text in ("wodbuster bookings", "wodbuster credits", "NoPuntuable"):
        assert text in out


def test_cli_bookings_has_no_feedback(platform, monkeypatch):
    platform.add_class(DAY, time(13, 30), "Open Box", state="Borrable")

    def change(body):
        body["Feedback"] = MARKERS[0]
        body["ValoracionesPosibles"] = MARKERS[1]
        class_item(body).update({"Puntuacion": MARKERS[2], "Url": MARKERS[3], "Coach": MARKERS[4]})

    patch_services(platform, monkeypatch, change)
    code, out, _ = run(["bookings"], env_of(platform))
    assert code == 0
    for marker in MARKERS:
        assert marker not in out


def test_cli_bookings_empty(platform):
    code, out, err = run(["bookings"], env_of(platform))
    assert code == 0 and err == ""
    assert one_json(out) == {"today": "2026-11-25", "from": "2026-10-26", "to": "2026-12-05",
                             "bookings": []}
    assert platform.requests == [SERVICES]


def test_cli_negative_credits(platform):
    platform.bonos = -1.0
    code, out, _ = run(["credits"], env_of(platform))
    assert code == 0
    assert one_json(out)["credits"] == -1


@pytest.mark.parametrize("command", COMMANDS)
@pytest.mark.parametrize("error, code", [
    (KeyboardInterrupt(), "interrupted"),
    (RuntimeError("boom"), "internal_error"),
])
def test_cli_interrupt(platform, monkeypatch, command, error, code):
    def broken(self):
        raise error

    monkeypatch.setattr(WodBusterClient, "read_services", broken)
    exit_code, out, err = run(command, env_of(platform))
    assert exit_code == 4 and out == ""
    assert error_of(err)["code"] == code
    assert_quiet(err, platform)
    assert platform.requests == []


@pytest.mark.parametrize("command", COMMANDS)
def test_cli_zone(platform, tmp_path, command):
    code, out, _ = run(command, env_of(platform, WODBUSTER_TZ="Pacific/Kiritimati"))
    assert code == 0
    assert one_json(out)["today"] == "2026-11-26"
    platform.reset()
    code, out, err = run(command, env_of(platform, WODBUSTER_TZ="Nowhere/City"))
    assert code == 3 and out == ""
    assert error_of(err)["code"] == "config_error"
    assert_quiet(err, platform)
    code, out, err = run(command, {"XDG_CONFIG_HOME": str(tmp_path / "cfg")})
    assert code == 3 and out == ""
    assert error_of(err)["code"] == "config_error"
    assert_quiet(err, platform)
    assert platform.requests == []


def test_cli_ascii(platform):
    platform.add_class(DAY, time(13, 30), "Fuerza Activa \u00f1", state="Borrable")
    _, out, _ = run(["bookings"], env_of(platform))
    assert out.isascii()
    assert one_json(out)["bookings"][0]["activity"] == "Fuerza Activa \u00f1"
    for command in COMMANDS:
        code, out, _ = run([*command, "--help"], env_of(platform))
        assert code == 0 and out.isascii()
