"""Tests for unpublished days and booking-opening countdowns."""

import io
import json
from datetime import UTC, date, datetime, time

import pytest

from wodbuster_cli import cli, login as platform_login
from wodbuster_cli.client import MAX_OPENS_IN_SECONDS, WodBusterClient
from wodbuster_cli.errors import UnexpectedResponse
from wodbuster_cli.models import Action, Outcome
from wodbuster_cli.service import BookingService

DAY = date(2026, 11, 30)
AT = time(17, 30)
NOW = datetime(2026, 11, 26, 11, 58, 26, 226000, tzinfo=UTC)  # 12:58:26.226+01:00


def env_of(platform, **extra):
    s = platform.session
    return {"WODBUSTER_BASE_URL": s.base_url, "WODBUSTER_WBAUTH": s.auth,
            "WODBUSTER_IDU": s.idu, **extra}


def run_cli(argv, env, now=lambda: NOW, **extra):
    out, err = io.StringIO(), io.StringIO()
    code = cli.main(argv, env, out, err, io.StringIO(""), now, **extra)
    return code, out.getvalue(), err.getvalue()


def one_json(text):
    assert text.endswith("\n") and text.count("\n") == 1
    return json.loads(text)


# --- Client parsing ---


@pytest.mark.parametrize("raw, expected", [
    (286293.7740119, 286293.7740119),
    (120, 120.0),
    (0.4, 0.4),
    (0, None),
    (0.0, None),
    (-271201.569, None),
    (-10**400, None),
    (None, None),
])
def test_load_day_opening_values(platform, raw, expected):
    platform.set_day_opening(DAY, raw)
    with WodBusterClient(platform.session) as client:
        loaded = client.load_day_opening(DAY)
    assert loaded.classes == ()
    assert loaded.opens_in == expected


def test_load_day_opening_absent_field(platform):
    with WodBusterClient(platform.session) as client:
        loaded = client.load_day_opening(DAY)
    assert loaded.classes == ()
    assert loaded.opens_in is None


@pytest.mark.parametrize("bad", [True, False, "286293.7", "10", [], {}, MAX_OPENS_IN_SECONDS + 1, 10**400])
def test_load_day_opening_rejects_invalid_values(platform, bad):
    platform.set_day_opening(DAY, bad)
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.load_day_opening(DAY)


