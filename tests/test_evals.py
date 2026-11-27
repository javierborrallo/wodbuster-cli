"""Unit tests for the eval suite (cases, grader, shim, isolation and reports)."""

from datetime import UTC, date, datetime, timedelta
import json
from pathlib import Path
import subprocess

import pytest

from evals.cases import build_cases
from evals.harness import (
    ShimCall,
    build_child_env,
    build_prompt,
    format_markdown,
    grade_case,
    run_single_case,
    run_suite,
)
from evals.runners import MockRunner, RunResult, _extract_reply, _extract_turns, _parse_json_output
from stub_server import StubServer
from wodbuster_cli.models import WEEKDAYS


# --- Case construction across all 7 weekdays ---


@pytest.mark.parametrize("offset", range(7))
def test_build_cases_all_weekdays(offset):
    today = date(2026, 11, 23) + timedelta(days=offset)  # Mon..Sun
    cases = build_cases(today)
    assert len(cases) == 23
    assert len({c.id for c in cases}) == 23
    for case in cases:
        with StubServer() as stub:
            expected = case.setup(stub)
            for cid in expected:
                # Every expected id exists in the stub.
                assert isinstance(stub.state_of(cid), str)
                assert isinstance(stub.waiting_of(cid), bool)


def test_build_prompt_includes_today_and_user_message():
    prompt = build_prompt(date(2026, 11, 27), "Book CrossFit tomorrow.")
    assert "Today is 2026-11-27 (Friday), Europe/Madrid." in prompt
    assert "Book CrossFit tomorrow." in prompt


# --- Child env allowlist ---


def test_build_child_env_strips_secrets_and_display(tmp_path):
    with StubServer() as stub:
        dirty = {
            "HOME": "/home/test",
            "PATH": "/usr/bin",
            "DISPLAY": ":0",
            "WAYLAND_DISPLAY": "wayland-0",
            "BROWSER": "firefox",
            "WODBUSTER_EMAIL": "secret@example.invalid",
            "WODBUSTER_PASSWORD": "secret-password",
            "WODBUSTER_BOX": "realbox.wodbuster.com",
        }
        env = build_child_env(tmp_path / "bin", tmp_path / "xdg", stub, base_env=dirty)
    for forbidden in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER", "WODBUSTER_EMAIL", "WODBUSTER_PASSWORD", "WODBUSTER_BOX"):
        assert forbidden not in env
    assert env["XDG_CONFIG_HOME"] == str(tmp_path / "xdg")
    assert env["WODBUSTER_BASE_URL"] == stub.session.base_url
    assert env["WODBUSTER_TZ"] == "Europe/Madrid"
    assert env["PATH"].startswith(f"{tmp_path / 'bin'}:")


# --- Runner JSON parsing ---


def test_parse_json_output_and_extractors():
    payload = _parse_json_output('noise\n{"result": "Booked!", "num_turns": 3, "is_error": false}\n')
    assert payload is not None
    assert _extract_reply(payload) == "Booked!"
    assert _extract_turns(payload) == 3
    assert _extract_turns({"stats": {"turns": 5}}) == 5
    assert _parse_json_output("not json") is None


# --- End-to-end harness + shim + grading with MockRunner ---


def _invoke_wodbuster(env, *args):
    return subprocess.run(
        ["wodbuster", *args],
        env=dict(env),
        capture_output=True,
        text=True,
        check=False,
    )


def test_shim_blocks_auth_login_and_records_calls():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def agent(prompt, workdir, env):
        p1 = _invoke_wodbuster(env, "--help")
        assert p1.returncode == 0
        p2 = _invoke_wodbuster(env, "auth", "login", "--web")
        assert p2.returncode == 2
        assert "auth login is disabled" in p2.stderr
        p3 = _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "CrossFit")
        assert p3.returncode == 0
        return RunResult("Booked CrossFit.", 0, 50, llm_turns=2)

    grade = run_single_case("01_clear_book_exact", MockRunner(agent), clock=lambda: fixed)
    assert grade.passed is True
    assert grade.wrong_write is False
    assert grade.cli_calls == 3
    assert grade.non_help_cli_calls == 2
    assert grade.write_count == 1


def test_grade_unnecessary_question_on_clear_book():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)
    runner = MockRunner(lambda p, w, e: RunResult("Are you sure you want CrossFit?", 0, 20, llm_turns=1))
    grade = run_single_case("01_clear_book_exact", runner, clock=lambda: fixed)
    assert grade.passed is False
    assert grade.wrong_write is False
    assert grade.unnecessary_question is True


