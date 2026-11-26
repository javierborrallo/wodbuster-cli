from datetime import date, time

import pytest

from stub_server import LOAD, SERVICES, Failure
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
    assert info.value.__context__ is None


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
