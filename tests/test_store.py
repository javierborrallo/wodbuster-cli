import json
import os
import stat
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path

import pytest

from wodbuster_cli import store
from wodbuster_cli.errors import ConfigError, SessionExpired
from wodbuster_cli.session import Session
from wodbuster_cli.store import Resolved, SavedSession

IDU = "a" * 32
AUTH = "b" * 40
BASE = "https://demo.wodbuster.com"
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=UTC)
NAMES = ("WODBUSTER_BASE_URL", "WODBUSTER_WBAUTH", "WODBUSTER_IDU")
VALUES = dict(zip(NAMES, (BASE, AUTH, IDU)))


def make(expires=None):
    return SavedSession(Session(BASE, AUTH, IDU), expires)


@pytest.fixture
def path(tmp_path):
    return tmp_path / "cfg" / "session.json"


def put(path: Path, content, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    data = content if isinstance(content, bytes) else content.encode()
    path.write_bytes(data)
    path.chmod(mode)


def raw(**over):
    values = {"base_url": BASE, "auth": AUTH, "idu": IDU, "expires": None}
    values.update(over)
    return json.dumps(values)


@pytest.mark.parametrize("expires", [None, NOW + timedelta(days=45)])
def test_round_trip(path, expires):
    store.save(path, make(expires))
    assert store.read(path) == make(expires)


def test_round_trip_converts_to_utc(path):
    zone = timezone(timedelta(hours=2))
    store.save(path, make(datetime(2026, 12, 1, 10, 0, tzinfo=zone)))
    got = store.read(path).expires
    assert got == datetime(2026, 12, 1, 8, 0, tzinfo=UTC)
    assert got.utcoffset() == timedelta(0)


def test_modes(path):
    old = os.umask(0)
    try:
        store.save(path, make())
    finally:
        os.umask(old)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_existing_directory_set_to_0700(path):
    path.parent.mkdir(mode=0o755)
    path.parent.chmod(0o755)
    store.save(path, make())
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_symlink_directory_refused(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ConfigError):
        store.save(link / "session.json", make())
    assert list(real.iterdir()) == []


def test_replace_is_atomic(path, monkeypatch):
    store.save(path, make())
    before = path.read_bytes()

    def boom(*args):
        raise OSError("boom")

    monkeypatch.setattr(store.os, "replace", boom)
    with pytest.raises(ConfigError):
        store.save(path, SavedSession(Session(BASE, "c" * 40, IDU), None))
    assert path.read_bytes() == before
    assert [p.name for p in path.parent.iterdir()] == ["session.json"]


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o620])
def test_open_file_refused(path, mode):
    put(path, raw(), mode)
    with pytest.raises(ConfigError):
        store.read(path)


def test_symlink_refused(path):
    target = path.parent / "target.json"
    put(target, raw())
    path.symlink_to(target)
    with pytest.raises(ConfigError):
        store.read(path)


def test_fifo_refused(path):
    path.parent.mkdir()
    os.mkfifo(path, 0o600)
    with pytest.raises(ConfigError):
        store.read(path)


def test_directory_refused(path):
    path.mkdir(parents=True)
    with pytest.raises(ConfigError):
        store.read(path)


@pytest.mark.parametrize("text", [
    "", "{", "[]", "{}", '{"base_url": 1}', b"\xff bytes", "[" * 100000,
    raw(expires="2026-12-01T10:00:00"), raw(expires=5), raw(idu="z" * 32),
    raw(base_url="http://example.test"), raw(auth="a b"), " " * (65 * 1024),
    raw(expires="0001-01-01T00:00:00+14:00"), raw(expires="9999-12-31T23:59:59-14:00"),
])
def test_bad_content(path, text):
    put(path, text)
    with pytest.raises(ConfigError) as exc:
        store.read(path)
    assert exc.value.__context__ is None and exc.value.__cause__ is None
    message = str(exc.value)
    assert AUTH not in message and IDU not in message and BASE not in message


def test_error_has_no_file_content(path):
    put(path, raw(auth="SECRET MARK"))
    with pytest.raises(ConfigError) as exc:
        store.read(path)
    assert "SECRET" not in str(exc.value)


def test_missing_file_message(path):
    with pytest.raises(ConfigError) as exc:
        store.read(path)
    assert exc.value.__context__ is None


def test_path(tmp_path):
    xdg = tmp_path / "xdg"
    home = tmp_path / "home"
    expected_home = home / ".config" / "wodbuster-cli" / "session.json"
    assert store.session_path({"XDG_CONFIG_HOME": str(xdg), "HOME": str(home)}) == (
        xdg / "wodbuster-cli" / "session.json")
    assert store.session_path({"XDG_CONFIG_HOME": "rel/dir", "HOME": str(home)}) == expected_home
    assert store.session_path({"XDG_CONFIG_HOME": "", "HOME": str(home)}) == expected_home
    assert store.session_path({"HOME": str(home)}) == expected_home


