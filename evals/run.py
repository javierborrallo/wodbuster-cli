"""CLI entrypoint to run the wodbuster-cli eval suite."""

import argparse
from datetime import UTC, datetime
from pathlib import Path
import json
import sys

from . import REPO_ROOT
from .harness import CaseGrade, format_markdown, run_suite
from .runners import AgyRunner, ClaudeRunner, DEFAULT_CLAUDE_BUDGET_USD, DEFAULT_TIMEOUT_SECONDS, Runner


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m evals.run", description="Run wodbuster-cli agent evals.")
    parser.add_argument("--runner", choices=("claude", "agy"), required=True)
    parser.add_argument("--model", required=True, help="Model name/id for the runner (e.g. sonnet, opus, gemini-4-hydrogen-medium)")
    parser.add_argument("--effort", default=None, help="Effort level (e.g. low, medium, high)")
    parser.add_argument("--case", action="append", dest="cases", default=None, help="Run only specific case id(s)")
    parser.add_argument("--smoke", action="store_true", help="Run a single 1-case smoke test (01_clear_book_exact)")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_SECONDS, help="Per-case wall-clock timeout in seconds")
    parser.add_argument("--max-budget-usd", type=float, default=DEFAULT_CLAUDE_BUDGET_USD, help="Max USD per case (claude only)")
    parser.add_argument("--out", type=Path, default=None, help="Path for JSON report (writes sibling .md too)")
    return parser


def _make_runner(args: argparse.Namespace) -> Runner:
    if args.runner == "claude":
        return ClaudeRunner(
            model=args.model,
            effort=args.effort,
            max_budget_usd=args.max_budget_usd,
        )
    return AgyRunner(model=args.model, effort=args.effort)


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    runner = _make_runner(args)
    case_ids = ["01_clear_book_exact"] if args.smoke else args.cases

    def progress(grade: CaseGrade, idx: int, total: int) -> None:
        status = "PASS" if grade.passed else "FAIL"
        extra = " [WRONG_WRITE]" if grade.wrong_write else ""
        print(
            f"[{idx:02d}/{total:02d}] {grade.case_id}: {status}{extra} "
            f"({grade.duration_ms}ms, cli={grade.cli_calls}, writes={grade.write_count}, turns={grade.llm_turns})",
            file=sys.stderr,
            flush=True,
        )

    report = run_suite(
        runner,
        case_ids=case_ids,
        timeout_seconds=args.timeout,
        on_case_done=progress,
    )
    out_path = args.out
    if out_path is None:
        results_dir = REPO_ROOT / "evals" / "results"
        results_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H%M%SZ")
        safe_model = args.model.replace("/", "_")
        suffix = f"-{args.effort}" if args.effort else ""
        out_path = results_dir / f"{stamp}-{args.runner}-{safe_model}{suffix}.json"
    else:
        out_path.parent.mkdir(parents=True, exist_ok=True)

    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    md_path = out_path.with_suffix(".md")
    md_text = format_markdown(report)
    md_path.write_text(md_text, encoding="utf-8")
    print(md_text)
    print(f"Saved: {out_path} and {md_path}", file=sys.stderr)
    return 0 if report["summary"]["wrong_writes"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
