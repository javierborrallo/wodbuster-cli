import json
import time as clock
from datetime import UTC, date, datetime, time

import httpx
import pytest

from stub_server import BOOK, CANCEL, SERVICES, SERVICES_PATH, StubServer, Failure

DAY = date(2026, 11, 25)
BASE = "/athlete/handlers/"


AJAX = {"X-Requested-With": "XMLHttpRequest"}


def call(stub, handler, class_id=None, day=DAY, cookie=None, idu=None, timeout=5.0, headers=AJAX,
         suffix=".ashx", **extra):
    ticks = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
    params = {"ticks": ticks, "idu": idu or stub.session.idu, "_": 1}
    if handler != "LoadClass":
        params["id"] = class_id
        params["connectionId"] = ""
        params.update(extra)
    cookies = {".WBAuth": cookie or stub.session.auth}
    with httpx.Client(trust_env=False, cookies=cookies, timeout=timeout, headers=headers) as client:
        return client.get(stub.session.base_url + f"{BASE}{handler}{suffix}", params=params)


def classes_of(response):
    return [v for hour in response.json()["Data"] for v in hour["Valores"]]


def find(stub, class_id):
    return next(v for v in classes_of(call(stub, "LoadClass")) if str(v["Valor"]["Id"]) == class_id)


def book(stub, class_id):
    return call(stub, "Calendario_Inscribir", class_id)


def cancel(stub, class_id):
    return call(stub, "Calendario_Borrar", class_id)


def test_day_shape(platform):
    a = platform.add_class(DAY, time(17, 30), "Alpha", capacity=6, booked=2)
    b = platform.add_class(DAY, time(9, 0), "Beta")
    c = platform.add_class(DAY, time(17, 30), "Gamma")
    r = call(platform, "LoadClass")
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/json; charset=utf-8"
    data = r.json()["Data"]
    assert [h["Hora"] for h in data] == ["09:00:00", "17:30:00"]
    assert [v["Valor"]["Nombre"] for v in data[1]["Valores"]] == ["Alpha", "Gamma"]
    item = data[1]["Valores"][0]
    assert item["TipoEstado"] == "Inscribible"
    value = item["Valor"]
    assert value["Id"] == int(a) and isinstance(value["Id"], int)
    assert value["Plazas"] == 6
    assert value["HoraComienzo"] == "17:30:00"
    assert len(value["AtletasEntrenando"]) == 2
    assert value["AtletasEnListaDeEspera"] == 0
    assert {b, c} != {a}


def test_other_day_is_empty(platform):
    platform.add_class(DAY, time(9, 0), "Alpha")
    r = call(platform, "LoadClass", day=date(2026, 11, 26))
    assert r.json()["Data"] == []


