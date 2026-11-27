import json
import logging
import threading
import traceback
from datetime import UTC, date, datetime, time
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from wodbuster_cli.client import WodBusterClient, WriteReply
from wodbuster_cli.errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from stub_server import BOOK, CANCEL, JOIN, Failure
from wodbuster_cli.models import Action, BoardClass, GymClass
from wodbuster_cli.session import Session

DAY = date(2026, 11, 25)
JSON_TYPE = "text/json; charset=utf-8"
MARKER = "BODYMARKER"


def ticks_of(day):
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


def valor(**changes):
    value = {"Id": 7, "Nombre": "Alpha", "Plazas": 5, "AtletasEntrenando": [], "Extra": MARKER}
    value.update(changes)
    return {"TipoEstado": "Inscribible", "Valor": value}


def day_body(*hours):
    return json.dumps({"ToDay": ticks_of(DAY), "Data": [{"Hora": h, "Valores": v} for h, v in hours]})


def one(**changes):
    return day_body(("09:00:00", [valor(**changes)]))


class Canned:
    """Loopback server that replays canned replies and records requests."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                outer.requests.append((self.path, {k.lower(): v for k, v in self.headers.items()}))
                index = min(len(outer.requests), len(outer.replies)) - 1
                status, headers, body = outer.replies[index]
                self.send_response(status)
                for key, value in headers.items():
                    for item in (value if isinstance(value, list) else [value]):
                        self.send_header(key, item)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        port = self.server.server_address[1]
        self.session = Session(f"http://127.0.0.1:{port}", "c" * 40, "0123456789abcdef" * 2)
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def query(self, index=0):
        return parse_qs(urlsplit(self.requests[index][0]).query, keep_blank_values=True)


def json_reply(body, status=200, ctype=JSON_TYPE, **headers):
    if isinstance(body, str):
        body = body.encode()
    return (status, {"Content-Type": ctype, **headers}, body)


def gym(id="7", day=DAY):
    return GymClass(id, day, time(9, 0), "Alpha", 5, 0, "Inscribible")


def load_from(*replies):
    with Canned(*replies) as server, WodBusterClient(server.session) as client:
        return client.load_day(DAY)


def chain_text(error):
    seen, texts = set(), []
    stack = [error]
    while stack:
        item = stack.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        texts += [str(item), repr(item), repr(item.args), "".join(traceback.format_exception(item))]
        stack += [item.__cause__, item.__context__]
    return "\n".join(texts)


def assert_clean(error, session):
    assert error.__context__ is None
    assert error.__cause__ is None
    text = chain_text(error)
    for secret in (session.auth, session.idu, session.base_url, MARKER, "127.0.0.1", "WBAuth"):
        assert secret not in text


# Parsing against the stub server.


def test_parses_classes_in_order(platform):
    platform.add_class(DAY, time(17, 30), "Alpha", capacity=6, booked=2)
    platform.add_class(DAY, time(9, 0), "Beta", capacity=4)
    platform.add_class(DAY, time(17, 30), "Gamma", capacity=3, booked=3)
    other = platform.add_class(date(2026, 11, 26), time(9, 0), "Other")
    with WodBusterClient(platform.session) as client:
        classes = client.load_day(DAY)
        assert client.load_day(date(2026, 11, 26))[0].id == other
    assert [c.activity for c in classes] == ["Beta", "Alpha", "Gamma"]
    beta, alpha, gamma = classes
    assert beta == GymClass(beta.id, DAY, time(9, 0), "Beta", 4, 0, "Inscribible")
    assert (alpha.time, alpha.capacity, alpha.booked, alpha.state) == (time(17, 30), 6, 2, "Inscribible")
    assert (gamma.booked, gamma.state, gamma.full) == (3, "Avisable", True)
    assert all(isinstance(c.id, str) for c in classes)


def test_empty_day_gives_empty_tuple(platform):
    with WodBusterClient(platform.session) as client:
        assert client.load_day(DAY) == ()


def test_no_athlete_data_is_stored(platform):
    platform.add_class(DAY, time(9, 0), "Alpha", booked=2, state="Borrable")
    session = platform.session
    raw = httpx.get(
        f"{session.base_url}/athlete/handlers/LoadClass.ashx",
        params={"ticks": ticks_of(DAY), "idu": session.idu},
        headers={"Cookie": f".WBAuth={session.auth}", "X-Requested-With": "XMLHttpRequest"},
        trust_env=False,
    ).json()
    athletes = raw["Data"][0]["Valores"][0]["Valor"]["AtletasEntrenando"]
    private = [a[key] for a in athletes for key in ("DisplayName", "UrlFoto")]
    assert len(private) == 6
    with WodBusterClient(platform.session) as client:
        classes = client.load_day(DAY)
    assert classes[0].booked == 3
    text = repr(classes) + "".join(str(v) for c in classes for v in vars(c).values())
    for value in private:
        assert value not in text
    assert "photos" not in text and "UrlFoto" not in text


def test_send_book_and_cancel(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    item = gym(class_id)
    with WodBusterClient(platform.session) as client:
        assert client.send(Action.BOOK, item) == WriteReply(True, False)
        assert platform.state_of(class_id) == "Borrable"
        assert client.send(Action.CANCEL, item) == WriteReply(True, False)
    assert platform.state_of(class_id) == "Inscribible"
    assert platform.write_count == 2


def test_send_rejected_and_admin_flag(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    item = gym(class_id)
    platform.fail_next("Calendario_Inscribir", Failure.REJECT)
    with WodBusterClient(platform.session) as client:
        assert client.send(Action.BOOK, item) == WriteReply(False, False)
        platform.fail_next("Calendario_Inscribir", Failure.ADMIN_FLAG)
        assert client.send(Action.BOOK, item) == WriteReply(True, True)
        platform.fail_next("Calendario_Inscribir", Failure.ADMIN_REJECT)
        assert client.send(Action.BOOK, item) == WriteReply(False, True)


@pytest.mark.parametrize(
    "failure, error",
    [
        (Failure.EXPIRED, SessionExpired),
        (Failure.CHALLENGE, Blocked),
        (Failure.BAD_JSON, UnexpectedResponse),
        (Failure.DROP_BEFORE, Unreachable),
    ],
)
def test_read_failures(platform, failure, error):
    platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("LoadClass", failure)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(error) as info:
            client.load_day(DAY)
    assert_clean(info.value, platform.session)


@pytest.mark.parametrize(
    "failure, error",
    [
        (Failure.EXPIRED, SessionExpired),
        (Failure.CHALLENGE, Blocked),
        (Failure.BAD_JSON, UnexpectedResponse),
        (Failure.DROP_BEFORE, Unreachable),
        (Failure.DROP_AFTER, Unreachable),
    ],
)
def test_write_failures_make_one_request(platform, failure, error):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", failure)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(error) as info:
            client.send(Action.BOOK, gym(class_id))
    assert platform.write_count == 1
    assert_clean(info.value, platform.session)


def test_read_timeout_is_unreachable(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.HANG_AFTER)
    with WodBusterClient(platform.session, timeout=0.05) as client:
        with pytest.raises(Unreachable) as info:
            client.send(Action.BOOK, gym(class_id))
    assert platform.write_count == 1
    assert_clean(info.value, platform.session)


def test_connection_refused_is_unreachable():
    session = Session("http://127.0.0.1:1", "c" * 40, "0123456789abcdef" * 2)
    with WodBusterClient(session, timeout=1.0) as client:
        with pytest.raises(Unreachable) as info:
            client.load_day(DAY)
    assert_clean(info.value, session)


# Request shape.


def test_request_shape_and_headers():
    with Canned(json_reply(one())) as server:
        with WodBusterClient(server.session) as client:
            client.load_day(DAY)
        path, headers = server.requests[0]
        query = server.query()
    assert urlsplit(path).path == "/athlete/handlers/LoadClass.ashx"
    assert set(query) == {"ticks", "idu", "_"}
    assert query["ticks"] == [str(ticks_of(DAY))]
    assert query["idu"] == [server.session.idu]
    assert query["_"][0].isdigit()
    assert headers["cookie"] == f".WBAuth={server.session.auth}"
    assert headers["user-agent"] == "booking-client/0.1"
    assert headers["x-requested-with"] == "XMLHttpRequest"
    allowed = {"host", "accept", "accept-encoding", "connection", "user-agent", "x-requested-with", "cookie"}
    assert set(headers) <= allowed


def test_send_request_shape():
    reply = json_reply(json.dumps({"Res": {"EsCorrecto": True, "NeedAdminConfirm": False}}))
    other_day = date(2026, 12, 1)
    with Canned(reply) as server:
        with WodBusterClient(server.session) as client:
            client.send(Action.CANCEL, gym("42", other_day))
        path = server.requests[0][0]
        query = server.query()
        assert len(server.requests) == 1
    assert urlsplit(path).path == "/athlete/handlers/Calendario_Borrar.ashx"
    assert set(query) == {"ticks", "idu", "_", "id", "connectionId", "l"}
    assert query["l"] == ["1"]
    assert query["connectionId"] == [""]
    assert "connectionId=&" in path or path.endswith("connectionId=")
    assert query["id"] == ["42"]
    assert query["ticks"] == [str(ticks_of(other_day))]


def test_book_uses_inscribir_handler():
    reply = json_reply(json.dumps({"Res": {"EsCorrecto": False}}))
    with Canned(reply) as server:
        with WodBusterClient(server.session) as client:
            assert client.send(Action.BOOK, gym()) == WriteReply(False, False)
        assert urlsplit(server.requests[0][0]).path.endswith("/Calendario_Inscribir.ashx")


def test_platform_cookies_are_not_replayed():
    jar = ["sid=evil; Path=/", ".WBAuth=other; Path=/", ".WBAuth=more; Path=/athlete"]
    reply = json_reply(one(), **{"Set-Cookie": jar})
    with Canned(reply, reply, reply) as server:
        with WodBusterClient(server.session) as client:
            for _ in range(3):
                client.load_day(DAY)
        cookies = [headers["cookie"] for _, headers in server.requests]
    assert cookies == [f".WBAuth={server.session.auth}"] * 3


def test_environment_proxy_is_ignored(monkeypatch):
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    assert len(load_from(json_reply(one()))) == 1


def test_redirect_is_not_followed():
    redirect = (302, {"Location": "/elsewhere", "Content-Type": "text/html"}, b"moved")
    with Canned(redirect, json_reply(one())) as server:
        with WodBusterClient(server.session) as client:
            with pytest.raises(UnexpectedResponse) as info:
                client.load_day(DAY)
        assert len(server.requests) == 1
    assert str(info.value) == "unexpected response: status 302, media type text/html"
    assert_clean(info.value, server.session)


# Status and body checks.


def test_challenge_with_any_status():
    for status in (200, 403, 503):
        reply = (status, {"cf-mitigated": "challenge", "Content-Type": "text/html"}, b"<html>401.2</html>")
        with Canned(reply) as server, WodBusterClient(server.session) as client:
            with pytest.raises(Blocked) as info:
                client.load_day(DAY)
        assert_clean(info.value, server.session)


def test_expired_html_with_status_200():
    reply = (200, {"Content-Type": "text/html; charset=utf-8"}, f"<html>{MARKER} 401.2 Unauthorized</html>".encode())
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        with pytest.raises(SessionExpired) as info:
            client.load_day(DAY)
    assert_clean(info.value, server.session)


def test_html_without_marker_or_other_status_is_unexpected():
    for status, text in ((200, "<html>hello</html>"), (403, "<html>401.2</html>"), (401, "<html>401.2</html>")):
        reply = (status, {"Content-Type": "text/html"}, text.encode())
        with Canned(reply) as server, WodBusterClient(server.session) as client:
            with pytest.raises(UnexpectedResponse):
                client.load_day(DAY)


def test_message_carries_status_and_media_type_only():
    reply = json_reply(one(), status=500, ctype="application/json; charset=utf-8")
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert str(info.value) == "unexpected response: status 500, media type application/json"
    assert_clean(info.value, server.session)


def test_media_types():
    assert len(load_from(json_reply(one(), ctype="application/json"))) == 1
    assert len(load_from(json_reply(one(), ctype="Text/JSON;charset=utf-8"))) == 1
    for ctype in ("text/plain", "text/html", "application/xml"):
        with pytest.raises(UnexpectedResponse):
            load_from(json_reply(one(), ctype=ctype))
    with pytest.raises(UnexpectedResponse):
        load_from((200, {}, one().encode()))


@pytest.mark.parametrize("ctype", [
    f"text/{MARKER}", f"TEXT/{MARKER.upper()}", f"{MARKER}/json", f"text/json+{MARKER}",
    "application/octet-stream", "text/" + "a" * 200,
])
def test_hostile_media_type_is_not_echoed(ctype):
    reply = json_reply("{}", ctype=ctype)
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert MARKER.lower() not in str(info.value).lower()
    assert str(info.value) == "unexpected response: status 200, media type other"


@pytest.mark.parametrize("ctype", ["text/plain", "text/html", "application/xml", "text/json", "application/json"])
def test_listed_media_type_is_named(ctype):
    reply = (500, {"Content-Type": f"{ctype.upper()}; charset=utf-8"}, b"{}")
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert str(info.value) == f"unexpected response: status 500, media type {ctype}"


def test_absent_media_type_is_none():
    with Canned((500, {}, b"{}")) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert str(info.value) == "unexpected response: status 500, media type none"


def test_closed_client_is_unreachable(platform):
    client = WodBusterClient(platform.session)
    client.close()
    for call in (lambda: client.load_day(DAY), lambda: client.send(Action.BOOK, gym())):
        with pytest.raises(Unreachable) as info:
            call()
        assert_clean(info.value, platform.session)
    assert platform.requests == []


def test_undecodable_body_is_unexpected():
    reply = json_reply(b"not gzip " + MARKER.encode(), **{"Content-Encoding": "gzip"})
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert_clean(info.value, server.session)


# Shape of the day.

DAYS = {
    "data_null": '{"ToDay": 1795564800, "Data": null}',
    "no_data": "{}",
    "top_list": "[]",
    "top_null": "null",
    "hour_not_dict": '{"ToDay": 1795564800, "Data": [1]}',
    "hora_missing": '{"ToDay": 1795564800, "Data": [{"Valores": []}]}',
    "hora_short": day_body(("09:00", [valor()])),
    "hora_bad": day_body(("9:00:00", [valor()])),
    "hora_range": day_body(("25:00:00", [valor()])),
    "hora_minute_range": day_body(("09:60:00", [valor()])),
    "hora_second_range": day_body(("09:00:60", [valor()])),
    "hora_arabic_digits": day_body(("\u0660\u0669:00:00", [valor()])),
    "hora_fullwidth_digits": day_body(("\uff10\uff19:\uff10\uff10:\uff10\uff10", [valor()])),
    "hora_trailing_newline": day_body(("09:00:00\n", [valor()])),
    "hora_number": '{"ToDay": 1795564800, "Data": [{"Hora": 9, "Valores": []}]}',
    "valores_missing": '{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00"}]}',
    "valores_dict": '{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00", "Valores": {}}]}',
    "item_not_dict": '{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00", "Valores": [1]}]}',
    "valor_missing": '{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00", "Valores": [{"TipoEstado": "Inscribible"}]}]}',
    "estado_missing": '{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00", "Valores": [{"Valor": {}}]}]}',
    "estado_number": day_body(("09:00:00", [{**valor(), "TipoEstado": 1}])),
    "nombre_missing": day_body(("09:00:00", [{"TipoEstado": "x", "Valor": {"Id": 1, "Plazas": 2, "AtletasEntrenando": []}}])),
    "nombre_empty": one(Nombre=""),
    "nombre_number": one(Nombre=5),
    "nombre_null": one(Nombre=None),
    "plazas_bool": one(Plazas=True),
    "plazas_negative": one(Plazas=-1),
    "plazas_float": one(Plazas=5.0),
    "plazas_string": one(Plazas="5"),
    "plazas_null": one(Plazas=None),
    "id_bool": one(Id=True),
    "id_empty": one(Id=""),
    "id_float": one(Id=1.5),
    "id_null": one(Id=None),
    "id_list": one(Id=[1]),
    "atletas_dict": one(AtletasEntrenando={}),
    "atletas_null": one(AtletasEntrenando=None),
    "duplicate_id": day_body(("09:00:00", [valor(Id=3), valor(Id=3)])),
    "duplicate_id_across_hours": day_body(("09:00:00", [valor(Id=3)]), ("10:00:00", [valor(Id="3")])),
}


@pytest.mark.parametrize("body", DAYS.values(), ids=DAYS.keys())
def test_malformed_day_is_unexpected(body):
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert_clean(info.value, server.session)


WRONG_DAYS = {
    "marker": json.dumps({"ToDay": MARKER}),
    "missing": "{}", "null": '{"ToDay": null}', "bool": '{"ToDay": true}', "list": '{"ToDay": []}',
    "float": '{"ToDay": 1795564800.0}', "day_before": '{"ToDay": 1795478400}', "day_after": '{"ToDay": 1795651200}',
    "text_of_another_day": '{"ToDay": "1795651200"}', "text_with_space": '{"ToDay": " 1795564800"}',
    "fullwidth_text": json.dumps({"ToDay": "\uff11795564800"}),
}


@pytest.mark.parametrize("today", WRONG_DAYS.values(), ids=WRONG_DAYS.keys())
def test_answer_that_is_not_for_the_requested_day_is_unexpected(today):
    body = json.dumps(json.loads(one()) | json.loads(today))
    if today == "{}":
        body = json.dumps({"Data": json.loads(one())["Data"]})
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
    assert_clean(info.value, server.session)


@pytest.mark.parametrize("today", [1795564800, "1795564800"])
def test_answer_for_the_requested_day_is_accepted(today):
    assert len(load_from(json_reply(json.dumps({**json.loads(one()), "ToDay": today})))) == 1


def test_missing_atletas_is_unexpected():
    value = valor()
    del value["Valor"]["AtletasEntrenando"]
    with pytest.raises(UnexpectedResponse):
        load_from(json_reply(day_body(("09:00:00", [value]))))


def test_id_forms_become_strings():
    body = day_body(("09:00:00", [valor(Id=7), valor(Id="abc")]))
    assert [c.id for c in load_from(json_reply(body))] == ["7", "abc"]


def test_booked_is_the_length_of_the_list():
    body = one(AtletasEntrenando=[{"x": 1}, {"x": 2}, {"x": 3}], Plazas=0)
    (item,) = load_from(json_reply(body))
    assert (item.booked, item.capacity, item.time, item.date) == (3, 0, time(9, 0), DAY)


NASTY = {
    "invalid_json": b"{not json " + MARKER.encode(),
    "empty": b"",
    "invalid_utf8": b'{"ToDay": 1795564800, "Data": "\xff\xfe' + MARKER.encode() + b'"}',
    "deep_list": b"[" * 200000 + b"]" * 200000,
    "deep_object": b'{"a":' * 100000 + b"1" + b"}" * 100000,
    "nan": b'{"ToDay": 1795564800, "Data": [{"Hora": "09:00:00", "Valores": [{"TipoEstado": "x", "Valor": {"Id": 1, "Nombre": "A", "Plazas": NaN, "AtletasEntrenando": []}}]}]}',
    "infinity": b'{"ToDay": 1795564800, "Data": [], "x": Infinity}',
    "huge_exponent": b'{"ToDay": 1795564800, "Data": [], "x": 1e999}',
    "huge_int": b'{"ToDay": 1795564800, "Data": [], "x": ' + b"9" * 6000 + b"}",
}


@pytest.mark.parametrize("body", NASTY.values(), ids=NASTY.keys())
def test_nasty_bodies_are_unexpected(body):
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.load_day(DAY)
        with pytest.raises(UnexpectedResponse):
            client.send(Action.BOOK, gym())
    assert_clean(info.value, server.session)


# Shape of the write reply.


def res(**fields):
    return json_reply(json.dumps({"Res": fields, "Data": MARKER}))


def send_from(reply):
    with Canned(reply) as server, WodBusterClient(server.session) as client:
        return client.send(Action.BOOK, gym())


def test_write_reply_forms():
    assert send_from(res(EsCorrecto=True, NeedAdminConfirm=False)) == WriteReply(True, False)
    assert send_from(res(EsCorrecto=True, NeedAdminConfirm=True)) == WriteReply(True, True)
    assert send_from(res(EsCorrecto=False)) == WriteReply(False, False)
    assert send_from(res(EsCorrecto=False, NeedAdminConfirm=None)) == WriteReply(False, False)
    assert send_from(res(EsCorrecto=False, NeedAdminConfirm=False)) == WriteReply(False, False)
    assert send_from(res(EsCorrecto=False, NeedAdminConfirm=True)) == WriteReply(False, True)


@pytest.mark.parametrize(
    "fields",
    [
        {"EsCorrecto": "true"},
        {"EsCorrecto": 1},
        {"EsCorrecto": None},
        {},
        {"EsCorrecto": True},
        {"EsCorrecto": True, "NeedAdminConfirm": None},
        {"EsCorrecto": True, "NeedAdminConfirm": "false"},
        {"EsCorrecto": True, "NeedAdminConfirm": 0},
        {"EsCorrecto": False, "NeedAdminConfirm": "x"},
        {"EsCorrecto": False, "NeedAdminConfirm": 1},
    ],
)
def test_malformed_write_reply_is_unexpected(fields):
    with Canned(res(**fields)) as server, WodBusterClient(server.session) as client:
        with pytest.raises(UnexpectedResponse) as info:
            client.send(Action.BOOK, gym())
    assert_clean(info.value, server.session)


@pytest.mark.parametrize("body", ["{}", '{"Res": null}', '{"Res": []}', '{"Res": "x"}', "[]"])
def test_missing_res_is_unexpected(body):
    with pytest.raises(UnexpectedResponse):
        send_from(json_reply(body))


# Logging and representation.


def test_http_libraries_log_nothing(platform, caplog):
    platform.add_class(DAY, time(9, 0), "Alpha")
    root_level = logging.getLogger().level
    with caplog.at_level(logging.DEBUG):
        with WodBusterClient(platform.session) as client:
            client.load_day(DAY)
            platform.fail_next("LoadClass", Failure.EXPIRED)
            with pytest.raises(SessionExpired):
                client.load_day(DAY)
    assert logging.getLogger().level == root_level
    text = caplog.text
    for secret in (platform.session.auth, platform.session.idu, platform.session.base_url, "127.0.0.1"):
        assert secret not in text
    assert not [r for r in caplog.records if r.name.split(".")[0] in ("httpx", "httpcore")]


def test_client_repr_holds_no_secret(platform):
    with WodBusterClient(platform.session) as client:
        text = repr(client) + str(client)
    for secret in (platform.session.auth, platform.session.idu, platform.session.base_url):
        assert secret not in text


def test_byte_order_mark_is_accepted():
    assert load_from(json_reply(b"\xef\xbb\xbf" + b'{"ToDay": 1795564800, "Data": []}')) == ()


# Late cancel.


def booked_class(platform, **kw):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha", state="Borrable", **kw)
    return class_id, gym(class_id)


def test_cancel_sends_l_and_no_confirm(platform):
    class_id, item = booked_class(platform)
    with WodBusterClient(platform.session) as client:
        client.send(Action.CANCEL, item)
    assert platform.write_params[-1]["l"] == "1"
    assert "confirm" not in platform.write_params[-1]


def test_cancel_confirm_sends_confirm(platform):
    class_id, item = booked_class(platform)
    with WodBusterClient(platform.session) as client:
        client.send(Action.CANCEL, item, confirm=True)
    assert platform.write_params[-1]["l"] == "1"
    assert platform.write_params[-1]["confirm"] == "1"


def test_book_has_no_l(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    with WodBusterClient(platform.session) as client:
        client.send(Action.BOOK, gym(class_id))
    assert "l" not in platform.write_params[-1]
    assert "confirm" not in platform.write_params[-1]


def test_late_reply(platform):
    class_id, item = booked_class(platform, late=True)
    with WodBusterClient(platform.session) as client:
        assert client.send(Action.CANCEL, item) == WriteReply(False, False, True)
    assert platform.state_of(class_id) == "Borrable"


def test_late_reply_after_confirm_cancels(platform):
    class_id, item = booked_class(platform, late=True)
    with WodBusterClient(platform.session) as client:
        assert client.send(Action.CANCEL, item, confirm=True) == WriteReply(True, False)
    assert platform.state_of(class_id) == "Inscribible"


def test_need_confirm_after_confirm_is_unexpected(platform):
    class_id, item = booked_class(platform)
    platform.fail_next(CANCEL, Failure.NEED_CONFIRM)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.send(Action.CANCEL, item, confirm=True)


def test_need_confirm_on_book_is_unexpected(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next(BOOK, Failure.NEED_CONFIRM)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.send(Action.BOOK, gym(class_id))


def test_need_confirm_on_join_is_unexpected(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha", capacity=1, booked=1)
    platform.fail_next(JOIN, Failure.NEED_CONFIRM)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.send(Action.JOIN, gym(class_id))


def test_need_confirm_not_bool_is_unexpected(platform):
    class_id, item = booked_class(platform)
    platform.fail_next(CANCEL, Failure.NEED_CONFIRM_TEXT)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.send(Action.CANCEL, item)


def test_confirm_on_book_is_value_error(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    with WodBusterClient(platform.session) as client:
        with pytest.raises(ValueError):
            client.send(Action.BOOK, gym(class_id), confirm=True)
    assert platform.write_count == 0


def test_need_confirm_false_without_res_is_unexpected():
    with Canned(json_reply('{"NeedConfirm": false}')) as server:
        with WodBusterClient(server.session) as client:
            with pytest.raises(UnexpectedResponse):
                client.send(Action.CANCEL, gym())


def test_need_confirm_false_with_res_is_read_as_today():
    body = '{"NeedConfirm": false, "Res": {"EsCorrecto": true, "NeedAdminConfirm": false}}'
    with Canned(json_reply(body)) as server:
        with WodBusterClient(server.session) as client:
            assert client.send(Action.CANCEL, gym()) == WriteReply(True, False)


def test_need_confirm_with_res_is_unexpected():
    body = '{"NeedConfirm": true, "Res": {"EsCorrecto": true, "NeedAdminConfirm": false}}'
    with Canned(json_reply(body)) as server:
        with WodBusterClient(server.session) as client:
            with pytest.raises(UnexpectedResponse):
                client.send(Action.CANCEL, gym())


def test_unreachable_names_the_error(platform):
    class_id = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next(BOOK, Failure.DROP_BEFORE)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(Unreachable) as info:
            client.send(Action.BOOK, gym(class_id))
    assert str(info.value).startswith("platform is unreachable (")
    assert str(info.value).endswith("Error)")
    assert_clean(info.value, platform.session)


def test_refused_connection_names_the_error():
    session = Session("http://127.0.0.1:1", "c" * 40, "0123456789abcdef" * 2)
    with WodBusterClient(session, timeout=1.0) as client:
        with pytest.raises(Unreachable) as info:
            client.load_day(DAY)
    assert "(ConnectError)" in str(info.value)
    assert_clean(info.value, session)


# --- load_day_boards ---


def boards_body(hours, clases_desc="[]", **extra):
    body = {"ToDay": ticks_of(DAY), "Data": [{"Hora": h, "Valores": v} for h, v in hours],
            "ClasesDesc": clases_desc, **extra}
    return json.dumps(body)


def board_item(id=7, name="Board Sport", **valor_fields):
    return {"Valor": {"Id": id, "Nombre": name, **valor_fields}}


def desc(board, name, text="<p>WOD</p>"):
    return {"IdPizarra": board, "Nombre": name, "Descripcion": text}


def load_boards(body):
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        return client.load_day_boards(DAY)


def test_load_day_boards_happy_path():
    hours = [
        ("09:00:00", [board_item(7, "Board Sport", IdPizarra=11), board_item("8", "Free Training", IdPizarra=None)]),
        ("10:30:00", [board_item(9, "Board Sport.", IdPizarra=11)]),
    ]
    clases = json.dumps([desc("11", "Board A"), desc("11", "Board B"), desc("5", "Board C")])
    boards = load_boards(boards_body(hours, clases))
    assert boards.classes == (
        BoardClass("7", time(9, 0), "Board Sport", "11"),
        BoardClass("8", time(9, 0), "Free Training", None),
        BoardClass("9", time(10, 30), "Board Sport.", "11"),
    )
    assert [w.board for w in boards.wods_of("11")] == ["Board A", "Board B"]
    assert boards.wods_of("11")[0].activities == ("Board Sport", "Board Sport.")
    assert boards.wods_of("5")[0].activities == ()
    assert boards.wods_of("99") == ()
    assert [b for b, _ in boards.wods_by_board] == ["11", "5"]


def test_load_day_boards_empty_clases_desc():
    boards = load_boards(boards_body([("09:00:00", [board_item(IdPizarra=3)])], "[]"))
    assert boards.wods_by_board == ()
    assert boards.classes == (BoardClass("7", time(9, 0), "Board Sport", "3"),)


def test_load_day_boards_absent_idpizarra_is_no_board():
    boards = load_boards(boards_body([("09:00:00", [board_item()])]))
    assert boards.classes[0].board_id is None


def test_load_day_boards_ignores_other_fields():
    item = {"Valor": {"Id": 1, "Nombre": "Board Sport", "IdPizarra": 2}}
    assert load_boards(boards_body([("09:00:00", [item])])).classes[0].id == "1"


def test_load_day_boards_wrong_day():
    body = json.loads(boards_body([]))
    body["ToDay"] = ticks_of(DAY) + 86400
    with pytest.raises(UnexpectedResponse):
        load_boards(json.dumps(body))


@pytest.mark.parametrize("data", [None, {}, "x"])
def test_load_day_boards_data_must_be_list(data):
    body = json.loads(boards_body([]))
    body["Data"] = data
    with pytest.raises(UnexpectedResponse):
        load_boards(json.dumps(body))


def test_load_day_boards_not_a_dict():
    with pytest.raises(UnexpectedResponse):
        load_boards("[]")


def test_load_day_boards_repeated_id():
    hours = [("09:00:00", [board_item(7)]), ("10:00:00", [board_item("7")])]
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body(hours))


@pytest.mark.parametrize("hora", ["9:00", "25:00:00", None, 5])
def test_load_day_boards_bad_hour(hora):
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body([(hora, [board_item()])]))


@pytest.mark.parametrize("raw_id", [None, "", True, 1.5, [1]])
def test_load_day_boards_bad_id(raw_id):
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body([("09:00:00", [board_item(raw_id)])]))


@pytest.mark.parametrize("name", [None, "", 5])
def test_load_day_boards_bad_name(name):
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body([("09:00:00", [board_item(name=name)])]))


@pytest.mark.parametrize("board", [[1], "", True, {}])
def test_load_day_boards_bad_idpizarra(board):
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body([("09:00:00", [board_item(IdPizarra=board)])]))


def test_load_day_boards_bad_clases_desc():
    with pytest.raises(UnexpectedResponse):
        load_boards(boards_body([], "{not json"))


@pytest.mark.parametrize("bad", [{"Id": None}, {"Id": ""}, {"Id": True}])
def test_load_wods_does_not_validate_class_id(bad):
    item = {"Valor": {"Nombre": "Board Sport", "IdPizarra": 1, **bad}}
    body = boards_body([("09:00:00", [item])], json.dumps([desc("1", "Board A")]))
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        assert client.load_wods(DAY).wods[0].activities == ("Board Sport",)


def test_load_wods_does_not_validate_hour_or_repeated_id():
    hours = [("bad", [board_item(7, IdPizarra=1)]), ("25:99:99", [board_item(7, IdPizarra=1)])]
    body = boards_body(hours, json.dumps([desc("1", "Board A")]))
    with Canned(json_reply(body)) as server, WodBusterClient(server.session) as client:
        assert len(client.load_wods(DAY).wods) == 1
