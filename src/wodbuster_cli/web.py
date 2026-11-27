"""Local login page over loopback HTTP."""

import os
import secrets
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs

from .credentials import Credentials
from .errors import BookingError, BoxNotFound, ConfigError, LoginRejected, LoginTimeout
from .login import parse_box

BIND_HOST = "127.0.0.1"
MAX_BODY_BYTES = 8192
FORM_MEDIA_TYPE = "application/x-www-form-urlencoded"
SOCKET_TIMEOUT_SECONDS = 10.0
SECURITY_HEADERS = (
    ("Cache-Control", "no-store"),
    (
        "Content-Security-Policy",
        "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'; "
        "frame-ancestors 'none'; base-uri 'none'",
    ),
    ("X-Content-Type-Options", "nosniff"),
    ("Referrer-Policy", "same-origin"),
)
FORM_NOTICE = (
    "wodbuster-cli. Unofficial, not affiliated with WodBuster. "
    "Your password goes from this computer to wodbuster.com and is not stored."
)


def open_browser(url: str) -> None:
    """Open the login URL in the desktop browser when a display is present."""
    command: list[str] | None = None
    if sys.platform.startswith("linux"):
        if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
            command = ["xdg-open", url]
    elif sys.platform == "darwin":
        command = ["open", url]
    if command is None:
        return
    child_env = {name: value for name, value in os.environ.items() if not name.startswith("WODBUSTER_")}
    try:
        subprocess.Popen(
            command,
            env=child_env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
    except Exception:
        pass


def _valid_box(raw: str) -> str | None:
    try:
        return parse_box(raw)
    except ConfigError:
        return None


def _parse_remember(fields: dict[str, list[str]]) -> bool:
    if "remember" not in fields:
        return False
    return fields["remember"][0].strip().lower() not in ("", "0", "false", "no", "off")


def _form_html(
    action_path: str,
    *,
    box: str = "",
    email: str = "",
    remember: bool = True,
    notice: str = "",
) -> str:
    notice_html = f'<p class="notice">{escape(notice)}</p>' if notice else ""
    checked = " checked" if remember else ""
    return (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        "<title>wodbuster-cli login</title>"
        "<style>"
        "body{font-family:system-ui,sans-serif;max-width:26rem;margin:2rem auto;padding:0 1rem;}"
        "label{display:block;margin-top:.75rem;}"
        "input[type=text],input[type=email],input[type=password]{width:100%;box-sizing:border-box;padding:.4rem;}"
        "button{margin-top:1rem;padding:.5rem 1rem;}"
        ".notice{color:#900;}"
        "</style></head><body>"
        f"<p>{escape(FORM_NOTICE)}</p>"
        f"{notice_html}"
        f'<form method="post" action="{escape(action_path, quote=True)}">'
        '<label>Box host (optional &mdash; leave blank to detect automatically) <input type="text" name="box" '
        f'value="{escape(box, quote=True)}" placeholder="mybox.wodbuster.com"></label>'
        '<label>Email <input type="email" name="email" '
        f'value="{escape(email, quote=True)}" required></label>'
        '<label>Password <input type="password" name="password" required></label>'
        f'<label><input type="checkbox" name="remember" value="1"{checked}> Remember this device</label>'
        '<button type="submit">Log in</button>'
        "</form></body></html>"
    )


def _result_html(error: BaseException | None) -> str:
    if error is None:
        message = "Logged in"
    elif isinstance(error, BoxNotFound):
        message = (
            "Login failed: box_not_found. "
            "Could not detect your box automatically; run auth login --web again and enter your box host."
        )
    elif isinstance(error, BookingError):
        message = f"Login failed: {error.code}"
        if isinstance(error, LoginRejected) and error.attempts_left is not None:
            message = f"{message} (attempts left: {error.attempts_left})"
    else:
        message = "Login failed: internal_error"
    return (
        "<!doctype html>"
        '<html lang="en"><head><meta charset="utf-8">'
        "<title>wodbuster-cli login</title></head><body>"
        f"<p>{escape(message)}</p>"
        "</body></html>"
    )


class _State:
    """Shared submission and timeout state for one server run."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self.submitted = False
        self.timed_out = False
        self.finished = False
        self.error: BaseException | None = None

    def is_closed(self) -> bool:
        with self._cond:
            return self.submitted or self.timed_out

    def try_claim(self) -> bool:
        with self._cond:
            if self.submitted or self.timed_out:
                return False
            self.submitted = True
            self._cond.notify_all()
            return True

    def finish(self, error: BaseException | None) -> None:
        with self._cond:
            self.error = error
            self.finished = True
            self._cond.notify_all()

    def await_outcome(self, timeout: float) -> bool:
        """Wait for submission or timeout, then wait for completion."""
        with self._cond:
            deadline = time.monotonic() + timeout
            while not self.submitted and not self.timed_out:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self._cond.wait(timeout=remaining)
            if not self.submitted:
                self.timed_out = True
                return True
            while not self.finished:
                self._cond.wait()
            return False

    def close(self) -> None:
        with self._cond:
            self.timed_out = True
            self._cond.notify_all()


class _Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        request_handler_class: type[BaseHTTPRequestHandler],
        *,
        expected_path: str,
        submit: Callable[[Credentials], None],
        state: _State,
    ) -> None:
        super().__init__(server_address, request_handler_class)
        port = self.server_address[1]
        self.expected_path = expected_path
        self.expected_host = f"{BIND_HOST}:{port}"
        self.expected_origin = f"http://{BIND_HOST}:{port}"
        self.submit = submit
        self.state = state

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(BaseHTTPRequestHandler):
    timeout = SOCKET_TIMEOUT_SECONDS
    server: _Server

    def log_message(self, format: str, *args: object) -> None:
        pass

    def log_request(self, code: int | str = "-", size: int | str = "-") -> None:
        pass

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        self._send(code, b"", "text/plain; charset=utf-8")

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for name, value in SECURITY_HEADERS:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)
            self.wfile.flush()
        except OSError:
            pass

    def _send_text(self, status: int, text: str) -> None:
        self._send(status, text.encode("utf-8"), "text/plain; charset=utf-8")

    def _send_html(self, status: int, html: str) -> None:
        self._send(status, html.encode("utf-8"), "text/html; charset=utf-8")

    def _check_request_target(self) -> bool:
        hosts = self.headers.get_all("Host", [])
        if len(hosts) != 1:
            self._send_text(400, "bad host")
            return False
        if hosts[0] != self.server.expected_host:
            self._send_text(403, "forbidden host")
            return False
        requested = self.path.encode("utf-8", "surrogateescape")
        if not secrets.compare_digest(requested, self.server.expected_path.encode("ascii")):
            self._send_text(404, "not found")
            return False
        return True

    def _read_post_body(self) -> str | None:
        origins = self.headers.get_all("Origin", [])
        if len(origins) != 1 or origins[0] != self.server.expected_origin:
            self._send_text(403, "forbidden origin")
            return None
        if self.headers.get_all("Transfer-Encoding", []):
            self._send_text(400, "transfer-encoding is not allowed")
            return None
        lengths = self.headers.get_all("Content-Length", [])
        if len(lengths) != 1:
            self._send_text(400, "bad content-length")
            return None
        raw_length = lengths[0].strip()
        if not raw_length or not (raw_length.isascii() and raw_length.isdigit()):
            self._send_text(400, "bad content-length")
            return None
        digits = raw_length.lstrip("0") or "0"
        if len(digits) > len(str(MAX_BODY_BYTES)):
            self._send_text(413, "body too large")
            return None
        length = int(digits)
        if length > MAX_BODY_BYTES:
            self._send_text(413, "body too large")
            return None
        ctypes = self.headers.get_all("Content-Type", [])
        if not ctypes:
            self._send_text(415, "unsupported media type")
            return None
        if len(ctypes) > 1:
            self._send_text(400, "bad content-type")
            return None
        media = ctypes[0].split(";", 1)[0].strip().lower()
        if media != FORM_MEDIA_TYPE:
            self._send_text(415, "unsupported media type")
            return None
        raw_body: bytes | None = None
        try:
            raw_body = self.rfile.read(length) if length else b""
        except OSError:
            raw_body = None
        if raw_body is None or len(raw_body) != length:
            self._send_text(400, "incomplete body")
            return None
        body_text: str | None = None
        try:
            body_text = raw_body.decode("utf-8")
        except UnicodeDecodeError:
            body_text = None
        if body_text is None:
            self._send_text(400, "body is not valid UTF-8")
            return None
        return body_text

    def do_GET(self) -> None:
        if not self._check_request_target():
            return
        if self.server.state.is_closed():
            self._send_text(410, "gone")
            return
        self._send_html(200, _form_html(self.server.expected_path))

    def do_POST(self) -> None:
        if not self._check_request_target():
            return
        body_text = self._read_post_body()
        if body_text is None:
            return
        if self.server.state.is_closed():
            self._send_text(410, "gone")
            return
        fields: dict[str, list[str]] | None = None
        try:
            fields = parse_qs(body_text, keep_blank_values=True, errors="strict")
        except ValueError:
            fields = None
        if fields is None:
            self._send_text(400, "body is not valid UTF-8")
            return
        raw_box = fields.get("box", [""])[0]
        raw_email = fields.get("email", [""])[0]
        password = fields.get("password", [""])[0]
        remember = _parse_remember(fields)
        email = raw_email.strip()
        if raw_box.strip() == "":
            box: str | None = None
            box_ok = True
        else:
            box = _valid_box(raw_box)
            box_ok = box is not None
        if not box_ok or not email or password == "":
            self._send_html(
                200,
                _form_html(
                    self.server.expected_path,
                    box=raw_box,
                    email=raw_email,
                    remember=remember,
                    notice="Enter a valid box host (or leave it blank), email and password.",
                ),
            )
            return
        if not self.server.state.try_claim():
            self._send_text(410, "gone")
            return
        creds = Credentials(box, email, password, remember)
        error: BaseException | None = None
        try:
            self.server.submit(creds)
        except BaseException as exc:
            error = exc
        try:
            self._send_html(200, _result_html(error))
        finally:
            self.server.state.finish(error)


def serve(
    submit: Callable[[Credentials], None],
    *,
    announce: Callable[[str], None],
    open_url: Callable[[str], object] = open_browser,
    timeout: float = 600.0,
) -> None:
    """Run the local login page until one submission finishes or the timeout expires."""
    expected_path = f"/{secrets.token_urlsafe(32)}"
    state = _State()
    server = _Server((BIND_HOST, 0), _Handler, expected_path=expected_path, submit=submit, state=state)
    url = f"http://{BIND_HOST}:{server.server_address[1]}{expected_path}"
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    timed_out = False
    try:
        thread.start()
        announce(url)
        try:
            open_url(url)
        except Exception:
            pass
        timed_out = state.await_outcome(timeout)
    finally:
        state.close()
        server.shutdown()
        server.server_close()
        thread.join()
    if timed_out:
        raise LoginTimeout("login timed out")
    if state.error is not None:
        raise state.error
