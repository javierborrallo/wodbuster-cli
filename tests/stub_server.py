"""Stub server: a local HTTP server with in-memory state."""

import json
import threading
from collections import deque
from collections.abc import Callable
from datetime import UTC, date, datetime, time
from enum import StrEnum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

from wodbuster_cli.session import Session

HANDLERS_PATH = "/athlete/handlers/"
LOAD = "LoadClass"
BOOK = "Calendario_Inscribir"
CANCEL = "Calendario_Borrar"
HANDLER_NAMES = (LOAD, BOOK, CANCEL)
JSON_TYPE = "text/json; charset=utf-8"
HANG_SECONDS = 1.0
USER_NAME = "Test User"
PHOTO_URL = "https://photos.invalid/{}.jpg"
AJAX_HEADER = "X-Requested-With"
AJAX_VALUE = "XMLHttpRequest"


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


def _ticks(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())


class _Class:
    def __init__(self, id: int, day: date, at: time, activity: str, capacity: int, others: int):
        self.id = id
        self.date = day
        self.time = at
        self.activity = activity
        self.capacity = capacity
        self.others: list[str] = []
        self.next_name = 1
        self.user = False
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
        return "Avisable" if self.count >= self.capacity else "Inscribible"

    def set_state(self, state: str) -> None:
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
        self._failures: dict[str, deque[Failure]] = {name: deque() for name in HANDLER_NAMES}
        self._before: list[Callable[[], None]] = []
        self._after: list[Callable[[], None]] = []
        self._hook_errors: list[Exception] = []
        self.write_count = 0
        self.requests: list[str] = []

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
                  booked: int = 0, state: str | None = None) -> str:
        with self._lock:
            item = _Class(self._next_id, date, time, activity, capacity, booked)
            self._next_id += 1
            if state is not None:
                item.set_state(state)
            self._classes[item.id] = item
            return str(item.id)

    def _get(self, class_id: str) -> _Class:
        return self._classes[int(class_id)]

    def state_of(self, class_id: str) -> str:
        with self._lock:
            return self._get(class_id).state

    def fail_next(self, handler: str, failure: Failure) -> None:
        if handler not in HANDLER_NAMES:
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

    def _begin(self, name: str) -> Failure | None:
        with self._lock:
            self.requests.append(name)
            if name != LOAD:
                self.write_count += 1
            queue = self._failures[name]
            return queue.popleft() if queue else None

    def _run_hooks(self, which: str) -> None:
        with self._lock:
            hooks = self._before if which == "before" else self._after
            taken, hooks[:] = list(hooks), []
        for hook in taken:
            try:
                hook()
            except Exception as error:
                self._hook_errors.append(error)

    def _write(self, name: str, class_id: str, ticks: int | None, failure: Failure | None) -> dict:
        with self._lock:
            try:
                item = self._get(class_id)
            except (KeyError, ValueError):
                item = None
            if item is not None and ticks != _ticks(item.date):
                item = None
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
            return {"Data": [{"Hora": at.strftime("%H:%M:%S"), "Valores": hours[at]} for at in sorted(hours)]}

    @staticmethod
    def _value(item: _Class) -> dict:
        return {
            "TipoEstado": item.state,
            "Valor": {
                "Id": item.id,
                "Nombre": item.activity,
                "Plazas": item.capacity,
                "HoraComienzo": item.time.strftime("%H:%M:%S"),
                "AtletasEntrenando": item.athletes(),
                "AtletasEnListaDeEspera": 0,
            },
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
        stub = self.server.stub
        cookies = dict(
            part.strip().partition("=")[::2] for part in self.headers.get("Cookie", "").split(";")
        )
        return cookies.get(".WBAuth") == stub.session.auth and query.get("idu", [""])[0] == stub.session.idu

    def do_GET(self) -> None:
        parts = urlsplit(self.path)
        name = parts.path.removeprefix(HANDLERS_PATH).removesuffix(".ashx")
        listed = parts.path.startswith(HANDLERS_PATH) and parts.path.endswith(".ashx")
        if not listed or name not in HANDLER_NAMES or self.headers.get(AJAX_HEADER) != AJAX_VALUE:
            self._send(404, "", "text/plain")
            return
        stub = self.server.stub
        query = parse_qs(parts.query)
        failure = stub._begin(name)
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

    def _read(self, failure: Failure | None, ticks: int | None) -> None:
        stub = self.server.stub
        if failure in (Failure.DROP_BEFORE, Failure.DROP_AFTER):
            return
        if failure is Failure.HANG_AFTER and stub._stop.wait(HANG_SECONDS):
            return
        if failure is Failure.BAD_JSON:
            self._send(200, "{not json", JSON_TYPE)
            return
        self._send(200, json.dumps(stub._day(ticks)), JSON_TYPE)

    def _write(self, name: str, failure: Failure | None, query: dict, ticks: int | None) -> None:
        stub = self.server.stub
        stub._run_hooks("before")
        if failure is Failure.DROP_BEFORE:
            stub._run_hooks("after")
            return
        reply = stub._write(name, query.get("id", [""])[0], ticks, failure)
        stub._run_hooks("after")
        if failure is Failure.DROP_AFTER:
            return
        if failure is Failure.HANG_AFTER and stub._stop.wait(HANG_SECONDS):
            return
        if failure is Failure.BAD_JSON:
            self._send(200, "{not json", JSON_TYPE)
            return
        body = stub._day(ticks)
        body["Res"] = reply
        self._send(200, json.dumps(body), JSON_TYPE)
