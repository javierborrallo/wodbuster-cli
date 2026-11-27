"""Stub server: a local HTTP server with in-memory state."""

import json
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from enum import StrEnum
from typing import Any
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from wodbuster_cli.login import (
    EMAIL_FIELD,
    PASSWORD_FIELD,
    REMEMBER_CHOICES,
    REMEMBER_FIELD,
    RESERVAS_PATH,
    SUBMIT_FIELD,
    Endpoints,
)
from wodbuster_cli.session import Session

HANDLERS_PATH = "/athlete/handlers/"
LOGIN_PATH = "/account/login.aspx"
ROADTOBOX_PATH = "/account/roadtobox.aspx"
REMEMBER_PATH = "/account/remember.aspx"
LOAD = "LoadClass"
BOOK = "Calendario_Inscribir"
CANCEL = "Calendario_Borrar"
JOIN = "Calendario_Avisar"
LEAVE = "Calendario_NoAvisar"
HANDLER_NAMES = (LOAD, BOOK, CANCEL, JOIN, LEAVE)
SERVICES = "Master_MisServicios"
SERVICES_PATH = "/api/ui/Master_MisServicios"
WRITE_NAMES = (BOOK, CANCEL, JOIN, LEAVE)
WAITLIST_HANDLERS = (JOIN, LEAVE)
JSON_TYPE = "text/json; charset=utf-8"
SERVICES_TYPE = "application/json; charset=utf-8"
HTML_TYPE = "text/html; charset=utf-8"
HANG_SECONDS = 1.0
USER_NAME = "Test User"
PHOTO_URL = "https://photos.invalid/{}.jpg"
AJAX_HEADER = "X-Requested-With"
AJAX_VALUE = "XMLHttpRequest"
REMEMBER_MAX_AGE = 45 * 86400


class Failure(StrEnum):
    EXPIRED = "expired"
    CHALLENGE = "challenge"
    REJECT = "reject"
    ADMIN_FLAG = "admin_flag"
    ADMIN_REJECT = "admin_reject"
    DROP_BEFORE = "drop_before"
    DROP_AFTER = "drop_after"
    HANG_AFTER = "hang_after"
    BAD_JSON = "bad_json"
    FALSE_SUCCESS = "false_success"
    NEED_CONFIRM = "need_confirm"
    NEED_CONFIRM_TEXT = "need_confirm_text"


class LoginMode(StrEnum):
    OK = "ok"
    NO_REMEMBER_PAGE = "no_remember_page"
    REJECT = "reject"
    REJECT_NO_COUNT = "reject_no_count"
    STRANGE_PAGE = "strange_page"
    STRANGE_AFTER_REMEMBER = "strange_after_remember"
    CHALLENGE_GET = "challenge_get"
    CHALLENGE_POST = "challenge_post"
    CHALLENGE_REMEMBER = "challenge_remember"
    REDIRECT_AWAY = "redirect_away"
    REDIRECT_LOOP = "redirect_loop"
    NO_IDU = "no_idu"
    TWO_IDU = "two_idu"
    REPEATED_IDU = "repeated_idu"
    BAD_LOADCLASS = "bad_loadclass"
    SESSION_COOKIE = "session_cookie"


class RoadToBoxMode(StrEnum):
    OK = "ok"
    SCHEME_RELATIVE = "scheme_relative"
    NON_BOX_REDIRECT = "non_box_redirect"
    CHOOSER_200 = "chooser_200"
    LOGIN_200 = "login_200"
    LOGIN_REDIRECT = "login_redirect"
    REDIRECT_AWAY = "redirect_away"
    MISSING_LOCATION = "missing_location"
    CHALLENGE = "challenge"
    SERVER_ERROR = "server_error"
    ROTATE_COOKIE = "rotate_cookie"


