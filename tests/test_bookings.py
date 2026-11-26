from datetime import date, time

import pytest

from stub_server import SERVICES, Failure
from test_client import assert_clean
from wodbuster_cli.client import WodBusterClient
from wodbuster_cli.errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from wodbuster_cli.models import Booking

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
