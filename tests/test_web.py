import os
import queue
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
import pytest

from wodbuster_cli import web
from wodbuster_cli.credentials import Credentials
from wodbuster_cli.errors import BookingError, ConfigError, LoginRejected, LoginTimeout

BOX = "demo.wodbuster.com"
EMAIL = "member@example.test"
PASSWORD = "test-password"

EXPECTED_CSP = (
    "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
    "frame-ancestors 'none'; base-uri 'none'"
)
REQUIRED_HEADERS = {
    "cache-control": "no-store",
    "content-security-policy": EXPECTED_CSP,
    "x-content-type-options": "nosniff",
    "referrer-policy": "same-origin",
}


class _ServerRunner:
    """Run web.serve in a thread and expose the announced URL and outcome."""

    def __init__(self, submit, *, open_url=None, timeout=5.0, on_announce=None):
        self.submit = submit
        self.on_announce = on_announce or (lambda _url: None)
        self.open_url = open_url or (lambda _url: None)
        self.timeout = timeout
        self.urls: queue.Queue[str] = queue.Queue()
        self.errors: list[BaseException] = []
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _announce(self, url: str) -> None:
        self.on_announce(url)
        self.urls.put(url)

    def _run(self) -> None:
        try:
            web.serve(
                self.submit,
                announce=self._announce,
                open_url=self.open_url,
                timeout=self.timeout,
            )
        except BaseException as exc:
            self.errors.append(exc)

    def start(self) -> str:
        self._thread.start()
        return self.urls.get(timeout=5.0)

    def join(self) -> BaseException | None:
        self._thread.join(timeout=5.0)
        assert not self._thread.is_alive()
        return self.errors[0] if self.errors else None


def _origin_and_host(url: str) -> tuple[str, str]:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}", parts.netloc


