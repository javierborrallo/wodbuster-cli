"""Run the installed command in a real process with closed or broken streams."""

import json
import os
import subprocess
import sys
from datetime import date, time
from pathlib import Path

import pytest

from stub_server import LOAD, Failure

COMMAND = str(Path(sys.executable).parent / "wodbuster")
DAY = date(2026, 11, 25)
BOOK = ["book", "2026-11-25", "Wednesday", "17:30", "CrossFit"]
CANCEL = ["cancel", "2026-11-25", "Wednesday", "17:30", "CrossFit"]
FULL_DEVICE = "/dev/full"
KINDS = ["closed", "pipe", "full"]


def base_env(tmp_path, platform=None, **extra):
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", **extra}
    if platform is not None:
        s = platform.session
        env |= {"WODBUSTER_BASE_URL": s.base_url, "WODBUSTER_WBAUTH": s.auth, "WODBUSTER_IDU": s.idu}
    return env


def call(argv, env, **streams):
    """Run the command. A stream is "closed", "pipe" (no reader) or "full"."""
    numbers = {"stdin": 0, "stdout": 1, "stderr": 2}
    redirects = " ".join(f"{numbers[n]}>&-" for n, kind in streams.items() if kind == "closed")
    kwargs = {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.PIPE}
    opened = []
    for name, kind in streams.items():
        if kind == "pipe":
            reader, writer = os.pipe()
            os.close(reader)
            kwargs[name] = writer
            opened.append(writer)
        elif kind == "full":
            if not os.path.exists(FULL_DEVICE):
                pytest.skip("no full device")
            kwargs[name] = os.open(FULL_DEVICE, os.O_WRONLY)
            opened.append(kwargs[name])
    try:
        done = subprocess.run(["/bin/sh", "-c", f'exec "$0" "$@" {redirects}', COMMAND, *argv],
                              env=env, timeout=30, **kwargs)
    finally:
        for descriptor in opened:
            os.close(descriptor)
    return done.returncode, done.stdout or b"", done.stderr or b""


@pytest.mark.parametrize("kind", KINDS)
def test_status_without_stderr(tmp_path, kind):
    code, out, _ = call(["auth", "status"], base_env(tmp_path), stderr=kind)
    assert code == 3 and out == b""


def test_login_with_closed_stdin(tmp_path):
    code, out, err = call(["auth", "login"], base_env(tmp_path), stdin="closed")
    assert code == 2 and out == b""
    assert json.loads(err)["error"]["code"] == "usage_error"


def test_login_with_all_streams_closed(tmp_path):
    code, _, _ = call(["auth", "login"], base_env(tmp_path), stdin="closed", stdout="closed", stderr="closed")
    assert code == 2


@pytest.mark.parametrize("argv", [["--help"], ["book", "--help"]])
@pytest.mark.parametrize("kind", KINDS)
def test_help_without_stdout(tmp_path, argv, kind):
    code, _, err = call(argv, base_env(tmp_path), stdout=kind)
    assert code == 0 and err == b""


@pytest.mark.parametrize("kind", KINDS)
def test_list_without_stdout(tmp_path, platform, kind):
    code, _, err = call(["list", "2026-11-25"], base_env(tmp_path, platform), stdout=kind)
    assert code == 4
    assert json.loads(err)["error"]["code"] == "internal_error"


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("argv", [BOOK, CANCEL])
def test_done_write_without_stdout(tmp_path, platform, argv, kind):
    platform.add_class(DAY, time(17, 30), "CrossFit", state="Inscribible" if argv is BOOK else "Borrable")
    code, _, err = call(argv, base_env(tmp_path, platform), stdout=kind)
    assert platform.write_count == 1
    assert code == 5
    assert json.loads(err)["error"]["code"] == "unknown"


@pytest.mark.parametrize("out_kind", KINDS)
@pytest.mark.parametrize("err_kind", KINDS)
@pytest.mark.parametrize("argv", [BOOK, CANCEL])
def test_done_write_without_both(tmp_path, platform, argv, out_kind, err_kind):
    platform.add_class(DAY, time(17, 30), "CrossFit", state="Inscribible" if argv is BOOK else "Borrable")
    code, _, _ = call(argv, base_env(tmp_path, platform), stdout=out_kind, stderr=err_kind)
    assert platform.write_count == 1
    assert code == 5


@pytest.mark.parametrize("kind", KINDS)
def test_not_done_result_without_stdout(tmp_path, platform, kind):
    code, _, _ = call(BOOK, base_env(tmp_path, platform), stdout=kind)
    assert code == 5 and platform.write_count == 0


@pytest.mark.parametrize("kind", KINDS)
def test_started_book_error_without_stderr(tmp_path, platform, kind):
    platform.fail_next(LOAD, Failure.EXPIRED)
    code, _, _ = call(BOOK, base_env(tmp_path, platform), stderr=kind)
    assert code == 5 and platform.write_count == 0


@pytest.mark.parametrize("kind", KINDS)
def test_done_book_does_not_need_stderr(tmp_path, platform, kind):
    platform.add_class(DAY, time(17, 30), "CrossFit")
    code, out, _ = call(BOOK, base_env(tmp_path, platform), stderr=kind)
    assert code == 0 and json.loads(out)["outcome"] == "done"


@pytest.mark.parametrize("argv", [["list", "2026-11-25"], [*BOOK[:-1], "Niños"]])
def test_output_that_is_not_utf8(tmp_path, platform, argv):
    platform.add_class(DAY, time(17, 30), "Niños")
    env = base_env(tmp_path, platform, PYTHONIOENCODING="ascii", PYTHONUTF8="1")
    code, out, _ = call(argv, env)
    assert code == 0 and out.isascii()
    assert "Niños" in json.dumps(json.loads(out), ensure_ascii=False)
