from datetime import date, time

import pytest

from wodbuster_cli.matching import Match, find, normalise
from wodbuster_cli.models import GymClass, Outcome

DAY = date(2026, 11, 25)


def gym(id, at, activity):
    return GymClass(id, DAY, at, activity, 10, 0, "Inscribible")


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Rookies*", "rookies"),
        ("Rookies *", "rookies"),
        ("Hyrox.", "hyrox"),
        ("HYROX", "hyrox"),
        ("Halterofília ", "halterofilia"),
        ("  CrossFit", "crossfit"),
        ("Cross Fit", "cross fit"),
        ("", ""),
    ],
)
def test_normalise(raw, expected):
    assert normalise(raw) == expected


def test_stars_equal_plain_name():
    classes = [gym("1", time(17, 30), "Rookies*")]
    assert find(classes, time(17, 30), "Rookies *").gym_class is classes[0]
    assert find(classes, time(17, 30), "rookies").gym_class is classes[0]


def test_only_hour_and_minute_compare():
    classes = [gym("1", time(17, 30), "Hyrox.")]
    assert find(classes, time(17, 30, 20), "HYROX").gym_class is classes[0]
    assert find(classes, time(17, 31), "HYROX").outcome is Outcome.NO_MATCH


def test_accent_and_case_equal():
    classes = [gym("1", time(9, 0), "Halterofília ")]
    assert find(classes, time(9, 0), "halterofilia").gym_class is classes[0]


def test_name_that_contains_another_does_not_match():
    classes = [gym("1", time(18, 0), "CrossFit Kids")]
    match = find(classes, time(18, 0), "CrossFit")
    assert match.gym_class is None
    assert match.outcome is Outcome.NO_MATCH
    assert match.alternatives == (classes[0],)
    assert find(classes, time(18, 0), "CrossFit Kids Extra").outcome is Outcome.NO_MATCH


def test_lone_class_at_the_time_with_another_name_is_not_a_match():
    classes = [gym("1", time(17, 30), "Rookies")]
    match = find(classes, time(17, 30), "CrossFit")
    assert match == Match(None, Outcome.NO_MATCH, (classes[0],))


def test_empty_activity_is_no_match():
    classes = [gym("1", time(9, 0), ""), gym("2", time(9, 0), "*"), gym("3", time(10, 0), "A")]
    for text in ("", " ", "*", "."):
        match = find(classes, time(9, 0), text)
        assert match.gym_class is None
        assert match.outcome is Outcome.NO_MATCH
        assert match.alternatives == (classes[0], classes[1])
    assert find(classes, time(11, 0), "").alternatives == ()


def test_leading_star_does_not_match():
    classes = [gym("1", time(9, 0), "Rookies")]
    match = find(classes, time(9, 0), "*Rookies")
    assert match.gym_class is None
    assert match.outcome is Outcome.NO_MATCH
    assert match.alternatives == (classes[0],)
    assert find([gym("2", time(9, 0), "*Rookies")], time(9, 0), "Rookies").gym_class is None


def test_casefold_equates_sharp_s_and_ss():
    classes = [gym("1", time(9, 0), "Stra\u00dfe")]
    assert normalise("Stra\u00dfe") == normalise("STRASSE") == "strasse"
    assert find(classes, time(9, 0), "STRASSE").gym_class is classes[0]


def test_no_match_lists_same_time_and_same_name_once_in_order():
    a = gym("1", time(9, 0), "Alpha")
    b = gym("2", time(10, 0), "Beta")
    c = gym("3", time(10, 0), "Gamma")
    d = gym("4", time(11, 0), "Beta")
    e = gym("5", time(12, 0), "Delta")
    match = find([a, b, c, d, e], time(9, 0), "Beta")
    assert match.outcome is Outcome.NO_MATCH
    assert match.alternatives == (a, b, d)
    match = find([a, b, c, d, e], time(10, 0), "Zeta")
    assert match.alternatives == (b, c)


def test_same_name_at_another_time_does_not_block_the_match():
    a = gym("1", time(9, 0), "Alpha")
    b = gym("2", time(9, 30), "Beta")
    c = gym("3", time(9, 0), "Beta")
    match = find([a, b, c], time(9, 0), "Beta")
    assert match.gym_class is c


def test_unique_match_has_no_outcome():
    classes = [gym("1", time(9, 0), "Alpha"), gym("2", time(9, 0), "Beta")]
    match = find(classes, time(9, 0), "beta")
    assert match == Match(classes[1], None, ())


def test_two_identical_classes_are_ambiguous():
    a = gym("1", time(9, 0), "Alpha")
    b = gym("2", time(9, 0), "alpha*")
    c = gym("3", time(10, 0), "Alpha")
    match = find([a, b, c], time(9, 0), "Alpha")
    assert match.gym_class is None
    assert match.outcome is Outcome.AMBIGUOUS
    assert match.alternatives == (a, b)


def test_empty_schedule():
    assert find([], time(9, 0), "Alpha") == Match(None, Outcome.NO_MATCH, ())