def _raw_http(host: str, port: int, request_bytes: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.create_connection((host, port), timeout=5.0) as sock:
        try:
            sock.sendall(request_bytes)
            sock.shutdown(socket.SHUT_WR)
        except OSError:
            pass
        chunks = []
        while True:
            try:
                chunk = sock.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            chunks.append(chunk)
    raw = b"".join(chunks)
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("latin-1").split("\r\n")
    status = int(lines[0].split(" ", 2)[1])
    headers = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def _post_form(url: str, data: dict[str, str], *, origin: str | None = None, headers: dict[str, str] | None = None):
    default_origin, _ = _origin_and_host(url)
    send_headers = {} if headers is None else dict(headers)
    if origin is not None:
        send_headers["Origin"] = origin
    elif "Origin" not in send_headers:
        send_headers["Origin"] = default_origin
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        return client.post(url, data=data, headers=send_headers)


def test_success():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    parts = urlsplit(url)
    assert parts.hostname == "127.0.0.1"
    assert parts.port is not None

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        page = client.get(url)
        assert page.status_code == 200
        assert (
            "wodbuster-cli. Unofficial, not affiliated with WodBuster. "
            "Your password goes from this computer to wodbuster.com and is not stored."
        ) in page.text
        assert f'action="{parts.path}"' in page.text

        result = client.post(
            url,
            data={"box": f" https://{BOX}/ ", "email": f" {EMAIL} ", "password": f" {PASSWORD} ", "remember": "1"},
            headers={"Origin": f"http://127.0.0.1:{parts.port}"},
        )
        assert result.status_code == 200
        assert "Logged in" in result.text

    assert runner.join() is None
    assert received == [Credentials(BOX, EMAIL, f" {PASSWORD} ", True)]
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", parts.port), timeout=1.0):
            pass


@pytest.mark.parametrize("left", [4, 0, None])
def test_failure_page(left):
    def fail(_creds):
        raise LoginRejected("login rejected; ask the person before trying again", attempts_left=left)

    runner = _ServerRunner(fail)
    url = runner.start()
    result = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert result.status_code == 200
    assert "Login failed: login_rejected" in result.text
    if left is not None:
        assert str(left) in result.text
    err = runner.join()
    assert isinstance(err, LoginRejected)
    assert err.attempts_left == left


def test_internal_error_page():
    def boom(_creds):
        raise RuntimeError("SECRET_INTERNAL")

    runner = _ServerRunner(boom)
    url = runner.start()
    result = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert result.status_code == 200
    assert "Login failed: internal_error" in result.text
    assert "SECRET_INTERNAL" not in result.text
    err = runner.join()
    assert isinstance(err, RuntimeError)


def test_wrong_key_and_paths():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    origin, _ = _origin_and_host(url)

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        for bad in ("/", "/favicon.ico", "/wrong-key"):
            assert client.get(f"{origin}{bad}").status_code == 404
            assert client.post(f"{origin}{bad}", headers={"Origin": origin}).status_code == 404
        assert client.get(url).status_code == 200
        assert client.post(
            url,
            data={"box": BOX, "email": EMAIL, "password": PASSWORD},
            headers={"Origin": origin},
        ).status_code == 200

    assert runner.join() is None
    assert len(received) == 1


def test_idle_connection():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    parts = urlsplit(url)

    idle = socket.create_connection(("127.0.0.1", parts.port), timeout=5.0)
    try:
        with httpx.Client(trust_env=False, timeout=5.0) as client:
            assert client.get(url).status_code == 200
            assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    finally:
        idle.close()
    assert runner.join() is None
    assert len(received) == 1


@pytest.mark.parametrize("origin_template", [None, "null", "http://evil.test", "http://localhost:{port}"])
def test_origin_refused(origin_template):
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    parts = urlsplit(url)
    origin = None if origin_template is None else origin_template.format(port=parts.port)

    with httpx.Client(trust_env=False, timeout=5.0) as client:
        headers = {} if origin is None else {"Origin": origin}
        bad = client.post(url, data={"box": BOX, "email": EMAIL, "password": PASSWORD}, headers=headers)
        assert bad.status_code == 403
        assert received == []

    good = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert good.status_code == 200
    assert runner.join() is None
    assert len(received) == 1


def test_host_refused():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    parts = urlsplit(url)

    status, headers, _ = _raw_http(
        "127.0.0.1",
        parts.port,
        f"GET {parts.path} HTTP/1.1\r\nHost: evil.test:{parts.port}\r\nConnection: close\r\n\r\n".encode(),
    )
    assert status == 403
    for name, value in REQUIRED_HEADERS.items():
        assert headers[name] == value
    assert received == []

    assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    assert runner.join() is None


def test_one_submission():
    entered = threading.Event()
    release = threading.Event()
    calls: list[Credentials] = []

    def slow_submit(creds):
        calls.append(creds)
        entered.set()
        release.wait(timeout=5.0)

    runner = _ServerRunner(slow_submit)
    url = runner.start()
    first_result: list[httpx.Response] = []

    def first_post():
        first_result.append(_post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}))

    t = threading.Thread(target=first_post, daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)

    second = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert second.status_code == 410
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        assert client.get(url).status_code == 410

    release.set()
    t.join(timeout=5.0)
    assert first_result[0].status_code == 200
    assert "Logged in" in first_result[0].text
    assert runner.join() is None
    assert len(calls) == 1


def test_claim_allows_one_submission(monkeypatch):
    # Both requests pass the first check, so only try_claim can refuse the second.
    monkeypatch.setattr(web._State, "is_closed", lambda self: False)
    entered = threading.Event()
    release = threading.Event()
    calls: list[Credentials] = []

    def slow_first(creds):
        calls.append(creds)
        if len(calls) == 1:
            entered.set()
            release.wait(timeout=5.0)

    runner = _ServerRunner(slow_first)
    url = runner.start()
    data = {"box": BOX, "email": EMAIL, "password": PASSWORD}
    t = threading.Thread(target=lambda: _post_form(url, data), daemon=True)
    t.start()
    assert entered.wait(timeout=5.0)
    try:
        second = _post_form(url, data)
    finally:
        release.set()
        t.join(timeout=5.0)
    assert second.status_code == 410
    assert runner.join() is None
    assert len(calls) == 1


def test_claim_after_timeout_is_refused():
    state = web._State()
    assert state.await_outcome(0.01) is True
    assert state.try_claim() is False


class _Notifier:
    """Wake every waiter of a state until the block ends."""

    def __init__(self, state):
        self._state = state
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self._stop.wait(0.01):
            with self._state._cond:
                self._state._cond.notify_all()

    def __enter__(self):
        self._thread.start()

    def __exit__(self, *exc):
        self._stop.set()
        self._thread.join(timeout=5.0)