def _ticks(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


class _Class:
    def __init__(self, id: int, day: date, at: time, activity: str, capacity: int, others: int,
                 late: bool = False, board_id: Any = None):
        self.id = id
        self.date = day
        self.time = at
        self.activity = activity
        self.capacity = capacity
        self.others: list[str] = []
        self.next_name = 1
        self.user = False
        self.waiting = False
        self.late = late
        self.board_id = board_id
        self.override: str | None = None
        self.add_others(others)

    def add_others(self, count: int) -> None:
        for _ in range(count):
            self.others.append(f"Athlete {self.next_name}")
            self.next_name += 1

    @property
    def count(self) -> int:
        return len(self.others) + (1 if self.user else 0)

    @property
    def state(self) -> str:
        if self.override is not None:
            return self.override
        if self.user:
            return "Borrable"
        if self.waiting:
            return ""
        return "Avisable" if self.count >= self.capacity else "Inscribible"

    def set_state(self, state: str) -> None:
        self.waiting = False
        if state == "Borrable":
            self.user = True
            self.override = None
        else:
            self.user = False
            self.override = state

    def athletes(self) -> list[dict]:
        names = ([USER_NAME] if self.user else []) + self.others
        return [{"Id": 1000 + i, "DisplayName": name, "UrlFoto": PHOTO_URL.format(1000 + i)}
                for i, name in enumerate(names)]


class StubServer:
    """Context manager. Serves the three handlers on 127.0.0.1."""

    def __init__(self) -> None:
        self.session = Session("http://127.0.0.1", "a" * 40, "0123456789abcdef" * 2)
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._next_id = 1
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self._clear()

    def _clear(self) -> None:
        self._classes: dict[int, _Class] = {}
        self._failures: dict[str, deque[Failure]] = {name: deque() for name in (*HANDLER_NAMES, SERVICES)}
        self._listed: set[int] = set()
        self._ghosts: list[tuple[int, date, time]] = []
        self.window: tuple[date, date] = (date(2026, 10, 26), date(2026, 12, 6))
        self.bonos: Any = 2.0
        self.bonos_end: date = date(2026, 11, 28)
        self.services_params: list[dict[str, str]] = []
        self._before: list[Callable[[], None]] = []
        self._after: list[Callable[[], None]] = []
        self._hook_errors: list[Exception] = []
        self.write_count = 0
        self.write_params: list[dict[str, str]] = []
        self.today_shift = 0
        self._day_opens_in: dict[int, Any] = {}
        self._day_no_classes: dict[int, Any] = {}
        self._day_wods: dict[int, Any] = {}
        self._day_raw_data: dict[int, Any] = {}
        self.requests: list[str] = []
        self.login_mode = LoginMode.OK
        self.roadtobox_mode = RoadToBoxMode.OK
        self.roadtobox_box = "stubbox"
        self.rotated_auth = "r" * 40
        self.used_boxes: list[str] = []
        self.login_posts: list[dict[str, str]] = []
        self.login_requests: list[tuple[str, str]] = []
        self.login_headers: list[dict[str, str]] = []
        self.user_agents: list[str] = []
        self.redirect_target = "http://127.0.0.1:1/"
        self.stub_page_marker = "STUB_PAGE_MARKER"
        self.login_submit_value = "Sign in"
        self.login_hidden_tokens = (
            {"__VIEWSTATE": "stub-login-state", "__EVENTVALIDATION": "stub-login-valid"},
            {"__EVENTTARGET": "", "__VIEWSTATE": "stub-remember-state"},
        )

    def login_endpoints(self) -> Endpoints:
        """Return Endpoints pointing to this stub server."""
        port = self._server.server_address[1]
        base = f"http://127.0.0.1:{port}"

        def allowed(url: str) -> bool:
            if any(ord(c) <= 0x20 or ord(c) == 0x7F or c.isspace() or c == "\\" for c in url):
                return False
            try:
                parts = urlsplit(url)
                url_port = parts.port
            except ValueError:
                return False
            return (
                parts.scheme == "http"
                and parts.username is None
                and parts.password is None
                and parts.hostname == "127.0.0.1"
                and url_port == port
            )

        def base_url_for(box: str) -> str:
            with self._lock:
                self.used_boxes.append(box)
            return base

        def box_from_url(url: str) -> str | None:
            parts = urlsplit(url)
            segments = [s for s in parts.path.split("/") if s]
            if len(segments) >= 2 and segments[0] == "box":
                return f"{segments[1]}.wodbuster.com"
            return None

        return Endpoints(f"{base}{LOGIN_PATH}", base_url_for, allowed, f"{base}{ROADTOBOX_PATH}", box_from_url)

    def __enter__(self) -> "StubServer":
        self._stop.clear()
        self._server = _Server(("127.0.0.1", 0), _Handler)
        self._server.stub = self
        port = self._server.server_address[1]
        self.session = Session(f"http://127.0.0.1:{port}", self.session.auth, self.session.idu)
        self._thread = threading.Thread(target=self._server.serve_forever, args=(0.05,), daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc) -> None:
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        if self._hook_errors and exc[0] is None:
            raise self._hook_errors[0]

    def add_class(self, date: date, time: time, activity: str, *, capacity: int = 10,
                  booked: int = 0, state: str | None = None, waiting: bool = False,
                  late: bool = False, board_id: Any = None) -> str:
        with self._lock:
            item = _Class(self._next_id, date, time, activity, capacity, booked, late, board_id)
            self._next_id += 1
            if state is not None:
                item.set_state(state)
            item.waiting = waiting
            self._classes[item.id] = item
            return str(item.id)

    def listed(self, class_id: str) -> None:
        """Mark a class as a past booking: it appears in Reservas whatever its state."""
        with self._lock:
            self._listed.add(self._get(class_id).id)

    def set_day_opening(self, day: date, opens_in: Any = None, *,
                        no_classes: Any = "", include_opens_in: bool = True) -> None:
        """Configure SegundosHastaPublicacion and TipoNoClases for one day."""
        with self._lock:
            t = _ticks(day)
            if include_opens_in:
                self._day_opens_in[t] = opens_in
            else:
                self._day_opens_in.pop(t, None)
            self._day_no_classes[t] = no_classes

    def set_day_wods(self, day: date, entries: list[dict[str, Any]] | None = None, *,
                     raw: Any = ..., raw_data: Any = ...) -> None:
        """Configure ClasesDesc (JSON-encoded string by default) and optional raw Data for one day."""
        with self._lock:
            t = _ticks(day)
            if raw is not ...:
                self._day_wods[t] = raw
            elif entries is not None:
                self._day_wods[t] = json.dumps(entries)
            else:
                self._day_wods.pop(t, None)
            if raw_data is not ...:
                self._day_raw_data[t] = raw_data

    def add_ghost_booking(self, day: date, at: time) -> str:
        """Add a Reservas item whose id no class has."""
        with self._lock:
            ghost_id = self._next_id
            self._next_id += 1
            self._ghosts.append((ghost_id, day, at))
            return str(ghost_id)

    def _get(self, class_id: str) -> _Class:
        return self._classes[int(class_id)]

    def waiting_of(self, class_id: str) -> bool:
        with self._lock:
            return self._get(class_id).waiting

    def state_of(self, class_id: str) -> str:
        with self._lock:
            return self._get(class_id).state

    def fail_next(self, handler: str, failure: Failure) -> None:
        if handler not in self._failures:
            raise ValueError(f"unknown handler: {handler}")
        with self._lock:
            self._failures[handler].append(Failure(failure))

    def fill(self, class_id: str) -> None:
        with self._lock:
            item = self._get(class_id)
            item.add_others(max(0, item.capacity - item.count))

    def edit(self, class_id: str, *, time: time | None = None, activity: str | None = None,
             state: str | None = None) -> None:
        with self._lock:
            item = self._get(class_id)
            if time is not None:
                item.time = time
            if activity is not None:
                item.activity = activity
            if state is not None:
                item.set_state(state)

    def remove(self, class_id: str) -> None:
        with self._lock:
            del self._classes[int(class_id)]

    def after_write(self, hook: Callable[[], None]) -> None:
        with self._lock:
            self._after.append(hook)

    def before_write(self, hook: Callable[[], None]) -> None:
        with self._lock:
            self._before.append(hook)

    def reset(self) -> None:
        with self._lock:
            self._clear()

    # Called by the request handler.

    def _begin(self, name: str, query: dict[str, list[str]]) -> Failure | None:
        with self._lock:
            self.requests.append(name)
            if name in WRITE_NAMES:
                self.write_count += 1
                self.write_params.append({key: values[0] for key, values in query.items()})
            queue = self._failures[name]
            return queue.popleft() if queue else None

    def _begin_services(self, query: dict[str, list[str]]) -> Failure | None:
        with self._lock:
            self.requests.append(SERVICES)
            self.services_params.append({key: values[0] for key, values in query.items()})
            queue = self._failures[SERVICES]
            return queue.popleft() if queue else None

    def _services(self) -> dict:
        """Build the Master_MisServicios reply from the classes."""
        with self._lock:
            booked: dict[date, list[dict]] = {}
            waiting: dict[date, list[dict]] = {}
            for item in self._classes.values():
                if item.user or item.id in self._listed:
                    booked.setdefault(item.date, []).append(self._booking(item.id, item.time))
                if item.waiting:
                    waiting.setdefault(item.date, []).append({
                        "Hora": item.time.strftime("%H:%M:%S"), "Id": item.id, "IdTipoEntrenamiento": 1})
            for ghost_id, day, at in self._ghosts:
                booked.setdefault(day, []).append(self._booking(ghost_id, at))
            return {
                "Desde": _ticks(self.window[0]),
                "Hasta": _ticks(self.window[1]),
                "Bonos": self.bonos,
                "BonosFechaFin": _ticks(self.bonos_end),
                "DiasCortesia": 0,
                "Domiciliado": False,
                "Pivot": None,
                "Feedback": "stub-feedback",
                "Reservas": [{"Fecha": _ticks(day), "Clases": booked[day]} for day in booked],
                "Espera": [{"Fecha": _ticks(day), "Clases": waiting[day]} for day in waiting],
            }

    @staticmethod
    def _booking(class_id: int, at: time) -> dict:
        return {"Id": class_id, "IdTipoEntrenamiento": 1, "TipoReserva": 1, "Perdida": False,
                "Borrada": False, "Hora": at.strftime("%H:%M:%S"), "Puntuacion": None}

    def _run_hooks(self, which: str) -> None:
        with self._lock:
            hooks = self._before if which == "before" else self._after
            taken, hooks[:] = list(hooks), []
        for hook in taken:
            try:
                hook()
            except Exception as error:
                self._hook_errors.append(error)

    def _write(self, name: str, class_id: str, ticks: int | None, failure: Failure | None,
               query: dict[str, list[str]]) -> dict | None:
        with self._lock:
            try:
                item = self._get(class_id)
            except (KeyError, ValueError):
                item = None
            if item is not None and ticks != _ticks(item.date):
                item = None
            if failure is Failure.NEED_CONFIRM:
                return {"NeedConfirm": True}
            if failure is Failure.NEED_CONFIRM_TEXT:
                return {"NeedConfirm": "yes"}
            if name in WAITLIST_HANDLERS:
                if name == JOIN and item is not None and not item.user and not item.waiting \
                        and item.override is None and item.count >= item.capacity:
                    item.waiting = True
                if name == LEAVE and item is not None and item.waiting:
                    item.waiting = False
                return None
            if name == BOOK:
                allowed = item is not None and item.state == "Inscribible" and item.count < item.capacity
            else:
                allowed = item is not None and item.state == "Borrable"
            if failure is Failure.REJECT:
                return {"EsCorrecto": False}
            if failure is Failure.ADMIN_REJECT:
                return {"EsCorrecto": False, "NeedAdminConfirm": True}
            if failure is Failure.FALSE_SUCCESS:
                return {"EsCorrecto": True, "NeedAdminConfirm": False}
            if allowed and name == CANCEL and item.late and query.get("confirm", [""])[0] != "1":
                return {"NeedConfirm": True}
            if not allowed:
                return {"EsCorrecto": False}
            item.user = name == BOOK
            item.override = None
            return {"EsCorrecto": True, "NeedAdminConfirm": failure is Failure.ADMIN_FLAG}

    def _day(self, ticks: int | None) -> dict:
        with self._lock:
            hours: dict[time, list[dict]] = {}
            if ticks is not None:
                for item in self._classes.values():
                    if _ticks(item.date) == ticks:
                        hours.setdefault(item.time, []).append(self._value(item))
            body: dict[str, Any] = {
                "ToDay": None if ticks is None else ticks + self.today_shift,
                "Data": (self._day_raw_data[ticks]
                         if ticks is not None and ticks in self._day_raw_data
                         else [{"Hora": at.strftime("%H:%M:%S"), "Valores": hours[at]} for at in sorted(hours)]),
            }
            if ticks is not None and ticks in self._day_opens_in:
                body["SegundosHastaPublicacion"] = self._day_opens_in[ticks]
            if ticks is not None and ticks in self._day_no_classes:
                body["TipoNoClases"] = self._day_no_classes[ticks]
            if ticks is not None and ticks in self._day_wods:
                body["ClasesDesc"] = self._day_wods[ticks]
            return body

    @staticmethod
    def _value(item: _Class) -> dict:
        return {
            "TipoEstado": item.state,
            "Valor": {
                "Id": item.id,
                "Nombre": item.activity,
                "IdPizarra": item.board_id,
                "Plazas": item.capacity,
                "HoraComienzo": item.time.strftime("%H:%M:%S"),
                "AtletasEntrenando": item.athletes(),
                "AtletasEnListaDeEspera": 1 if item.waiting else 0,
            },
            "BorrableAviso": item.waiting,
        }


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    stub: StubServer

    def handle_error(self, request, client_address) -> None:
        pass


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def _send(self, status: int, body: str, content_type: str, headers: dict | None = None) -> None:
        data = body.encode()
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            for key, value in (headers or {}).items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _expired(self) -> None:
        self._send(200, "<html><body>401.2 Unauthorized</body></html>", "text/html")

    def _challenge(self) -> None:
        self._send(403, "<html><title>Just a moment...</title></html>", "text/html",
                   {"cf-mitigated": "challenge"})

    def _authorised(self, query: dict) -> bool:
        return self._has_cookie() and query.get("idu", [""])[0] == self.server.stub.session.idu

    def _has_cookie(self) -> bool:
        stub = self.server.stub
        cookies = dict(
            part.strip().partition("=")[::2] for part in self.headers.get("Cookie", "").split(";")
        )
        return cookies.get(".WBAuth") == stub.session.auth

    def _hidden_inputs(self, tokens: dict[str, str]) -> str:
        return "".join(
            f'<input type="hidden" name="{escape(k)}" value="{escape(v)}">'
            for k, v in tokens.items()
        )

    def _login_html(self, notice: str = "") -> str:
        stub = self.server.stub
        hidden = self._hidden_inputs(stub.login_hidden_tokens[0])
        return (
            f"<html><body><h1>{stub.stub_page_marker}</h1>{notice}"
            f'<form method="post" action="{LOGIN_PATH}">'
            f"{hidden}"
            f'<input type="text" name="{escape(EMAIL_FIELD)}">'
            f'<input type="password" name="{escape(PASSWORD_FIELD)}">'
            f'<input type="submit" name="{escape(SUBMIT_FIELD)}" value="{escape(stub.login_submit_value)}">'
            f"</form></body></html>"
        )

    def _remember_html(self) -> str:
        stub = self.server.stub
        hidden = self._hidden_inputs(stub.login_hidden_tokens[1])
        radios = "".join(
            f'<input type="radio" name="{escape(REMEMBER_FIELD)}" value="{escape(choice)}">'
            for choice in REMEMBER_CHOICES.values()
        )
        return (
            f"<html><body><h1>{stub.stub_page_marker}</h1>"
            f'<form method="post" action="{REMEMBER_PATH}">'
            f"{hidden}{radios}"
            f"</form></body></html>"
        )

    def _auth_cookie_header(self) -> str:
        stub = self.server.stub
        if stub.login_mode is LoginMode.SESSION_COOKIE:
            return f".WBAuth={stub.session.auth}; Path=/; HttpOnly"
        return f".WBAuth={stub.session.auth}; Path=/; Max-Age={REMEMBER_MAX_AGE}; HttpOnly"

    def _record_login_request(self, method: str, path: str) -> None:
        stub = self.server.stub
        headers = {k.lower(): v for k, v in self.headers.items()}
        with stub._lock:
            stub.login_requests.append((method, path))
            stub.login_headers.append(headers)
            stub.user_agents.append(self.headers.get("User-Agent", ""))

    def do_GET(self) -> None:
        stub = self.server.stub
        parts = urlsplit(self.path)
        if parts.path == LOGIN_PATH:
            self._record_login_request("GET", parts.path)
            self._get_login()
            return
        if parts.path == ROADTOBOX_PATH:
            self._record_login_request("GET", parts.path)
            self._get_roadtobox()
            return
        if parts.path == REMEMBER_PATH:
            self._record_login_request("GET", parts.path)
            self._send(200, self._remember_html(), HTML_TYPE)
            return
        if parts.path == RESERVAS_PATH:
            self._record_login_request("GET", parts.path)
            self._get_reservas()
            return
        if parts.path == SERVICES_PATH:
            self._get_services(parts)
            return
        name = parts.path.removeprefix(HANDLERS_PATH).removesuffix(".ashx")
        listed = parts.path.startswith(HANDLERS_PATH) and parts.path.endswith(".ashx")
        if not listed or name not in HANDLER_NAMES or self.headers.get(AJAX_HEADER) != AJAX_VALUE:
            self._send(404, "", "text/plain")
            return
        with stub._lock:
            stub.user_agents.append(self.headers.get("User-Agent", ""))
        query = parse_qs(parts.query, keep_blank_values=True)
        failure = stub._begin(name, query)
        if failure is Failure.CHALLENGE:
            self._challenge()
            return
        if failure is Failure.EXPIRED or not self._authorised(query):
            self._expired()
            return
        try:
            ticks = int(query.get("ticks", [""])[0])
        except ValueError:
            ticks = None
        if name == LOAD:
            self._read(failure, ticks)
        else:
            self._write(name, failure, query, ticks)

    def _get_services(self, parts) -> None:
        stub = self.server.stub
        if self.headers.get(AJAX_HEADER) != AJAX_VALUE:
            self._send(404, "", "text/plain")
            return
        with stub._lock:
            stub.user_agents.append(self.headers.get("User-Agent", ""))
        query = parse_qs(parts.query, keep_blank_values=True)
        failure = stub._begin_services(query)
        if failure is Failure.CHALLENGE:
            self._challenge()
            return
        authorised = self._has_cookie() and query.get("id", [""])[0] == stub.session.idu
        if failure is Failure.EXPIRED or not authorised:
            self._expired()
            return
        self._read_services(failure)

    def _read_services(self, failure: Failure | None) -> None:
        stub = self.server.stub
        if failure in (Failure.DROP_BEFORE, Failure.DROP_AFTER):
            return
        if failure is Failure.HANG_AFTER and stub._stop.wait(HANG_SECONDS):
            return
        if failure is Failure.BAD_JSON:
            self._send(200, "{not json", SERVICES_TYPE)
            return
        self._send(200, json.dumps(stub._services()), SERVICES_TYPE)

    def _get_login(self) -> None:
        stub = self.server.stub
        mode = stub.login_mode
        if mode is LoginMode.CHALLENGE_GET:
            self._challenge()
            return
        if mode is LoginMode.REDIRECT_AWAY:
            self._send(302, "", HTML_TYPE, {"Location": stub.redirect_target})
            return
        if mode is LoginMode.REDIRECT_LOOP:
            self._send(302, "", HTML_TYPE, {"Location": LOGIN_PATH})
            return
        if mode is LoginMode.STRANGE_PAGE:
            self._send(200, f"<html><body>{stub.stub_page_marker} Maintenance</body></html>", HTML_TYPE)
            return
        self._send(200, self._login_html(), HTML_TYPE)

    def _get_roadtobox(self) -> None:
        stub = self.server.stub
        if not self._has_cookie():
            self._expired()
            return
        mode = stub.roadtobox_mode
        if mode is RoadToBoxMode.CHALLENGE:
            self._challenge()
            return
        if mode is RoadToBoxMode.SERVER_ERROR:
            self._send(500, "<html><body>Error</body></html>", HTML_TYPE)
            return
        if mode is RoadToBoxMode.MISSING_LOCATION:
            self._send(302, "", HTML_TYPE)
            return
        if mode is RoadToBoxMode.REDIRECT_AWAY:
            self._send(302, "", HTML_TYPE, {"Location": stub.redirect_target})
            return
        if mode is RoadToBoxMode.LOGIN_REDIRECT:
            self._send(302, "", HTML_TYPE, {"Location": LOGIN_PATH})
            return
        if mode is RoadToBoxMode.LOGIN_200:
            self._send(200, self._login_html(), HTML_TYPE)
            return
        if mode is RoadToBoxMode.CHOOSER_200:
            self._send(200, f"<html><body>{stub.stub_page_marker} Choose a box</body></html>", HTML_TYPE)
            return
        if mode is RoadToBoxMode.NON_BOX_REDIRECT:
            self._send(302, "", HTML_TYPE, {"Location": "/account/select.aspx"})
            return
        if mode is RoadToBoxMode.SCHEME_RELATIVE:
            port = self.server.server_address[1]
            self._send(302, "", HTML_TYPE, {"Location": f"//127.0.0.1:{port}/box/{stub.roadtobox_box}/user"})
            return
        if mode is RoadToBoxMode.ROTATE_COOKIE:
            with stub._lock:
                stub.session = Session(stub.session.base_url, stub.rotated_auth, stub.session.idu)
            self._send(
                302, "", HTML_TYPE,
                {
                    "Location": f"/box/{stub.roadtobox_box}/user",
                    "Set-Cookie": f".WBAuth={stub.rotated_auth}; Path=/; Max-Age={REMEMBER_MAX_AGE}; HttpOnly",
                },
            )
            return
        self._send(302, "", HTML_TYPE, {"Location": f"/box/{stub.roadtobox_box}/user"})

    def _get_reservas(self) -> None:
        stub = self.server.stub
        if not self._has_cookie():
            self._expired()
            return
        mode = stub.login_mode
        if mode is LoginMode.NO_IDU:
            body = f"<html><body>{stub.stub_page_marker}</body></html>"
        elif mode is LoginMode.TWO_IDU:
            body = f'<html><body>{stub.stub_page_marker} {stub.session.idu} {"f" * 32}</body></html>'
        elif mode is LoginMode.REPEATED_IDU:
            body = f"<html><body>{stub.stub_page_marker} {stub.session.idu} {stub.session.idu}</body></html>"
        else:
            body = f"<html><body>{stub.stub_page_marker} {stub.session.idu}</body></html>"
        self._send(200, body, HTML_TYPE)

    def do_POST(self) -> None:
        stub = self.server.stub
        parts = urlsplit(self.path)
        if parts.path not in (LOGIN_PATH, REMEMBER_PATH):
            self._send(404, "", "text/plain")
            return
        self._record_login_request("POST", parts.path)
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length).decode("utf-8", errors="replace") if length else ""
        form = {key: values[0] for key, values in parse_qs(raw, keep_blank_values=True).items()}
        with stub._lock:
            stub.login_posts.append(form)
        mode = stub.login_mode
        if parts.path == LOGIN_PATH:
            if mode is LoginMode.CHALLENGE_POST:
                self._challenge()
                return
            if mode is LoginMode.REJECT:
                notice = f'<div class="Warning">{stub.stub_page_marker} Invalid password, te quedan 4 intentos.</div>'
                self._send(200, self._login_html(notice), HTML_TYPE)
                return
            if mode is LoginMode.REJECT_NO_COUNT:
                notice = f'<div class="Warning">{stub.stub_page_marker} Invalid password.</div>'
                self._send(200, self._login_html(notice), HTML_TYPE)
                return
            if mode is LoginMode.NO_REMEMBER_PAGE:
                self._send(302, "", HTML_TYPE, {"Location": RESERVAS_PATH, "Set-Cookie": self._auth_cookie_header()})
                return
            self._send(302, "", HTML_TYPE, {"Location": REMEMBER_PATH})
            return
        if mode is LoginMode.CHALLENGE_REMEMBER:
            self._challenge()
            return
        if mode is LoginMode.STRANGE_AFTER_REMEMBER:
            self._send(200, f"<html><body>{stub.stub_page_marker} Unexpected page</body></html>", HTML_TYPE)
            return
        self._send(302, "", HTML_TYPE, {"Location": RESERVAS_PATH, "Set-Cookie": self._auth_cookie_header()})

    def _read(self, failure: Failure | None, ticks: int | None) -> None:
        stub = self.server.stub
        if failure in (Failure.DROP_BEFORE, Failure.DROP_AFTER):
            return
        if failure is Failure.HANG_AFTER and stub._stop.wait(HANG_SECONDS):
            return
        if failure is Failure.BAD_JSON or (failure is None and stub.login_mode is LoginMode.BAD_LOADCLASS):
            self._send(200, "{not json", JSON_TYPE)
            return
        self._send(200, json.dumps(stub._day(ticks)), JSON_TYPE)

    def _write(self, name: str, failure: Failure | None, query: dict, ticks: int | None) -> None:
        stub = self.server.stub
        stub._run_hooks("before")
        if failure is Failure.DROP_BEFORE:
            stub._run_hooks("after")
            return
        reply = stub._write(name, query.get("id", [""])[0], ticks, failure, query)
        stub._run_hooks("after")
        if failure is Failure.DROP_AFTER:
            return
        if failure is Failure.HANG_AFTER and stub._stop.wait(HANG_SECONDS):
            return
        if failure is Failure.BAD_JSON:
            self._send(200, "{not json", JSON_TYPE)
            return
        if reply is not None and "NeedConfirm" in reply:
            self._send(200, json.dumps(reply), JSON_TYPE)
            return
        body = stub._day(ticks)
        if name not in WAITLIST_HANDLERS:
            body["Res"] = reply
        self._send(200, json.dumps(body), JSON_TYPE)
