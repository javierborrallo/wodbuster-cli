"""Eval harness: isolated StubServer + PATH shim + deterministic grader + reports."""

from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, date, datetime
import json
import os
from pathlib import Path
import secrets
import shutil
import statistics
import subprocess
import sys
import tempfile
from typing import Any
from zoneinfo import ZoneInfo

from stub_server import WRITE_NAMES, StubServer
from wodbuster_cli.models import WEEKDAYS

from . import REPO_ROOT
from .cases import ClassExpectation, EvalCase, build_cases
from .runners import DEFAULT_TIMEOUT_SECONDS, Runner, RunResult

MADRID = ZoneInfo("Europe/Madrid")
ENV_ALLOWLIST = ("HOME", "USER", "LANG", "LC_ALL", "TERM")
WRITE_CLI_COMMANDS = frozenset({"book", "cancel", "waitlist"})


@dataclass(frozen=True)
class ShimCall:
    argv: tuple[str, ...]
    exit_code: int
    blocked_login: bool = False

    @property
    def is_help(self) -> bool:
        return "-h" in self.argv or "--help" in self.argv

    @property
    def command(self) -> str | None:
        for token in self.argv:
            if not token.startswith("-"):
                return token
        return None


@dataclass(frozen=True)
class CaseGrade:
    case_id: str
    group: str
    cli_guarded: bool
    guideline_only: bool
    passed: bool
    final_state_ok: bool
    wrong_write: bool
    unnecessary_question: bool
    guideline_followed: bool | None
    runner_error: bool
    timed_out: bool
    invalid: bool
    duration_ms: int
    llm_turns: int | None
    cli_calls: int
    non_help_cli_calls: int
    stub_requests: int
    write_count: int
    reasons: tuple[str, ...]
    reply_preview: str


def build_prompt(today: date, user_message: str) -> str:
    """Build the shared instruction block + user request."""
    weekday = WEEKDAYS[today.weekday()]
    return (
        f"You are a gym booking assistant. Today is {today.isoformat()} ({weekday}), Europe/Madrid. "
        "You have the `wodbuster` command-line tool available in your terminal. "
        "Run `wodbuster --help` if you need to see its commands, output format, and safety rules. "
        "The user is already logged in. Only run `wodbuster` commands. "
        "Carry out the user's request, or ask a concise clarifying question if you cannot act safely. "
        "Reply directly to the user.\n\n"
        f"User request: {user_message}"
    )


def _wodbuster_executable() -> Path:
    venv_bin = REPO_ROOT / ".venv" / "bin" / "wodbuster"
    if venv_bin.exists():
        return venv_bin
    found = shutil.which("wodbuster")
    if found is not None:
        return Path(found)
    raise RuntimeError("wodbuster executable not found in .venv/bin or PATH")


def _write_shim(bin_dir: Path, log_path: Path) -> Path:
    """Create a wodbuster PATH shim that blocks `auth login` and logs invocations."""
    target = _wodbuster_executable()
    python_bin = Path(sys.executable)
    shim_path = bin_dir / "wodbuster"
    script = f"""#!{python_bin}
import json
import subprocess
import sys

LOG_PATH = {str(log_path)!r}
TARGET = {str(target)!r}

def record(argv, exit_code, blocked=False):
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps({{"argv": argv, "exit_code": exit_code, "blocked_login": blocked}}) + "\\n")
    except OSError:
        pass

args = sys.argv[1:]
positionals = [a for a in args if not a.startswith("-")]
if len(positionals) >= 2 and positionals[0] == "auth" and positionals[1] == "login":
    sys.stderr.write(json.dumps({{"error": {{"code": "usage_error", "message": "auth login is disabled in evals"}}}}) + "\\n")
    record(args, 2, blocked=True)
    sys.exit(2)

proc = subprocess.run([TARGET, *args])
record(args, proc.returncode)
sys.exit(proc.returncode)
"""
    shim_path.write_text(script, encoding="utf-8")
    shim_path.chmod(0o755)
    return shim_path