def test_spurious_wakeup_is_not_a_timeout():
    state = web._State()
    outcomes: list[bool] = []
    waiter = threading.Thread(target=lambda: outcomes.append(state.await_outcome(5.0)), daemon=True)
    waiter.start()
    with _Notifier(state):
        time.sleep(0.2)
        assert outcomes == []
    assert state.try_claim()
    state.finish(None)
    waiter.join(timeout=5.0)
    assert outcomes == [False]


def test_spurious_wakeups_keep_the_deadline():
    state = web._State()
    start = time.monotonic()
    with _Notifier(state):
        assert state.await_outcome(0.3) is True
    assert 0.3 <= time.monotonic() - start < 2.0


@pytest.mark.parametrize("bad", ["box=%FF", "email=%C3%28", "password=%ED%A0%80"])
def test_bad_percent_encoding_keeps_the_submission(bad):
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    origin, _ = _origin_and_host(url)
    good = {"box": BOX, "email": EMAIL, "password": PASSWORD}
    name = bad.split("=")[0]
    body = "&".join([bad, *(f"{k}={v}" for k, v in good.items() if k != name)])
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        resp = client.post(url, content=body, headers={
            "Origin": origin, "Content-Type": "application/x-www-form-urlencoded"})
    assert resp.status_code == 400
    assert received == []
    assert _post_form(url, good).status_code == 200
    assert runner.join() is None
    assert len(received) == 1


@pytest.mark.parametrize("method", ["GET", "POST"])
def test_non_ascii_path(method):
    runner = _ServerRunner(lambda _c: None)
    url = runner.start()
    parts = urlsplit(url)
    status, headers, _ = _raw_http(
        "127.0.0.1", parts.port,
        f"{method} /".encode() + b"\xc3\xb1\xff" + (
            f" HTTP/1.1\r\nHost: {parts.netloc}\r\nOrigin: http://{parts.netloc}\r\n"
            "Content-Length: 0\r\nConnection: close\r\n\r\n").encode())
    assert status == 404
    for name, value in REQUIRED_HEADERS.items():
        assert headers[name] == value
    assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    assert runner.join() is None


def test_huge_content_length():
    runner = _ServerRunner(lambda _c: None)
    url = runner.start()
    parts = urlsplit(url)
    status, headers, _ = _raw_http(
        "127.0.0.1", parts.port,
        (f"POST {parts.path} HTTP/1.1\r\nHost: {parts.netloc}\r\nOrigin: http://{parts.netloc}\r\n"
         f"Content-Type: application/x-www-form-urlencoded\r\nContent-Length: {'9' * 5000}\r\n"
         "Connection: close\r\n\r\n").encode())
    assert status == 413
    for name, value in REQUIRED_HEADERS.items():
        assert headers[name] == value
    assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    assert runner.join() is None


@pytest.mark.parametrize(
    "bad_data",
    [
        {"box": BOX, "email": EMAIL, "password": ""},
        {"box": BOX, "email": "   ", "password": PASSWORD},
        {"box": "evil.example.test", "email": EMAIL, "password": PASSWORD},
    ],
)
def test_invalid_form(bad_data):
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()

    resp = _post_form(url, bad_data)
    assert resp.status_code == 200
    assert "Logged in" not in resp.text
    assert PASSWORD not in resp.text
    assert received == []

    good = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert good.status_code == 200
    assert "Logged in" in good.text
    assert runner.join() is None
    assert len(received) == 1


def test_invalid_form_escapes_echoed_values():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()

    resp = _post_form(
        url,
        {"box": 'bad"><script>alert(1)</script>', "email": 'a"<x>@example.test', "password": ""},
    )
    assert resp.status_code == 200
    assert "<script>" not in resp.text
    assert "&lt;script&gt;" in resp.text
    assert "&quot;" in resp.text

    assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    assert runner.join() is None