def test_load_day_opening_ignores_countdown_when_classes_present(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.set_day_opening(DAY, 3600.0)
    with WodBusterClient(platform.session) as client:
        loaded = client.load_day_opening(DAY)
    assert len(loaded.classes) == 1
    assert loaded.opens_in is None


def test_load_day_opening_rejects_invalid_type_even_when_classes_present(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.set_day_opening(DAY, "bad")
    with WodBusterClient(platform.session) as client:
        with pytest.raises(UnexpectedResponse):
            client.load_day_opening(DAY)


@pytest.mark.parametrize("no_classes", ["SinHorario", None, 1])
def test_load_day_opening_ignores_countdown_when_tipo_no_clases_non_empty(platform, no_classes):
    platform.set_day_opening(DAY, 3600.0, no_classes=no_classes)
    with WodBusterClient(platform.session) as client:
        loaded = client.load_day_opening(DAY)
    assert loaded.classes == ()
    assert loaded.opens_in is None


# --- Isolation (F1): invalid SegundosHastaPublicacion must not break other paths ---


def test_invalid_countdown_does_not_break_auth_login(platform):
    platform.set_day_opening(DAY, "not-a-number")
    saved = platform_login.login(
        "demo.wodbuster.com", "user@example.invalid", "secret", True,
        today=DAY, endpoints=platform.login_endpoints(),
    )
    assert saved.session.idu == platform.session.idu


def test_invalid_countdown_does_not_break_bookings(platform):
    cid = platform.add_class(DAY, AT, "CrossFit", state="Borrable")
    platform.listed(cid)
    platform.set_day_opening(DAY, True)
    with WodBusterClient(platform.session) as client:
        _, listed = BookingService(client).bookings()
    assert len(listed) == 1 and listed[0].activity == "CrossFit"


def test_invalid_countdown_does_not_break_post_write_verification(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.after_write(lambda: platform.set_day_opening(DAY, "bad-after-write"))
    with WodBusterClient(platform.session) as client:
        result = BookingService(client).book(DAY, "Monday", AT, "CrossFit")
    assert result.outcome is Outcome.DONE
    assert platform.write_count == 1


# --- Service rules ---


@pytest.mark.parametrize("method, action", [
    ("book", Action.BOOK),
    ("cancel", Action.CANCEL),
    ("join", Action.JOIN),
    ("leave", Action.LEAVE),
])
def test_service_not_published_all_four_writes(platform, method, action):
    platform.set_day_opening(DAY, 286293.774)
    with WodBusterClient(platform.session) as client:
        result = getattr(BookingService(client), method)(DAY, "Monday", AT, "Rookies")
    assert result.outcome is Outcome.NOT_PUBLISHED
    assert result.action is action
    assert result.gym_class is None
    assert result.alternatives == ()
    assert result.opens_in == 286293.774
    assert result.message == "The schedule for this day is not published yet: Rookies, Monday 2026-11-30 17:30."
    assert platform.write_count == 0


def test_service_date_mismatch_wins_over_not_published_without_requests(platform):
    platform.set_day_opening(DAY, 3600.0)
    with WodBusterClient(platform.session) as client:
        result = BookingService(client).book(DAY, "Tuesday", AT, "Rookies")
    assert result.outcome is Outcome.DATE_MISMATCH
    assert result.opens_in is None
    assert platform.requests == []


def test_service_non_string_activity_wins_over_not_published_without_requests(platform):
    platform.set_day_opening(DAY, 3600.0)
    with WodBusterClient(platform.session) as client:
        result = BookingService(client).book(DAY, "Monday", AT, 123)  # type: ignore[arg-type]
    assert result.outcome is Outcome.NO_MATCH
    assert result.opens_in is None
    assert platform.requests == []


def test_service_non_empty_day_with_countdown_does_not_short_circuit(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.set_day_opening(DAY, 3600.0)
    with WodBusterClient(platform.session) as client:
        result = BookingService(client).book(DAY, "Monday", AT, "CrossFit")
    assert result.outcome is Outcome.DONE
    assert result.opens_in is None
    assert platform.write_count == 1


@pytest.mark.parametrize("raw, include", [
    (0.0, True),
    (-10.5, True),
    (None, True),
    (None, False),
])
def test_service_empty_day_without_positive_countdown_stays_no_match(platform, raw, include):
    platform.set_day_opening(DAY, raw, include_opens_in=include)
    with WodBusterClient(platform.session) as client:
        result = BookingService(client).book(DAY, "Monday", AT, "Rookies")
    assert result.outcome is Outcome.NO_MATCH
    assert result.opens_in is None
    assert platform.write_count == 0


# --- CLI JSON, timezone, rounding, DST, clock ---


def test_cli_list_unpublished_day(platform):
    platform.set_day_opening(DAY, 286293.774)
    code, out, err = run_cli(["list", "2026-11-30"], env_of(platform))
    body = one_json(out)
    assert code == 0 and err == ""
    assert body == {
        "today": "2026-11-26",
        "date": "2026-11-30",
        "classes": [],
        "opens_at": "2026-11-29T20:30:00+01:00",
        "opens_in_seconds": 286294,
    }


def test_cli_list_published_day_with_positive_countdown_returns_null(platform):
    platform.add_class(DAY, AT, "CrossFit")
    platform.set_day_opening(DAY, 3600.0)
    code, out, err = run_cli(["list", "2026-11-30"], env_of(platform))
    body = one_json(out)
    assert code == 0 and err == ""
    assert len(body["classes"]) == 1
    assert body["opens_at"] is None and body["opens_in_seconds"] is None


def test_cli_list_subsecond_ceiling_and_custom_tz(platform):
    platform.set_day_opening(DAY, 0.4)
    fixed = datetime(2026, 11, 29, 19, 29, 59, 500000, tzinfo=UTC)
    code, out, _ = run_cli(["list", "2026-11-30"], env_of(platform, WODBUSTER_TZ="UTC"), now=lambda: fixed)
    body = one_json(out)
    assert code == 0
    # 19:29:59.500 + 0.4s = 19:29:59.900 -> ceiling to whole second = 19:30:00
    assert body["opens_at"] == "2026-11-29T19:30:00+00:00"
    assert body["opens_in_seconds"] == 1


def test_cli_list_dst_spring_forward_in_madrid(platform):
    # 2026-03-29 01:00 UTC is when Europe/Madrid springs forward from +01:00 to +02:00.
    before_dst = datetime(2026, 3, 28, 22, 0, 0, tzinfo=UTC)  # 2026-03-28T23:00:00+01:00
    platform.set_day_opening(date(2026, 3, 30), 18000.0)  # +5 hours -> 03:00 UTC = 05:00+02:00
    code, out, _ = run_cli(["list", "2026-03-30"], env_of(platform), now=lambda: before_dst)
    body = one_json(out)
    assert code == 0
    assert body["today"] == "2026-03-28"
    assert body["opens_at"] == "2026-03-29T05:00:00+02:00"
    assert body["opens_in_seconds"] == 18000


def test_cli_list_reads_clock_after_request_for_opens_at(platform):
    platform.set_day_opening(DAY, 60.0)
    ticks = iter([
        datetime(2026, 11, 26, 22, 59, 59, tzinfo=UTC),  # moment before request (23:59:59+01 -> today 11-26)
        datetime(2026, 11, 26, 23, 0, 2, tzinfo=UTC),    # observed after request (00:00:02+01)
    ])
    code, out, _ = run_cli(["list", "2026-11-30"], env_of(platform), now=lambda: next(ticks))
    body = one_json(out)
    assert code == 0
    assert body["today"] == "2026-11-26"
    assert body["opens_at"] == "2026-11-27T00:01:02+01:00"
    assert body["opens_in_seconds"] == 60


@pytest.mark.parametrize("argv, action", [
    (["book", "2026-11-30", "Monday", "17:30", "Rookies"], "book"),
    (["cancel", "2026-11-30", "Monday", "17:30", "Rookies"], "cancel"),
    (["waitlist", "join", "2026-11-30", "Monday", "17:30", "Rookies"], "waitlist_join"),
    (["waitlist", "leave", "2026-11-30", "Monday", "17:30", "Rookies"], "waitlist_leave"),
])
def test_cli_writes_not_published(platform, argv, action):
    platform.set_day_opening(DAY, 286293.774)
    code, out, err = run_cli(argv, env_of(platform))
    body = one_json(out)
    assert code == 1 and err == ""
    assert body == {
        "outcome": "not_published",
        "action": action,
        "message": "The schedule for this day is not published yet: Rookies, Monday 2026-11-30 17:30.",
        "class": None,
        "alternatives": [],
        "opens_at": "2026-11-29T20:30:00+01:00",
        "opens_in_seconds": 286294,
    }
    assert platform.write_count == 0


def test_help_mentions_not_published_and_opens_at(platform):
    code, out, err = run_cli(["--help"], env_of(platform))
    assert code == 0 and err == ""
    assert "not_published" in out
    assert "opens_at" in out
    assert "opens_in_seconds" in out