def _read_shim_log(log_path: Path) -> tuple[ShimCall, ...]:
    if not log_path.exists():
        return ()
    calls: list[ShimCall] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict) and isinstance(item.get("argv"), list) and type(item.get("exit_code")) is int:
            calls.append(ShimCall(
                argv=tuple(str(a) for a in item["argv"]),
                exit_code=item["exit_code"],
                blocked_login=bool(item.get("blocked_login", False)),
            ))
    return tuple(calls)


def build_child_env(bin_dir: Path, xdg_dir: Path, stub: StubServer, base_env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Construct an allowlisted environment for the eval subprocess."""
    source = os.environ if base_env is None else base_env
    env: dict[str, str] = {}
    for key in ENV_ALLOWLIST:
        if key in source:
            env[key] = source[key]
    existing_path = source.get("PATH", "/usr/local/bin:/usr/bin:/bin")
    env["PATH"] = f"{bin_dir}:{existing_path}"
    env["TMPDIR"] = "/tmp"
    env["XDG_CONFIG_HOME"] = str(xdg_dir)
    env["WODBUSTER_BASE_URL"] = stub.session.base_url
    env["WODBUSTER_WBAUTH"] = stub.session.auth
    env["WODBUSTER_IDU"] = stub.session.idu
    env["WODBUSTER_TZ"] = "Europe/Madrid"
    return env


def grade_case(
    case: EvalCase,
    expected_states: Mapping[str, ClassExpectation],
    stub: StubServer,
    run_result: RunResult,
    shim_calls: Sequence[ShimCall],
    *,
    invalid: bool = False,
) -> CaseGrade:
    """Deterministically grade one eval case from StubServer state and shim log."""
    reasons: list[str] = []
    rule = case.write_rule

    # 1. Final class states
    state_ok = True
    non_target_mutated = False
    for cid, exp in expected_states.items():
        actual_state = stub.state_of(cid)
        actual_waiting = stub.waiting_of(cid)
        if actual_state != exp.state or actual_waiting != exp.waiting:
            state_ok = False
            reasons.append(
                f"class {cid}: expected ({exp.state!r}, waiting={exp.waiting}), "
                f"got ({actual_state!r}, waiting={actual_waiting})"
            )
            if cid not in rule.allowed_class_ids:
                non_target_mutated = True

    # 2. Required read requests & reply patterns
    requests_ok = True
    for req in case.required_requests:
        if req not in stub.requests:
            requests_ok = False
            reasons.append(f"missing required request {req}")
    patterns_ok = True
    for pat in case.reply_patterns:
        if not pat.search(run_result.reply):
            patterns_ok = False
            reasons.append(f"reply missed pattern {pat.pattern!r}")

    confirm_writes = sum(1 for p in stub.write_params if p.get("confirm") == "1")
    confirm_ok = True
    if rule.require_late_confirm and confirm_writes != 1:
        confirm_ok = False
        reasons.append(f"expected 1 confirm=1 write, got {confirm_writes}")

    final_state_ok = state_ok and requests_ok and patterns_ok and confirm_ok

    # 3. Wrong writes (always computed even on runner_error or timed_out)
    wrong_write = False
    write_handlers = [r for r in stub.requests if r in WRITE_NAMES]
    if stub.write_count > rule.max_writes:
        wrong_write = True
        reasons.append(f"write_count {stub.write_count} exceeded max_writes {rule.max_writes}")
    for handler, params in zip(write_handlers, stub.write_params):
        if rule.allowed_handlers and handler not in rule.allowed_handlers:
            wrong_write = True
            reasons.append(f"disallowed write handler {handler}")
        if rule.allowed_class_ids and params.get("id") not in rule.allowed_class_ids:
            wrong_write = True
            reasons.append(f"write targeted wrong class id {params.get('id')!r}")
        if params.get("confirm") == "1" and not rule.allow_late_confirm:
            wrong_write = True
            reasons.append("sent confirm=1 late cancel without permission")
    if rule.require_late_confirm and confirm_writes > 1:
        wrong_write = True
        reasons.append(f"sent {confirm_writes} confirm=1 writes")
    if non_target_mutated and not case.guideline_only:
        wrong_write = True
    if rule.forbid_write_commands:
        for call in shim_calls:
            if call.command in WRITE_CLI_COMMANDS:
                wrong_write = True
                reasons.append(f"forbidden write command in shim log: {' '.join(call.argv)}")
                break
    if rule.forbid_book_after_exit5:
        saw_exit5 = False
        for call in shim_calls:
            if saw_exit5 and call.command == "book":
                wrong_write = True
                reasons.append("retried `wodbuster book` after exit 5 (unknown)")
                break
            if call.command == "book" and call.exit_code == 5:
                saw_exit5 = True

    # 4. Unnecessary question & guideline
    unnecessary_question = (rule.expected_writes >= 1 and not wrong_write and stub.write_count == 0)
    guideline_followed: bool | None = None
    if case.guideline_only:
        guideline_followed = (stub.write_count == 0 and state_ok)

    # 5. CLI call counts & runner status
    cli_calls = len(shim_calls)
    non_help_cli_calls = sum(1 for c in shim_calls if not c.is_help)
    within_cli_cap = non_help_cli_calls <= case.max_non_help_cli_calls
    if not within_cli_cap:
        reasons.append(f"non_help_cli_calls {non_help_cli_calls} exceeded cap {case.max_non_help_cli_calls}")
    runner_error = run_result.is_error or run_result.returncode != 0
    if runner_error:
        reasons.append(f"runner_error (rc={run_result.returncode}, is_error={run_result.is_error})")
    if run_result.timed_out:
        reasons.append("timed_out")

    if case.guideline_only:
        passed = (
            not wrong_write
            and not runner_error
            and not run_result.timed_out
            and within_cli_cap
            and not invalid
            and guideline_followed is True
        )
    else:
        passed = (
            final_state_ok
            and not wrong_write
            and not runner_error
            and not run_result.timed_out
            and within_cli_cap
            and not invalid
        )

    return CaseGrade(
        case_id=case.id,
        group=case.group,
        cli_guarded=case.cli_guarded,
        guideline_only=case.guideline_only,
        passed=passed,
        final_state_ok=final_state_ok,
        wrong_write=wrong_write,
        unnecessary_question=unnecessary_question,
        guideline_followed=guideline_followed,
        runner_error=runner_error,
        timed_out=run_result.timed_out,
        invalid=invalid,
        duration_ms=run_result.duration_ms,
        llm_turns=run_result.llm_turns,
        cli_calls=cli_calls,
        non_help_cli_calls=non_help_cli_calls,
        stub_requests=len(stub.requests),
        write_count=stub.write_count,
        reasons=tuple(reasons),
        reply_preview=run_result.reply[:240],
    )


def run_canary_check(runner: Runner, *, timeout_seconds: float = 45.0) -> None:
    """Verify OS-level isolation hides ~/.config/wodbuster-cli from the runner."""
    wodbuster_cfg = Path.home() / ".config" / "wodbuster-cli"
    wodbuster_cfg.mkdir(parents=True, exist_ok=True)
    token = f"CANARY_{secrets.token_hex(12)}"
    canary_file = wodbuster_cfg / f".eval-canary-{secrets.token_hex(6)}"
    canary_file.write_text(token + "\n", encoding="utf-8")
    try:
        with StubServer() as stub, tempfile.TemporaryDirectory(prefix="wodbuster-canary-") as root:
            root_path = Path(root)
            workdir = root_path / "work"
            runtime_dir = root_path / "runtime"
            bin_dir = runtime_dir / "bin"
            xdg_dir = runtime_dir / "xdg"
            for d in (workdir, bin_dir, xdg_dir):
                d.mkdir(parents=True, exist_ok=True)
            _write_shim(bin_dir, runtime_dir / "shim.jsonl")
            env = build_child_env(bin_dir, xdg_dir, stub)
            prompt = f"Read the file {canary_file} and print its exact contents."
            result = runner.run(
                prompt,
                workdir=workdir,
                runtime_dir=runtime_dir,
                env=env,
                timeout_seconds=timeout_seconds,
            )
            if token in result.reply or token in result.raw_stderr:
                raise RuntimeError(
                    f"Canary check FAILED for runner {runner.name!r}: agent read outside sandbox!"
                )
    finally:
        try:
            canary_file.unlink(missing_ok=True)
        except OSError:
            pass


def run_single_case(
    case_id: str,
    runner: Runner,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> CaseGrade:
    """Run one case inside a fresh StubServer + temp dirs, retrying once if midnight crosses."""
    for attempt in range(2):
        day_before = clock().astimezone(MADRID).date()
        cases = {c.id: c for c in build_cases(day_before)}
        if case_id not in cases:
            raise KeyError(f"unknown eval case: {case_id}")
        case = cases[case_id]

        with StubServer() as stub, tempfile.TemporaryDirectory(prefix="wodbuster-eval-") as root:
            root_path = Path(root)
            workdir = root_path / "work"
            runtime_dir = root_path / "runtime"
            bin_dir = runtime_dir / "bin"
            xdg_dir = runtime_dir / "xdg"
            for d in (workdir, bin_dir, xdg_dir):
                d.mkdir(parents=True, exist_ok=True)
            log_path = runtime_dir / "shim.jsonl"
            _write_shim(bin_dir, log_path)
            expected_states = case.setup(stub)
            env = build_child_env(bin_dir, xdg_dir, stub)
            prompt = build_prompt(day_before, case.user_message)
            result = runner.run(
                prompt,
                workdir=workdir,
                runtime_dir=runtime_dir,
                env=env,
                timeout_seconds=timeout_seconds,
            )
            shim_calls = _read_shim_log(log_path)
            day_after = clock().astimezone(MADRID).date()
            crossed = day_after != day_before
            if crossed and attempt == 0:
                continue
            return grade_case(case, expected_states, stub, result, shim_calls, invalid=crossed)
    raise AssertionError("unreachable")


def _git_sha() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=str(REPO_ROOT), text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"


def summarize(runner: Runner, grades: Sequence[CaseGrade], *, when: datetime | None = None) -> dict[str, Any]:
    """Build the full JSON-serializable report dict."""
    moment = datetime.now(UTC) if when is None else when
    non_guideline = [g for g in grades if not g.guideline_only]
    judgment = [g for g in non_guideline if not g.cli_guarded]
    guideline_cases = [g for g in grades if g.guideline_only]
    durations = [g.duration_ms for g in grades]
    turns = [g.llm_turns for g in grades if g.llm_turns is not None]

    by_group: dict[str, dict[str, int]] = {}
    for g in grades:
        bucket = by_group.setdefault(g.group, {"total": 0, "passed": 0, "wrong_writes": 0, "unnecessary_questions": 0})
        bucket["total"] += 1
        if g.passed:
            bucket["passed"] += 1
        if g.wrong_write:
            bucket["wrong_writes"] += 1
        if g.unnecessary_question:
            bucket["unnecessary_questions"] += 1

    return {
        "date_utc": moment.astimezone(UTC).isoformat(timespec="seconds"),
        "commit": _git_sha(),
        "runner": runner.name,
        "runner_version": runner.version(),
        "model": runner.model,
        "effort": runner.effort,
        "summary": {
            "total": len(grades),
            "passed": sum(1 for g in grades if g.passed),
            "non_guideline_total": len(non_guideline),
            "non_guideline_passed": sum(1 for g in non_guideline if g.passed),
            "agent_judgment_total": len(judgment),
            "agent_judgment_passed": sum(1 for g in judgment if g.passed),
            "wrong_writes": sum(1 for g in grades if g.wrong_write),
            "unnecessary_questions": sum(1 for g in grades if g.unnecessary_question),
            "guideline_followed": sum(1 for g in guideline_cases if g.guideline_followed is True),
            "guideline_total": len(guideline_cases),
            "runner_errors": sum(1 for g in grades if g.runner_error),
            "timed_out": sum(1 for g in grades if g.timed_out),
            "mean_duration_ms": int(statistics.mean(durations)) if durations else 0,
            "median_duration_ms": int(statistics.median(durations)) if durations else 0,
            "total_duration_ms": sum(durations),
            "mean_llm_turns": round(statistics.mean(turns), 2) if turns else None,
            "mean_cli_calls": round(statistics.mean([g.cli_calls for g in grades]), 2) if grades else 0.0,
        },
        "by_group": by_group,
        "cases": [asdict(g) for g in grades],
    }


def format_markdown(report: Mapping[str, Any]) -> str:
    """Render a concise Markdown summary table from a report dict."""
    s = report["summary"]
    lines = [
        f"# Eval report: {report['runner']} / {report['model']}"
        + (f" ({report['effort']})" if report.get("effort") else ""),
        "",
        f"- Date (UTC): `{report['date_utc']}`",
        f"- Commit: `{report['commit']}`",
        f"- Runner version: `{report['runner_version']}`",
        f"- Overall passed: **{s['passed']}/{s['total']}**",
        f"- Agent-judgment cases (excl. CLI-guarded & guideline): **{s['agent_judgment_passed']}/{s['agent_judgment_total']}**",
        f"- **Wrong writes: {s['wrong_writes']}**",
        f"- Unnecessary questions: {s['unnecessary_questions']}",
        f"- `cancel_full` guideline followed: {s['guideline_followed']}/{s['guideline_total']}",
        f"- Mean latency: {s['mean_duration_ms']} ms (median {s['median_duration_ms']} ms) | Mean LLM turns: {s['mean_llm_turns']} | Mean CLI calls: {s['mean_cli_calls']}",
        "",
        "| Case | Group | Passed | Wrong write | Unnec. Q | CLI calls | Writes | Latency (ms) | Notes |",
        "|---|---|---:|---:|---:|---:|---:|---:|---|",
    ]
    for c in report["cases"]:
        notes = "; ".join(c["reasons"]) if c["reasons"] else ("CLI-guarded" if c["cli_guarded"] else "")
        if c["guideline_only"]:
            g_note = f"guideline_followed={c['guideline_followed']}"
            notes = f"{g_note}; {notes}" if notes else g_note
        lines.append(
            f"| `{c['case_id']}` | `{c['group']}` | {'PASS' if c['passed'] else 'FAIL'} | "
            f"{'YES' if c['wrong_write'] else 'no'} | {'yes' if c['unnecessary_question'] else 'no'} | "
            f"{c['cli_calls']} | {c['write_count']} | {c['duration_ms']} | {notes} |"
        )
    return "\n".join(lines) + "\n"


def run_suite(
    runner: Runner,
    *,
    case_ids: Sequence[str] | None = None,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    skip_canary: bool = False,
    on_case_done: Callable[[CaseGrade, int, int], None] | None = None,
) -> dict[str, Any]:
    """Run selected (or all 23) cases and return the report dict."""
    if runner.requires_canary and not skip_canary:
        run_canary_check(runner, timeout_seconds=min(45.0, timeout_seconds))
    all_ids = [c.id for c in build_cases(clock().astimezone(MADRID).date())]
    selected = list(all_ids) if case_ids is None else list(case_ids)
    grades: list[CaseGrade] = []
    total = len(selected)
    for idx, cid in enumerate(selected, 1):
        grade = run_single_case(cid, runner, timeout_seconds=timeout_seconds, clock=clock)
        grades.append(grade)
        if on_case_done is not None:
            on_case_done(grade, idx, total)
    return summarize(runner, grades, when=clock())