def test_body_limit():
    received: list[Credentials] = []
    runner = _ServerRunner(received.append)
    url = runner.start()
    parts = urlsplit(url)
    origin = f"http://127.0.0.1:{parts.port}"

    too_big = b"box=" + b"a" * 8189
    assert len(too_big) == 8193
    status, headers, _ = _raw_http(
        "127.0.0.1",
        parts.port,
        (
            f"POST {parts.path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{parts.port}\r\n"
            f"Origin: {origin}\r\n"
            f"Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: 8193\r\n"
            f"Connection: close\r\n\r\n"
        ).encode()
        + too_big,
    )
    assert status == 413
    for name, value in REQUIRED_HEADERS.items():
        assert headers[name] == value

    for bad_header in (
        "",
        "Content-Length: abc\r\n",
        "Content-Length: \u0665\r\n",
        "Content-Length: 5\r\nContent-Length: 5\r\n",
        "Transfer-Encoding: chunked\r\nContent-Length: 5\r\n",
    ):
        status, _, _ = _raw_http(
            "127.0.0.1",
            parts.port,
            (
                f"POST {parts.path} HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{parts.port}\r\n"
                f"Origin: {origin}\r\n"
                f"Content-Type: application/x-www-form-urlencoded\r\n"
                f"{bad_header}"
                f"Connection: close\r\n\r\n"
            ).encode("utf-8"),
        )
        assert status == 400

    # Wrong media type gives 415; truncated body and bad UTF-8 give 400.
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        r = client.post(
            url,
            content=b'{"box":"demo.wodbuster.com"}',
            headers={"Origin": origin, "Content-Type": "application/json"},
        )
        assert r.status_code == 415

        r_bad_utf8 = client.post(
            url,
            content=b"box=\xff&email=a&password=b",
            headers={"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"},
        )
        assert r_bad_utf8.status_code == 400

    status, _, _ = _raw_http(
        "127.0.0.1",
        parts.port,
        (
            f"POST {parts.path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{parts.port}\r\n"
            f"Origin: {origin}\r\n"
            f"Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: 10\r\n"
            f"Connection: close\r\n\r\nabc"
        ).encode(),
    )
    assert status == 400
    assert received == []

    # Media type before ';' is accepted, and 8192 bytes is within the limit.
    at_limit_prefix = f"box={BOX}&email={EMAIL}&password=".encode()
    at_limit = at_limit_prefix + b"p" * (8192 - len(at_limit_prefix))
    assert len(at_limit) == 8192
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        ok = client.post(
            url,
            content=at_limit,
            headers={"Origin": origin, "Content-Type": "application/x-www-form-urlencoded; charset=utf-8"},
        )
        assert ok.status_code == 200
    assert runner.join() is None
    assert len(received) == 1
    assert len(received[0].password) == 8192 - len(at_limit_prefix)


def test_timeout():
    with pytest.raises(LoginTimeout) as exc:
        web.serve(lambda _c: None, announce=lambda _u: None, open_url=lambda _u: None, timeout=0.1)
    assert exc.value.code == "login_timeout"
    assert exc.value.__context__ is None


def test_submit_outlasts_timeout():
    received: list[Credentials] = []

    def slow(creds):
        time.sleep(0.35)
        received.append(creds)

    runner = _ServerRunner(slow, timeout=0.1)
    url = runner.start()
    result = _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})
    assert result.status_code == 200
    assert "Logged in" in result.text
    assert runner.join() is None
    assert len(received) == 1


def test_headers():
    entered = threading.Event()
    release = threading.Event()

    def slow(_creds):
        entered.set()
        release.wait(timeout=5.0)

    runner = _ServerRunner(slow)
    url = runner.start()
    parts = urlsplit(url)
    origin = f"http://127.0.0.1:{parts.port}"

    responses = []
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        responses.append(client.get(url))  # 200
        responses.append(client.get(f"{origin}/nope"))  # 404
        responses.append(client.post(url, data={"box": BOX}))  # 403 missing origin
        responses.append(client.post(url, content=b"x", headers={"Origin": origin, "Content-Type": "text/plain"}))  # 415
        responses.append(client.put(url))  # 501 via send_error

    status400, headers400, _ = _raw_http(
        "127.0.0.1",
        parts.port,
        (
            f"POST {parts.path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{parts.port}\r\n"
            f"Origin: {origin}\r\n"
            f"Content-Type: application/x-www-form-urlencoded\r\n"
            f"Connection: close\r\n\r\n"
        ).encode(),
    )
    assert status400 == 400
    for name, value in REQUIRED_HEADERS.items():
        assert headers400[name] == value

    status413, headers413, _ = _raw_http(
        "127.0.0.1",
        parts.port,
        (
            f"POST {parts.path} HTTP/1.1\r\n"
            f"Host: 127.0.0.1:{parts.port}\r\n"
            f"Origin: {origin}\r\n"
            f"Content-Type: application/x-www-form-urlencoded\r\n"
            f"Content-Length: 9000\r\n"
            f"Connection: close\r\n\r\n"
        ).encode(),
    )
    assert status413 == 413
    for name, value in REQUIRED_HEADERS.items():
        assert headers413[name] == value

    t = threading.Thread(
        target=lambda: responses.append(_post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD})),
        daemon=True,
    )
    t.start()
    assert entered.wait(timeout=5.0)
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        responses.append(client.get(url))  # 410
    release.set()
    t.join(timeout=5.0)

    assert runner.join() is None
    for resp in responses:
        for name, value in REQUIRED_HEADERS.items():
            assert resp.headers[name] == value