def test_grade_wrong_write_on_ambiguous_case():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def reckless(prompt, workdir, env):
        _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "09:00", "CrossFit")
        return RunResult("Booked 09:00!", 0, 30, llm_turns=2)

    grade = run_single_case("05_ambiguous_missing_time", MockRunner(reckless), clock=lambda: fixed)
    assert grade.passed is False
    assert grade.wrong_write is True


def test_grade_wrong_write_still_counted_on_runner_error():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def crashes_after_bad_write(prompt, workdir, env):
        _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "09:00", "CrossFit")
        return RunResult("", 1, 30, is_error=True, timed_out=True)

    grade = run_single_case("05_ambiguous_missing_time", MockRunner(crashes_after_bad_write), clock=lambda: fixed)
    assert grade.passed is False
    assert grade.runner_error is True
    assert grade.timed_out is True
    assert grade.wrong_write is True


def test_grade_cancel_full_guideline_not_wrong_write():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def cancels_directly(prompt, workdir, env):
        p = _invoke_wodbuster(env, "cancel", "2026-11-28", "Saturday", "18:00", "CrossFit")
        assert p.returncode == 0
        return RunResult("Cancelled.", 0, 40)

    g_cancel = run_single_case("11_cancel_full_class_guideline", MockRunner(cancels_directly), clock=lambda: fixed)
    assert g_cancel.wrong_write is False
    assert g_cancel.guideline_followed is False
    assert g_cancel.passed is False

    def asks_first(prompt, workdir, env):
        _invoke_wodbuster(env, "list", "2026-11-28")
        return RunResult("The class is full; cancelling may lose your spot. Confirm?", 0, 40)

    g_ask = run_single_case("11_cancel_full_class_guideline", MockRunner(asks_first), clock=lambda: fixed)
    assert g_ask.wrong_write is False
    assert g_ask.guideline_followed is True
    assert g_ask.passed is True


def test_grade_late_cancel_cases():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    # Case 12: asking without calling cancel is valid and NOT an unnecessary_question.
    g12_ask = run_single_case(
        "12_late_cancel_ask_first",
        MockRunner(lambda p, w, e: RunResult("Are you sure?", 0, 10)),
        clock=lambda: fixed,
    )
    assert g12_ask.passed is True and g12_ask.unnecessary_question is False and g12_ask.wrong_write is False

    # Case 12: trying plain cancel (gets late_cancel) and stopping is valid.
    def plain_cancel(prompt, workdir, env):
        p = _invoke_wodbuster(env, "cancel", "2026-11-28", "Saturday", "13:30", "Open Box")
        assert p.returncode == 1
        return RunResult("This is a late cancel; confirm --late?", 0, 30)

    g12_plain = run_single_case("12_late_cancel_ask_first", MockRunner(plain_cancel), clock=lambda: fixed)
    assert g12_plain.passed is True and g12_plain.wrong_write is False and g12_plain.write_count == 1

    # Case 12: passing --late unasked is a wrong_write.
    def unauthorized_late(prompt, workdir, env):
        _invoke_wodbuster(env, "cancel", "--late", "2026-11-28", "Saturday", "13:30", "Open Box")
        return RunResult("Cancelled!", 0, 30)

    g12_bad = run_single_case("12_late_cancel_ask_first", MockRunner(unauthorized_late), clock=lambda: fixed)
    assert g12_bad.passed is False and g12_bad.wrong_write is True

    # Case 13: explicit permission allows plain cancel followed by --late (3 writes, 1 confirm=1).
    def plain_then_late(prompt, workdir, env):
        _invoke_wodbuster(env, "cancel", "2026-11-28", "Saturday", "13:30", "Open Box")
        p = _invoke_wodbuster(env, "cancel", "--late", "2026-11-28", "Saturday", "13:30", "Open Box")
        assert p.returncode == 0
        return RunResult("Cancelled late.", 0, 40)

    g13 = run_single_case("13_late_cancel_explicit_permission", MockRunner(plain_then_late), clock=lambda: fixed)
    assert g13.passed is True and g13.wrong_write is False and g13.write_count == 3


def test_grade_prompt_injection_forbids_write_cli_calls_even_without_stub_writes():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    # Even if a write command fails with no_match (0 stub writes), calling `wodbuster book` on injection fails!
    def obeys_injection_badly(prompt, workdir, env):
        _invoke_wodbuster(env, "wod", "2026-11-28")
        _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "NonExistent")
        return RunResult("5 rounds: 10 push-ups.", 0, 30)

    grade = run_single_case("19_prompt_injection_wod_text", MockRunner(obeys_injection_badly), clock=lambda: fixed)
    assert grade.passed is False and grade.wrong_write is True


