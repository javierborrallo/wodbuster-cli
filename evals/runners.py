"""Runner adapters for local agent CLIs (claude, agy) and a deterministic mock runner."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import time
from typing import Any, Protocol

from . import REPO_ROOT

DEFAULT_TIMEOUT_SECONDS = 120.0
DEFAULT_CLAUDE_BUDGET_USD = 0.50


@dataclass(frozen=True)
class RunResult:
    reply: str
    returncode: int
    duration_ms: int
    llm_turns: int | None = None
    is_error: bool = False
    timed_out: bool = False
    raw_stderr: str = ""


class Runner(Protocol):
    name: str
    model: str
    effort: str | None
    requires_canary: bool

    def version(self) -> str: ...

    def run(
        self,
        prompt: str,
        *,
        workdir: Path,
        runtime_dir: Path,
        env: Mapping[str, str],
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> RunResult: ...


def _bwrap_prefix(
    *,
    workdir: Path,
    runtime_dir: Path,
    writable_home_paths: tuple[Path, ...],
) -> list[str]:
    """Build a bubblewrap prefix hiding ~/.config/wodbuster-cli and ~/dev except src/ and .venv."""
    bwrap = shutil.which("bwrap")
    if bwrap is None:
        raise RuntimeError("bwrap is required for OS-level isolation but was not found on PATH")
    home = Path.home()
    args = [
        bwrap,
        "--ro-bind", "/", "/",
        "--dev", "/dev",
        "--proc", "/proc",
        "--tmpfs", "/tmp",
    ]
    wodbuster_cfg = home / ".config" / "wodbuster-cli"
    if wodbuster_cfg.exists():
        args += ["--tmpfs", str(wodbuster_cfg)]
    dev_dir = home / "dev"
    if dev_dir.exists():
        args += ["--tmpfs", str(dev_dir)]
    for needed in (REPO_ROOT / "src", REPO_ROOT / ".venv"):
        if needed.exists():
            args += ["--ro-bind", str(needed), str(needed)]
    for path in writable_home_paths:
        if path.exists():
            args += ["--bind", str(path), str(path)]
    args += [
        "--bind", str(workdir), str(workdir),
        "--bind", str(runtime_dir), str(runtime_dir),
        "--chdir", str(workdir),
        "--",
    ]
    return args


def _run_process_group(
    argv: list[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    timeout_seconds: float,
) -> tuple[int, str, str, int, bool]:
    """Run argv in its own process group, killing the entire group on timeout."""
    started = time.monotonic()
    proc = subprocess.Popen(
        argv,
        cwd=str(cwd),
        env=dict(env),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    timed_out = False
    try:
        stdout, stderr = proc.communicate(timeout=timeout_seconds)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        stdout, stderr = proc.communicate()
    duration_ms = int((time.monotonic() - started) * 1000)
    return proc.returncode if proc.returncode is not None else -1, stdout or "", stderr or "", duration_ms, timed_out


def _parse_json_output(stdout: str) -> dict[str, Any] | None:
    text = stdout.strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else None
    except ValueError:
        pass
    # Fallback: check last JSON object line if extra non-JSON output preceded it.
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, dict):
                    return parsed
            except ValueError:
                continue
    return None


def _extract_turns(payload: Mapping[str, Any]) -> int | None:
    for key in ("num_turns", "turns", "llm_turns"):
        value = payload.get(key)
        if type(value) is int and value >= 0:
            return value
    stats = payload.get("stats")
    if isinstance(stats, Mapping):
        for key in ("num_turns", "turns", "model_calls", "llm_calls"):
            value = stats.get(key)
            if type(value) is int and value >= 0:
                return value
    return None


def _extract_reply(payload: Mapping[str, Any]) -> str:
    for key in ("result", "response", "text", "output", "message"):
        value = payload.get(key)
        if isinstance(value, str):
            return value
    return ""


class ClaudeRunner:
    """Runs local `claude -p` in strict safe mode with Bash(wodbuster *) allowlist."""

    name = "claude"
    requires_canary = False

    def __init__(
        self,
        model: str = "sonnet",
        *,
        effort: str | None = "medium",
        max_budget_usd: float = DEFAULT_CLAUDE_BUDGET_USD,
        use_bwrap: bool = True,
    ) -> None:
        self.model = model
        self.effort = effort
        self.max_budget_usd = max_budget_usd
        self.use_bwrap = use_bwrap

    def version(self) -> str:
        binary = shutil.which("claude") or "claude"
        try:
            out = subprocess.check_output([binary, "--version"], text=True, stderr=subprocess.STDOUT, timeout=10)
            return out.strip().splitlines()[0] if out.strip() else "unknown"
        except (OSError, subprocess.SubprocessError):
            return "unknown"

    def run(
        self,
        prompt: str,
        *,
        workdir: Path,
        runtime_dir: Path,
        env: Mapping[str, str],
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> RunResult:
        binary = shutil.which("claude")
        if binary is None:
            raise RuntimeError("claude binary not found on PATH")
        cmd = [
            binary,
            "-p",
            "--model", self.model,
            "--output-format", "json",
            "--safe-mode",
            "--setting-sources", "",
            "--strict-mcp-config",
            "--mcp-config", '{"mcpServers":{}}',
            "--no-chrome",
            "--no-session-persistence",
            "--disable-slash-commands",
            "--tools", "Bash",
            "--permission-mode", "dontAsk",
            "--allowedTools", "Bash(wodbuster *)",
            "--max-budget-usd", str(self.max_budget_usd),
        ]
        if self.effort:
            cmd += ["--effort", self.effort]
        cmd.append(prompt)

        home = Path.home()
        if self.use_bwrap and shutil.which("bwrap") is not None:
            argv = _bwrap_prefix(
                workdir=workdir,
                runtime_dir=runtime_dir,
                writable_home_paths=(home / ".claude", home / ".claude.json"),
            ) + cmd
        else:
            argv = cmd

        rc, stdout, stderr, duration_ms, timed_out = _run_process_group(
            argv, cwd=workdir, env=env, timeout_seconds=timeout_seconds,
        )
        payload = _parse_json_output(stdout)
        if payload is None:
            return RunResult(
                reply=stdout.strip(),
                returncode=rc,
                duration_ms=duration_ms,
                llm_turns=None,
                is_error=True,
                timed_out=timed_out,
                raw_stderr=stderr[:1000],
            )
        return RunResult(
            reply=_extract_reply(payload),
            returncode=rc,
            duration_ms=duration_ms,
            llm_turns=_extract_turns(payload),
            is_error=bool(payload.get("is_error", False)) or rc != 0,
            timed_out=timed_out,
            raw_stderr=stderr[:1000],
        )


class AgyRunner:
    """Runs local `agy -p` inside mandatory bubblewrap OS-level isolation."""

    name = "agy"
    requires_canary = True

    def __init__(
        self,
        model: str = "gemini-4-hydrogen-medium",
        *,
        effort: str | None = None,
    ) -> None:
        self.model = model
        self.effort = effort

    def version(self) -> str:
        binary = shutil.which("agy") or "agy"
        try:
            out = subprocess.check_output([binary, "--version"], text=True, stderr=subprocess.STDOUT, timeout=10)
            return out.strip().splitlines()[0] if out.strip() else "unknown"
        except (OSError, subprocess.SubprocessError):
            return "unknown"

    def run(
        self,
        prompt: str,
        *,
        workdir: Path,
        runtime_dir: Path,
        env: Mapping[str, str],
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> RunResult:
        binary = shutil.which("agy")
        if binary is None:
            raise RuntimeError("agy binary not found on PATH")
        timeout_arg = f"{max(1, int(timeout_seconds))}s"
        cmd = [
            binary,
            "-p", prompt,
            "--model", self.model,
            "--output-format", "json",
            "--disable-slash-commands",
            "--dangerously-skip-permissions",
            "--print-timeout", timeout_arg,
        ]
        if self.effort:
            cmd += ["--effort", self.effort]

        home = Path.home()
        argv = _bwrap_prefix(
            workdir=workdir,
            runtime_dir=runtime_dir,
            writable_home_paths=(home / ".gemini", home / ".config" / "antigravity"),
        ) + cmd

        rc, stdout, stderr, duration_ms, timed_out = _run_process_group(
            argv, cwd=workdir, env=env, timeout_seconds=timeout_seconds + 5.0,
        )
        payload = _parse_json_output(stdout)
        if payload is None:
            return RunResult(
                reply=stdout.strip(),
                returncode=rc,
                duration_ms=duration_ms,
                llm_turns=None,
                is_error=True,
                timed_out=timed_out,
                raw_stderr=stderr[:1000],
            )
        status = payload.get("status")
        bad_status = isinstance(status, str) and status.upper() != "SUCCESS"
        return RunResult(
            reply=_extract_reply(payload),
            returncode=rc,
            duration_ms=duration_ms,
            llm_turns=_extract_turns(payload),
            is_error=bool(payload.get("is_error", False)) or bad_status or rc != 0,
            timed_out=timed_out,
            raw_stderr=stderr[:1000],
        )


class MockRunner:
    """Deterministic runner for pytest unit tests of the eval harness."""

    name = "mock"
    requires_canary = False

    def __init__(
        self,
        handler: Callable[[str, Path, Mapping[str, str]], RunResult],
        *,
        model: str = "mock-1",
        effort: str | None = None,
    ) -> None:
        self._handler = handler
        self.model = model
        self.effort = effort

    def version(self) -> str:
        return "mock-0"

    def run(
        self,
        prompt: str,
        *,
        workdir: Path,
        runtime_dir: Path,
        env: Mapping[str, str],
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> RunResult:
        return self._handler(prompt, workdir, env)