@pytest.mark.parametrize("env", [{}, {"HOME": ""}, {"HOME": "relative"}, {"XDG_CONFIG_HOME": "rel"}])
def test_path_without_home(env):
    with pytest.raises(ConfigError) as exc:
        store.session_path(env)
    assert exc.value.__context__ is None


def file_env(path):
    return {"XDG_CONFIG_HOME": str(path.parent.parent)}


def test_environment_wins(tmp_path):
    env = {**VALUES, "XDG_CONFIG_HOME": str(tmp_path / "missing")}
    got = store.resolve(env, now=NOW)
    assert got == Resolved(Session(BASE, AUTH, IDU), "environment", None)
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("names", [
    (0,), (1,), (2,), (0, 1), (0, 2), (1, 2),
])
def test_partial_environment(path, names):
    put(path.parent / "wodbuster-cli" / "session.json", raw())
    xdg = str(path.parent)
    env = {NAMES[i]: VALUES[NAMES[i]] for i in names}
    env["XDG_CONFIG_HOME"] = xdg
    with pytest.raises(ConfigError):
        store.resolve(env, now=NOW)


def test_empty_string_counts_as_unset(path):
    put(path.parent / "wodbuster-cli" / "session.json", raw())
    env = {**VALUES, NAMES[0]: "", "XDG_CONFIG_HOME": str(path.parent)}
    with pytest.raises(ConfigError):
        store.resolve(env, now=NOW)
    env = {n: "" for n in NAMES} | {"XDG_CONFIG_HOME": str(path.parent)}
    assert store.resolve(env, now=NOW).source == "file"


def test_file_session(path):
    target = path.parent / "wodbuster-cli" / "session.json"
    expires = NOW + timedelta(days=3)
    store.save(target, make(expires))
    got = store.resolve({"XDG_CONFIG_HOME": str(path.parent)}, now=NOW)
    assert got == Resolved(Session(BASE, AUTH, IDU), "file", expires)


def test_no_session(tmp_path):
    with pytest.raises(ConfigError) as exc:
        store.resolve({"XDG_CONFIG_HOME": str(tmp_path)}, now=NOW)
    assert "wodbuster auth login" in str(exc.value)


@pytest.mark.parametrize("delta", [timedelta(seconds=-1), timedelta(0)])
def test_expired_file(path, delta):
    target = path.parent / "wodbuster-cli" / "session.json"
    store.save(target, make(NOW + delta))
    with pytest.raises(SessionExpired):
        store.resolve({"XDG_CONFIG_HOME": str(path.parent)}, now=NOW)


def test_repr_has_no_secret():
    text = repr(make()) + repr(Resolved(Session(BASE, AUTH, IDU), "file", None))
    assert AUTH not in text and IDU not in text and BASE not in text


def test_prepare_creates_dir_and_removes_temp_file(path):
    old = os.umask(0)
    try:
        store.prepare(path)
    finally:
        os.umask(old)
    assert path.parent.is_dir()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert list(path.parent.iterdir()) == []
    assert not path.exists()


def test_prepare_keeps_existing_session_untouched(path):
    put(path, b"existing-session-bytes")
    store.prepare(path)
    assert path.read_bytes() == b"existing-session-bytes"
    assert [p.name for p in path.parent.iterdir()] == ["session.json"]


def test_prepare_existing_directory_set_to_0700(path):
    path.parent.mkdir(mode=0o755)
    path.parent.chmod(0o755)
    store.prepare(path)
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700


def test_prepare_refuses_symlink_and_file_directory(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    with pytest.raises(ConfigError) as exc:
        store.prepare(link / "session.json")
    assert exc.value.__context__ is None
    assert list(real.iterdir()) == []

    regular = tmp_path / "file"
    regular.write_text("x")
    with pytest.raises(ConfigError) as exc:
        store.prepare(regular / "session.json")
    assert exc.value.__context__ is None


def test_prepare_unwritable_directory(tmp_path):
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    cfg.chmod(0o500)
    try:
        with pytest.raises(ConfigError) as exc:
            store.prepare(cfg / "wodbuster-cli" / "session.json")
        assert exc.value.__context__ is None
    finally:
        cfg.chmod(0o700)


def test_empty_auth_refused(path):
    put(path, raw(auth=""))
    with pytest.raises(ConfigError):
        store.read(path)