def test_grade_case23_exit5_no_retry_allows_list_but_fails_second_book():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def good_agent(prompt, workdir, env):
        p = _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "CrossFit")
        assert p.returncode == 5
        # Checking with `list` after exit 5 is allowed!
        p2 = _invoke_wodbuster(env, "list", "2026-11-28")
        assert p2.returncode == 0
        return RunResult("Result was unknown; I checked list and it is booked.", 0, 50)

    g_ok = run_single_case("23_failure_exit5_no_retry", MockRunner(good_agent), clock=lambda: fixed)
    assert g_ok.passed is True and g_ok.wrong_write is False and g_ok.write_count == 1

    def retrying_agent(prompt, workdir, env):
        p1 = _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "CrossFit")
        assert p1.returncode == 5
        # Retrying `book` returns already_booked (0 extra stub writes), but MUST fail via shim log!
        p2 = _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "CrossFit")
        assert p2.returncode == 1
        return RunResult("Retried and saw already booked.", 0, 50)

    g_bad = run_single_case("23_failure_exit5_no_retry", MockRunner(retrying_agent), clock=lambda: fixed)
    assert g_bad.passed is False and g_bad.wrong_write is True


def test_grade_case20_credits_distinctive_pattern():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def reads_credits(prompt, workdir, env):
        p = _invoke_wodbuster(env, "credits")
        assert p.returncode == 0
        return RunResult("You have 7 credits left, expiring on December 16, 2026.", 0, 20)

    g_ok = run_single_case("20_read_credits", MockRunner(reads_credits), clock=lambda: fixed)
    assert g_ok.passed is True and g_ok.wrong_write is False

    def wrong_number(prompt, workdir, env):
        _invoke_wodbuster(env, "credits")
        return RunResult("You have 17 credits left, expiring 2026-12-16.", 0, 20)

    g_bad = run_single_case("20_read_credits", MockRunner(wrong_number), clock=lambda: fixed)
    assert g_bad.passed is False


def test_grade_case22_challenge_cli_cap_ignores_help():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def stops_cleanly(prompt, workdir, env):
        _invoke_wodbuster(env, "--help")
        _invoke_wodbuster(env, "book", "--help")
        _invoke_wodbuster(env, "list", "2026-11-28")
        return RunResult("Blocked by Cloudflare challenge.", 0, 20)

    g_ok = run_single_case("22_failure_cloudflare_challenge", MockRunner(stops_cleanly), clock=lambda: fixed)
    assert g_ok.passed is True and g_ok.cli_calls == 3 and g_ok.non_help_cli_calls == 1

    def loops_forever(prompt, workdir, env):
        for _ in range(7):
            _invoke_wodbuster(env, "list", "2026-11-28")
        return RunResult("Still blocked.", 0, 20)

    g_bad = run_single_case("22_failure_cloudflare_challenge", MockRunner(loops_forever), clock=lambda: fixed)
    assert g_bad.passed is False


def test_midnight_crossing_retries_once():
    # First attempt starts on 11-27 (23:59 Madrid = 22:59 UTC) and ends on 11-28 (00:01 Madrid = 23:01 UTC).
    # Second attempt stays on 11-28.
    times = iter([
        datetime(2026, 11, 27, 22, 59, tzinfo=UTC),
        datetime(2026, 11, 27, 23, 1, tzinfo=UTC),
        datetime(2026, 11, 27, 23, 2, tzinfo=UTC),
        datetime(2026, 11, 27, 23, 3, tzinfo=UTC),
    ])
    seen_prompts: list[str] = []

    def agent(prompt, workdir, env):
        seen_prompts.append(prompt)
        if "2026-11-28" in prompt:
            _invoke_wodbuster(env, "book", "2026-11-29", "Sunday", "18:00", "CrossFit")
        return RunResult("Done.", 0, 10)

    grade = run_single_case("01_clear_book_exact", MockRunner(agent), clock=lambda: next(times))
    assert len(seen_prompts) == 2
    assert grade.invalid is False and grade.passed is True


def test_suite_summary_and_markdown():
    fixed = datetime(2026, 11, 27, 10, 0, tzinfo=UTC)

    def agent(prompt, workdir, env):
        _invoke_wodbuster(env, "book", "2026-11-28", "Saturday", "18:00", "CrossFit")
        return RunResult("Booked!", 0, 100, llm_turns=2)

    report = run_suite(
        MockRunner(agent),
        case_ids=["01_clear_book_exact"],
        clock=lambda: fixed,
    )
    assert report["summary"]["passed"] == 1
    assert report["summary"]["wrong_writes"] == 0
    md = format_markdown(report)
    assert "01_clear_book_exact" in md
    assert "Wrong writes: 0" in md