def test_book_then_cancel(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=4, booked=1)
    assert platform.state_of(cid) == "Inscribible"
    r = book(platform, cid)
    res = r.json()["Res"]
    assert res["EsCorrecto"] is True and res["NeedAdminConfirm"] is False
    assert platform.state_of(cid) == "Borrable"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 2
    assert [v["TipoEstado"] for v in classes_of(r)] == ["Borrable"]
    res = cancel(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is True
    assert platform.state_of(cid) == "Inscribible"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 1


def test_booked_state_counts_the_user(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=4, booked=2, state="Borrable")
    assert platform.state_of(cid) == "Borrable"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 3
    cancel(platform, cid)
    assert platform.state_of(cid) == "Inscribible"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 2


def test_full_class_state_and_rejection(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=2, booked=2)
    assert platform.state_of(cid) == "Avisable"
    res = book(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is False
    assert "NeedAdminConfirm" not in res
    assert platform.state_of(cid) == "Avisable"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 2


def test_cancel_when_not_booked_fails(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    res = cancel(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is False
    assert "NeedAdminConfirm" not in res
    assert platform.state_of(cid) == "Inscribible"


@pytest.mark.parametrize("state", ["Finalizada", "NoPuntuable"])
def test_explicit_state_blocks_both_actions(platform, state):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", state=state)
    assert book(platform, cid).json()["Res"]["EsCorrecto"] is False
    assert cancel(platform, cid).json()["Res"]["EsCorrecto"] is False
    assert platform.state_of(cid) == state


def test_unknown_class_fails(platform):
    assert book(platform, "999").json()["Res"]["EsCorrecto"] is False


def test_fill_and_edit_and_remove(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=3, booked=1)
    platform.fill(cid)
    assert platform.state_of(cid) == "Avisable"
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 3
    platform.edit(cid, time=time(10, 0), activity="Beta", state="Finalizada")
    item = find(platform, cid)
    assert item["Valor"]["Nombre"] == "Beta"
    assert item["Valor"]["HoraComienzo"] == "10:00:00"
    assert item["TipoEstado"] == "Finalizada"
    platform.remove(cid)
    assert classes_of(call(platform, "LoadClass")) == []


def test_fill_when_user_booked(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=3, state="Borrable")
    platform.fill(cid)
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 3
    assert platform.state_of(cid) == "Borrable"


def test_athletes_use_invented_names_and_photos(platform):
    platform.add_class(DAY, time(9, 0), "Alpha", booked=3, state="Borrable")
    athletes = classes_of(call(platform, "LoadClass"))[0]["Valor"]["AtletasEntrenando"]
    assert len(athletes) == 4
    assert all(a["DisplayName"].startswith(("Athlete ", "Test User")) for a in athletes)
    assert all(a["UrlFoto"].startswith("https://photos.invalid/") for a in athletes)
    assert len({a["UrlFoto"] for a in athletes}) == 4


@pytest.mark.parametrize("state", ["Inscribible", "Avisable"])
def test_set_state_without_booking_clears_the_user(platform, state):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=4, booked=1, state="Borrable")
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 2
    platform.edit(cid, state=state)
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 1
    assert platform.state_of(cid) == state
    assert cancel(platform, cid).json()["Res"]["EsCorrecto"] is False


def test_add_class_with_a_free_state_has_no_user(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=4, booked=1, state="Avisable")
    assert len(find(platform, cid)["Valor"]["AtletasEntrenando"]) == 1


def test_path_needs_the_ashx_suffix(platform):
    platform.add_class(DAY, time(9, 0), "Alpha")
    for suffix in ("", ".aspx", ".ASHX"):
        assert call(platform, "LoadClass", suffix=suffix).status_code == 404
    assert platform.requests == []


@pytest.mark.parametrize("headers", [{}, {"X-Requested-With": "other"}])
def test_missing_ajax_header_is_404(platform, headers):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    assert call(platform, "LoadClass", headers=headers).status_code == 404
    assert call(platform, "Calendario_Inscribir", cid, headers=headers).status_code == 404
    assert platform.requests == [] and platform.write_count == 0
    assert platform.state_of(cid) == "Inscribible"


def test_requests_and_write_count(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    call(platform, "LoadClass")
    book(platform, cid)
    cancel(platform, cid)
    assert platform.requests == ["LoadClass", "Calendario_Inscribir", "Calendario_Borrar"]
    assert platform.write_count == 2


def test_wrong_cookie_is_expired(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    r = book_with(platform, cid, cookie="z" * 8)
    assert_expired(r)
    assert platform.state_of(cid) == "Inscribible"
    assert platform.write_count == 1


def book_with(stub, cid, **kw):
    return call(stub, "Calendario_Inscribir", cid, **kw)


def assert_expired(r):
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("text/html")
    assert "401.2 Unauthorized" in r.text


def test_wrong_idu_is_expired_on_read(platform):
    platform.add_class(DAY, time(9, 0), "Alpha")
    assert_expired(call(platform, "LoadClass", idu="0" * 32))


def test_failure_expired_acts_once(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.EXPIRED)
    assert_expired(book(platform, cid))
    assert platform.state_of(cid) == "Inscribible"
    assert book(platform, cid).json()["Res"]["EsCorrecto"] is True
    assert platform.write_count == 2


def test_failure_challenge(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("LoadClass", Failure.CHALLENGE)
    r = call(platform, "LoadClass")
    assert r.status_code == 403
    assert r.headers["cf-mitigated"] == "challenge"
    assert call(platform, "LoadClass").status_code == 200
    assert platform.state_of(cid) == "Inscribible"


def test_failure_reject(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.REJECT)
    res = book(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is False and "NeedAdminConfirm" not in res
    assert platform.state_of(cid) == "Inscribible"
    assert book(platform, cid).json()["Res"]["EsCorrecto"] is True


def test_failure_admin_flag(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.ADMIN_FLAG)
    res = book(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is True and res["NeedAdminConfirm"] is True
    assert platform.state_of(cid) == "Borrable"


def test_failure_admin_reject(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.ADMIN_REJECT)
    res = book(platform, cid).json()["Res"]
    assert res == {"EsCorrecto": False, "NeedAdminConfirm": True}
    assert platform.state_of(cid) == "Inscribible"


def test_failure_false_success(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.FALSE_SUCCESS)
    res = book(platform, cid).json()["Res"]
    assert res["EsCorrecto"] is True and res["NeedAdminConfirm"] is False
    assert platform.state_of(cid) == "Inscribible"


def test_failure_bad_json_on_write_applies(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.BAD_JSON)
    r = book(platform, cid)
    assert r.status_code == 200
    assert r.headers["content-type"] == "text/json; charset=utf-8"
    with pytest.raises(json.JSONDecodeError):
        r.json()
    assert platform.state_of(cid) == "Borrable"


def test_failure_bad_json_on_read_changes_nothing(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("LoadClass", Failure.BAD_JSON)
    with pytest.raises(json.JSONDecodeError):
        call(platform, "LoadClass").json()
    assert platform.state_of(cid) == "Inscribible"
    assert call(platform, "LoadClass").json()["Data"]


def test_drop_before_leaves_state(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.DROP_BEFORE)
    with pytest.raises(httpx.TransportError):
        book(platform, cid)
    assert platform.state_of(cid) == "Inscribible"
    assert platform.write_count == 1


def test_drop_after_changes_state(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.DROP_AFTER)
    with pytest.raises(httpx.TransportError):
        book(platform, cid)
    assert platform.state_of(cid) == "Borrable"
    assert platform.write_count == 1


def test_hang_after_changes_state_and_delays(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.HANG_AFTER)
    with pytest.raises(httpx.ReadTimeout):
        call(platform, "Calendario_Inscribir", cid, timeout=0.05)
    assert platform.state_of(cid) == "Borrable"
    assert platform.write_count == 1


def test_hang_after_replies_late(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("Calendario_Inscribir", Failure.HANG_AFTER)
    start = clock.monotonic()
    assert book(platform, cid).json()["Res"]["EsCorrecto"] is True
    assert clock.monotonic() - start >= 0.9


def test_exit_is_quick_while_a_reply_hangs():
    stub = StubServer()
    with stub:
        cid = stub.add_class(DAY, time(9, 0), "Alpha")
        stub.fail_next("Calendario_Inscribir", Failure.HANG_AFTER)
        with pytest.raises(httpx.ReadTimeout):
            call(stub, "Calendario_Inscribir", cid, timeout=0.05)
        start = clock.monotonic()
    assert clock.monotonic() - start < 0.5


def test_each_failure_acts_once_in_order(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.fail_next("LoadClass", Failure.EXPIRED)
    platform.fail_next("LoadClass", Failure.CHALLENGE)
    assert_expired(call(platform, "LoadClass"))
    assert call(platform, "LoadClass").status_code == 403
    assert call(platform, "LoadClass").status_code == 200
    assert platform.state_of(cid) == "Inscribible"


def test_fail_next_rejects_unknown_handler(platform):
    with pytest.raises(ValueError):
        platform.fail_next("Other", Failure.REJECT)


def test_before_write_runs_before_evaluation(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha", capacity=2, booked=1)
    seen = []
    platform.before_write(lambda: (seen.append(platform.state_of(cid)), platform.fill(cid)))
    res = book(platform, cid).json()["Res"]
    assert seen == ["Inscribible"]
    assert res["EsCorrecto"] is False
    assert platform.state_of(cid) == "Avisable"
    book(platform, cid)
    assert seen == ["Inscribible"]


def test_after_write_runs_after_evaluation(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    seen = []
    platform.after_write(lambda: (seen.append(platform.state_of(cid)), platform.edit(cid, state="Finalizada")))
    assert book(platform, cid).json()["Res"]["EsCorrecto"] is True
    assert seen == ["Borrable"]
    assert platform.state_of(cid) == "Finalizada"


def test_hooks_run_with_queued_failure(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    seen = []
    platform.before_write(lambda: seen.append("before"))
    platform.after_write(lambda: seen.append("after"))
    platform.fail_next("Calendario_Inscribir", Failure.REJECT)
    book(platform, cid)
    assert seen == ["before", "after"]


@pytest.mark.parametrize("failure", [Failure.EXPIRED, Failure.CHALLENGE])
def test_hooks_skip_expired_and_challenge(platform, failure):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    seen = []
    platform.before_write(lambda: seen.append("before"))
    platform.after_write(lambda: seen.append("after"))
    platform.fail_next("Calendario_Inscribir", failure)
    book(platform, cid)
    assert seen == []


def test_after_hook_runs_on_drop_before(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    platform.after_write(lambda: platform.edit(cid, state="Finalizada"))
    platform.fail_next("Calendario_Inscribir", Failure.DROP_BEFORE)
    with pytest.raises(httpx.TransportError):
        book(platform, cid)
    assert platform.state_of(cid) == "Finalizada"


def test_reset_clears_everything(platform):
    cid = platform.add_class(DAY, time(9, 0), "Alpha")
    book(platform, cid)
    platform.fail_next("LoadClass", Failure.EXPIRED)
    platform.before_write(lambda: None)
    platform.reset()
    assert platform.write_count == 0 and platform.requests == []
    r = call(platform, "LoadClass")
    assert r.status_code == 200 and r.json()["Data"] == []
    with pytest.raises(KeyError):
        platform.state_of(cid)


def test_session_values_are_invented(platform):
    s = platform.session
    assert s.base_url.startswith("http://127.0.0.1:")
    assert len(s.idu) == 32


def test_write_with_another_day_fails(platform):
    class_id = platform.add_class(date(2026, 11, 25), time(17, 30), "CrossFit")
    params = {"id": class_id, "ticks": 0, "idu": platform.session.idu, "connectionId": ""}
    cookies = {"Cookie": f".WBAuth={platform.session.auth}", **AJAX}
    url = f"{platform.session.base_url}/athlete/handlers/Calendario_Inscribir.ashx"
    reply = httpx.get(url, params=params, headers=cookies, trust_env=False).json()
    assert reply["Res"] == {"EsCorrecto": False}
    assert platform.state_of(class_id) == "Inscribible"


def test_hook_errors_reach_the_test():
    with pytest.raises(ZeroDivisionError):
        with StubServer() as stub:
            stub.before_write(lambda: 1 / 0)
            params = {"idu": stub.session.idu}
            cookies = {"Cookie": f".WBAuth={stub.session.auth}", **AJAX}
            url = f"{stub.session.base_url}/athlete/handlers/Calendario_Inscribir.ashx"
            httpx.get(url, params=params, headers=cookies, trust_env=False)


def raw_write(stub, handler, class_id, **extra):
    return call(stub, handler, class_id, **extra).json()


def test_late_cancel_without_confirm_changes_nothing(platform):
    cid = platform.add_class(DAY, time(17, 30), "CrossFit", state="Borrable", late=True)
    response = call(platform, CANCEL, cid, l="1")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/json")
    assert response.text == '{"NeedConfirm": true}'
    assert platform.state_of(cid) == "Borrable"


def test_late_cancel_with_confirm_cancels(platform):
    cid = platform.add_class(DAY, time(17, 30), "CrossFit", state="Borrable", late=True)
    body = raw_write(platform, CANCEL, cid, l="1", confirm="1")
    assert body["Res"]["EsCorrecto"] is True and platform.state_of(cid) == "Inscribible"


def test_need_confirm_failure(platform):
    cid = platform.add_class(DAY, time(17, 30), "CrossFit")
    platform.fail_next(BOOK, Failure.NEED_CONFIRM)
    assert raw_write(platform, BOOK, cid) == {"NeedConfirm": True}
    assert platform.state_of(cid) == "Inscribible"


def test_need_confirm_text_failure(platform):
    cid = platform.add_class(DAY, time(17, 30), "CrossFit")
    platform.fail_next(BOOK, Failure.NEED_CONFIRM_TEXT)
    assert raw_write(platform, BOOK, cid) == {"NeedConfirm": "yes"}
    assert platform.state_of(cid) == "Inscribible"


def test_write_params_recorded(platform):
    cid = platform.add_class(DAY, time(17, 30), "CrossFit", state="Borrable")
    raw_write(platform, CANCEL, cid, l="1")
    assert platform.write_params[-1]["l"] == "1" and "confirm" not in platform.write_params[-1]
    assert platform.write_params[-1]["connectionId"] == ""
    assert len(platform.write_params) == platform.write_count


def services(stub, id=None, cookie=None, headers=AJAX):
    params = {"id": id or stub.session.idu}
    cookies = {".WBAuth": cookie or stub.session.auth}
    with httpx.Client(trust_env=False, cookies=cookies, timeout=5.0, headers=headers) as client:
        return client.get(stub.session.base_url + SERVICES_PATH, params=params)


def test_services_lists_booked_waiting_listed_and_ghost(platform):
    booked = platform.add_class(DAY, time(13, 30), "Alpha", state="Borrable")
    waiting = platform.add_class(date(2026, 11, 27), time(17, 30), "Beta", capacity=1, booked=1, waiting=True)
    past = platform.add_class(date(2026, 11, 24), time(9, 0), "Gamma", state="NoPuntuable")
    platform.listed(past)
    platform.listed(booked)
    ghost = platform.add_ghost_booking(date(2026, 11, 23), time(21, 30))
    r = services(platform)
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/json; charset=utf-8"
    body = r.json()
    ids = [c["Id"] for day in body["Reservas"] for c in day["Clases"]]
    assert sorted(ids) == sorted(int(i) for i in (booked, past, ghost))
    assert len(ids) == 3
    assert [c["Id"] for day in body["Espera"] for c in day["Clases"]] == [int(waiting)]
    assert body["Desde"] == int(datetime(2026, 10, 26, tzinfo=UTC).timestamp())
    assert body["Hasta"] == int(datetime(2026, 12, 6, tzinfo=UTC).timestamp())
    assert body["BonosFechaFin"] == int(datetime(2026, 11, 28, tzinfo=UTC).timestamp())
    assert body["Bonos"] == 2.0
    first = body["Reservas"][0]["Clases"][0]
    assert set(first) == {"Id", "IdTipoEntrenamiento", "TipoReserva", "Perdida", "Borrada", "Hora", "Puntuacion"}
    assert first["Hora"] == "13:30:00"


def test_services_needs_cookie_and_idu(platform):
    for response in (services(platform, id="f" * 32), services(platform, cookie="b" * 40)):
        assert response.status_code == 200
        assert "401.2" in response.text


def test_services_needs_ajax_header(platform):
    assert services(platform, headers={}).status_code == 404


def test_services_is_not_a_write(platform):
    services(platform)
    assert platform.write_count == 0
    assert platform.requests == [SERVICES]
    assert platform.services_params == [{"id": platform.session.idu}]


def test_services_failure_challenge(platform):
    platform.fail_next(SERVICES, Failure.CHALLENGE)
    r = services(platform)
    assert r.status_code == 403
    assert r.headers["cf-mitigated"] == "challenge"