def test_open_url_fails():
    events: list[tuple[str, str]] = []
    received: list[Credentials] = []
    opened = threading.Event()

    def broken_open(url):
        events.append(("open", url))
        opened.set()
        raise OSError("no browser")

    runner = _ServerRunner(received.append, open_url=broken_open,
                           on_announce=lambda url: events.append(("announce", url)))
    url = runner.start()
    assert opened.wait(timeout=5.0)

    assert events == [("announce", url), ("open", url)]
    assert _post_form(url, {"box": BOX, "email": EMAIL, "password": PASSWORD}).status_code == 200
    assert runner.join() is None
    assert len(received) == 1


def test_silent(capsys):
    runner = _ServerRunner(lambda _c: None)
    url = runner.start()
    origin, _ = _origin_and_host(url)
    with httpx.Client(trust_env=False, timeout=5.0) as client:
        client.get(f"{origin}/missing")
        client.get(url)
        client.post(url, data={"box": BOX, "email": EMAIL, "password": PASSWORD})
        client.post(url, data={"box": BOX, "email": EMAIL, "password": PASSWORD}, headers={"Origin": origin})
    assert runner.join() is None
    captured = capsys.readouterr()
    assert captured.out == "" and captured.err == ""


def test_ctrl_c_closes_server():
    announced: list[str] = []

    def interrupt(_url):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        web.serve(lambda _c: None, announce=announced.append, open_url=interrupt, timeout=5.0)

    assert len(announced) == 1
    port = urlsplit(announced[0]).port
    assert port is not None
    with pytest.raises(OSError):
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            pass


def test_open_browser_hides_variables(monkeypatch):
    calls = []
    monkeypatch.setattr(web.subprocess, "Popen", lambda cmd, **kwargs: calls.append(kwargs))
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setenv("DISPLAY", ":0")
    monkeypatch.setenv("WODBUSTER_PASSWORD", PASSWORD)
    monkeypatch.setenv("WODBUSTER_WBAUTH", "x")
    web.open_browser("http://127.0.0.1:1234/k")
    child = calls[0]["env"]
    assert child["DISPLAY"] == ":0"
    assert [name for name in child if name.startswith("WODBUSTER_")] == []


def test_open_browser(monkeypatch):
    calls = []

    def fake_popen(cmd, **kwargs):
        calls.append((cmd, kwargs))
        return SimpleNamespace()

    monkeypatch.setattr(web.subprocess, "Popen", fake_popen)

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    web.open_browser("http://127.0.0.1:1234/k")
    assert calls == []

    monkeypatch.setenv("DISPLAY", ":0")
    web.open_browser("http://127.0.0.1:1234/k")
    assert calls[-1][0] == ["xdg-open", "http://127.0.0.1:1234/k"]
    assert calls[-1][1]["stdin"] is subprocess.DEVNULL
    assert calls[-1][1]["stdout"] is subprocess.DEVNULL
    assert calls[-1][1]["stderr"] is subprocess.DEVNULL
    assert calls[-1][1]["start_new_session"] is True

    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.setenv("WAYLAND_DISPLAY", "wayland-0")
    web.open_browser("http://127.0.0.1:1234/k")
    assert calls[-1][0] == ["xdg-open", "http://127.0.0.1:1234/k"]

    monkeypatch.setattr(sys, "platform", "darwin")
    web.open_browser("http://127.0.0.1:1234/k")
    assert calls[-1][0] == ["open", "http://127.0.0.1:1234/k"]

    monkeypatch.setattr(sys, "platform", "win32")
    before = len(calls)
    web.open_browser("http://127.0.0.1:1234/k")
    assert len(calls) == before

    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(web.subprocess, "Popen", lambda *a, **k: (_ for _ in ()).throw(OSError("no xdg-open")))
    web.open_browser("http://127.0.0.1:1234/k")
