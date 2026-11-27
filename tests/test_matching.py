from datetime import date, time

import pytest

from wodbuster_cli.matching import Match, find, normalise, select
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
        ("Hyrox-", "hyrox"),
        ("*Rookies", "rookies"),
        ("Cross - Fit", "cross fit"),
        ("CrossFit (Kids)", "crossfit kids"),
        ("\u00a1Hyrox! \U0001f525", "hyrox"),
        ("Open_Box", "open box"),
        ("* - .", ""),
        ("\u2122", ""),
        ("\u2116 \u24b6", ""),
        ("CrossFit\u2122", "crossfit"),
        ("Cross\u034fFit", "crossfit"),
        ("WOD1\ufe0f\u20e3", "wod1"),
        ("1\u00ba \ufb01t", "1o fit"),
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


def test_symbols_do_not_matter():
    classes = [gym("1", time(9, 0), "Hyrox-"), gym("2", time(9, 0), "*Rookies")]
    assert find(classes, time(9, 0), "hyrox").gym_class is classes[0]
    assert find(classes, time(9, 0), "Rookies").gym_class is classes[1]


def test_exact_text_wins_over_another_name_with_symbols():
    classes = [gym("1", time(9, 0), "Hyrox"), gym("2", time(9, 0), "Hyrox-")]
    assert find(classes, time(9, 0), "Hyrox").gym_class is classes[0]
    assert find(classes, time(9, 0), "Hyrox-").gym_class is classes[1]
    match = find(classes, time(9, 0), "hyrox")
    assert match == Match(None, Outcome.AMBIGUOUS, tuple(classes))


def test_exact_text_at_another_time_does_not_count():
    classes = [gym("1", time(9, 0), "Hyrox"), gym("2", time(10, 0), "Hyrox-")]
    assert find(classes, time(9, 0), "Hyrox-").gym_class is classes[0]


def test_two_classes_with_the_exact_text_are_ambiguous():
    classes = [gym("1", time(9, 0), "Hyrox-"), gym("2", time(9, 0), "Hyrox-"), gym("3", time(9, 0), "Hyrox")]
    assert find(classes, time(9, 0), "Hyrox-") == Match(None, Outcome.AMBIGUOUS, (classes[0], classes[1]))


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
    match = find([a, b, c], time(9, 0), "ALPHA")
    assert match.gym_class is None
    assert match.outcome is Outcome.AMBIGUOUS
    assert match.alternatives == (a, b)


def test_empty_schedule():
    assert find([], time(9, 0), "Alpha") == Match(None, Outcome.NO_MATCH, ())


# --- select ---


def test_select_exact_beats_normalised_globally():
    names = [("board sport",), ("Board Sport",), ("BOARD SPORT",)]
    assert select(names, "Board Sport") == (1,)


def test_select_normalised_when_no_exact():
    assert select([("Free Training",), ("Board Sport",)], "board sport") == (1,)


def test_select_symbols_match_by_normalisation():
    assert select([("Hyrox.",), ("CrossFit",)], "Hyrox") == (0,)


def test_select_no_substring():
    assert select([("Open Box",)], "Box") == ()


def test_select_keeps_order_of_several_indexes():
    names = [("Board Sport",), ("Other",), ("Board Sport.", "Board Sport"), ("Board Sport",)]
    assert select(names, "Board Sport") == (0, 2, 3)


def test_select_empty_tuples_never_match():
    assert select([(), ("Board Sport",), ()], "Board Sport") == (1,)
    assert select([()], "x") == ()


def test_select_empty_normalised_activity_gives_nothing():
    assert select([("---",), ("",)], "---") == ()
    assert select([("",)], "") == ()
