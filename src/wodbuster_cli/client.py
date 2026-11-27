"""HTTP client for the platform handlers. The only module that sends requests."""

import json
import logging
import math
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import httpx

from .errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from .models import Action, Booking, BoardClass, Day, DayBoards, DayWods, GymClass, Services, Wod
from .session import Session
from .wod import extract_wod_content

HANDLERS_PATH = "/athlete/handlers/"
SERVICES_PATH = "/api/ui/Master_MisServicios"
LOAD = "LoadClass"
HANDLER_OF = {Action.BOOK: "Calendario_Inscribir", Action.CANCEL: "Calendario_Borrar",
              Action.JOIN: "Calendario_Avisar", Action.LEAVE: "Calendario_NoAvisar"}
WAITLIST = (Action.JOIN, Action.LEAVE)
JSON_TYPES = ("text/json", "application/json")
HTML_TYPE = "text/html"
EXPIRED_MARKER = b"401.2"
HOUR_PATTERN = re.compile(r"(\d\d):(\d\d):(\d\d)", re.ASCII)
KNOWN_TYPES = (*JSON_TYPES, HTML_TYPE, "text/plain", "application/xml")
HTTP_LOGGERS = ("httpx", "httpcore")
SECONDS_PER_DAY = 86400
MAX_OPENS_IN_SECONDS = 366 * SECONDS_PER_DAY * 10
EPOCH = date(1970, 1, 1)


def silence_http_loggers() -> None:
    """Silence HTTP library loggers."""
    for name in HTTP_LOGGERS:
        logging.getLogger(name).setLevel(logging.CRITICAL + 1)


def _reject(message: str = "response has an unexpected shape") -> UnexpectedResponse:
    return UnexpectedResponse(message)


def _is_day(value: Any, ticks: str) -> bool:
    """Compare an integer or its decimal text with the requested ticks."""
    return type(value) in (int, str) and str(value) == ticks


def _non_negative_int(value: Any) -> bool:
    return type(value) is int and value >= 0


def _day_of(value: Any) -> date | None:
    """Return the day of a Unix time at 00:00 UTC, or None for any other value."""
    if type(value) is not int or value % SECONDS_PER_DAY != 0:
        return None
    try:
        return EPOCH + timedelta(days=value // SECONDS_PER_DAY)
    except (ValueError, OverflowError):
        return None


def _time_of(text: Any) -> time | None:
    """Return the time of an HH:MM:SS text, or None when the text is not a valid time."""
    parts = HOUR_PATTERN.fullmatch(text) if isinstance(text, str) else None
    if parts is None:
        return None
    h, m, sec = (int(p) for p in parts.groups())
    if h > 23 or m > 59 or sec > 59:
        return None
    return time(h, m, sec)


def _no_constant(name: str) -> None:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError("non-finite number")
    return value


_INVALID_JSON = object()


def _parse_json_text(text: str) -> Any:
    """Return the decoded JSON of a string, or _INVALID_JSON when invalid."""
    try:
        return json.loads(text, parse_constant=_no_constant, parse_float=_finite_float)
    except (ValueError, RecursionError):
        return _INVALID_JSON


def _parse_json(body: bytes) -> Any:
    """Return the decoded JSON or None when the body is not valid JSON."""
    try:
        text = body.decode("utf-8-sig")
    except ValueError:
        return None
    decoded = _parse_json_text(text)
    return None if decoded is _INVALID_JSON else decoded


def _board_id(value: Any) -> str | None:
    """Normalise an integer or non-empty string IdPizarra to str, else None."""
    if type(value) is int:
        return str(value)
    if isinstance(value, str) and value != "":
        return value
    return None


def _parse_opens_in(body: dict[str, Any], *, is_empty: bool) -> float | None:
    """Parse SegundosHastaPublicacion, returning positive seconds only on an empty unpublished day."""
    raw = body.get("SegundosHastaPublicacion")
    if raw is None:
        return None
    if type(raw) not in (int, float):
        raise _reject()
    if type(raw) is float and not math.isfinite(raw):
        raise _reject()
    if raw > MAX_OPENS_IN_SECONDS:
        raise _reject()
    if raw <= 0 or not is_empty:
        return None
    if body.get("TipoNoClases", "") != "":
        return None
    return float(raw)


def _media_type(response: httpx.Response) -> str:
    raw = response.headers.get("content-type", "").split(";")[0].strip().lower()
    if not raw:
        return "none"
    return raw if raw in KNOWN_TYPES else "other"


@dataclass(frozen=True)
class WriteReply:
    correct: bool
    needs_approval: bool
    needs_confirm: bool = False


class WodBusterClient:
    """Context manager. One request per call: no retry, no redirect."""

    def __init__(self, session: Session, *, timeout: float = 20.0) -> None:
        silence_http_loggers()
        self._base_url = session.base_url
        self._idu = session.idu
        self._http = httpx.Client(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            headers={
                "User-Agent": "booking-client/0.1",
                "X-Requested-With": "XMLHttpRequest",
                "Cookie": f".WBAuth={session.auth}",
            },
        )

    def __enter__(self) -> "WodBusterClient":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def __repr__(self) -> str:
        return "WodBusterClient()"

    def _fetch_day(self, day: date) -> tuple[dict[str, Any], tuple[GymClass, ...]]:
        """Read and validate the classes of one day, returning the raw dict and parsed classes."""
        params = self._params(day)
        body = self._get(LOAD, params)
        data = body.get("Data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            raise _reject()
        if not _is_day(body.get("ToDay"), params["ticks"]):
            raise _reject("response is not for the requested day")
        classes: list[GymClass] = []
        seen: set[str] = set()
        for hour in data:
            classes += self._hour(day, hour, seen)
        return body, tuple(classes)

    def load_day(self, day: date) -> tuple[GymClass, ...]:
        """Read the classes of one day."""
        return self._fetch_day(day)[1]

    def load_day_opening(self, day: date) -> Day:
        """Read the classes of one day along with its publication countdown, if any."""
        body, classes = self._fetch_day(day)
        return Day(classes, _parse_opens_in(body, is_empty=not classes))

    def _checked_day(self, day: date) -> tuple[dict[str, Any], list[Any]]:
        """Read one day. Return the body and its Data list after the day check."""
        params = self._params(day)
        body = self._get(LOAD, params)
        data = body.get("Data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            raise _reject()
        if not _is_day(body.get("ToDay"), params["ticks"]):
            raise _reject("response is not for the requested day")
        return body, data

    def load_wods(self, day: date) -> DayWods:
        """Read the WOD boards of one day along with its publication countdown, if any."""
        body, data = self._checked_day(day)
        activities_by_board = self._board_activities(data)
        raw_entries = self._parse_clases_desc(body.get("ClasesDesc"))
        wods = tuple(self._wod(entry, activities_by_board) for entry in raw_entries)
        return DayWods(wods, _parse_opens_in(body, is_empty=(not data and not wods)))

    def load_day_boards(self, day: date) -> DayBoards:
        """Read the classes of one day with the board of each class and the WOD of each board."""
        body, data = self._checked_day(day)
        activities_by_board = self._board_activities(data)
        classes = self._board_classes(data)
        grouped: dict[str, list[Wod]] = {}
        for entry in self._parse_clases_desc(body.get("ClasesDesc")):
            wod = self._wod(entry, activities_by_board)
            grouped.setdefault(_board_id(entry["IdPizarra"]) or "", []).append(wod)
        return DayBoards(classes, tuple((bid, tuple(wods)) for bid, wods in grouped.items()))

    @staticmethod
    def _board_classes(data: list[Any]) -> tuple[BoardClass, ...]:
        classes: list[BoardClass] = []
        seen: set[str] = set()
        for hour in data:
            at = _time_of(hour.get("Hora"))
            if at is None:
                raise _reject()
            for item in hour["Valores"]:
                classes.append(WodBusterClient._board_class(at, item["Valor"], seen))
        return tuple(classes)

    @staticmethod
    def _board_class(at: time, valor: dict[str, Any], seen: set[str]) -> BoardClass:
        raw_id = valor.get("Id")
        if not (type(raw_id) is int or (isinstance(raw_id, str) and raw_id != "")):
            raise _reject()
        class_id = str(raw_id)
        if class_id in seen:
            raise _reject()
        seen.add(class_id)
        raw_board = valor.get("IdPizarra")
        board_id = None if raw_board is None else _board_id(raw_board)
        if raw_board is not None and board_id is None:
            raise _reject()
        return BoardClass(class_id, at, valor["Nombre"], board_id)

    @staticmethod
    def _board_activities(data: list[Any]) -> dict[str, list[str]]:
        by_board: dict[str, list[str]] = {}
        for hour in data:
            if not isinstance(hour, dict):
                raise _reject()
            values = hour.get("Valores")
            if not isinstance(values, list):
                raise _reject()
            for item in values:
                valor = item.get("Valor") if isinstance(item, dict) else None
                if not isinstance(valor, dict):
                    raise _reject()
                name = valor.get("Nombre")
                if not isinstance(name, str) or not name:
                    raise _reject()
                raw_board = valor.get("IdPizarra")
                if raw_board is None:
                    continue
                bid = _board_id(raw_board)
                if bid is None:
                    raise _reject()
                names = by_board.setdefault(bid, [])
                if name not in names:
                    names.append(name)
        return by_board

    @staticmethod
    def _parse_clases_desc(raw: Any) -> list[Any]:
        if raw is None:
            return []
        if isinstance(raw, list):
            return raw
        if isinstance(raw, str):
            if raw.strip() == "":
                return []
            decoded = _parse_json_text(raw)
            if decoded is None:
                return []
            if decoded is _INVALID_JSON or not isinstance(decoded, list):
                raise _reject()
            return decoded
        raise _reject()

    @staticmethod
    def _wod(entry: Any, by_board: dict[str, list[str]]) -> Wod:
        if not isinstance(entry, dict):
            raise _reject()
        bid = _board_id(entry.get("IdPizarra"))
        if bid is None:
            raise _reject()
        raw_board = entry.get("Nombre")
        if raw_board is None:
            board: str | None = None
        elif isinstance(raw_board, str):
            board = raw_board.strip() or None
        else:
            raise _reject()
        raw_desc = entry.get("Descripcion")
        if raw_desc is None:
            desc = ""
        elif isinstance(raw_desc, str):
            desc = raw_desc
        else:
            raise _reject()
        text, images, links = extract_wod_content(desc)
        return Wod(tuple(by_board.get(bid, ())), board, text, images, links)

    def read_services(self) -> Services:
        """Read the bookings, the waits and the credits of the platform window."""
        body = self._get_path(SERVICES_PATH, {"id": self._idu})
        if not isinstance(body, dict):
            raise _reject()
        start = _day_of(body.get("Desde"))
        end = _day_of(body.get("Hasta"))
        credits_end = _day_of(body.get("BonosFechaFin"))
        credits = self._credits(body.get("Bonos"))
        if start is None or end is None or credits_end is None or credits is None or start >= end:
            raise _reject()
        bookings = self._bookings(body.get("Reservas"), False) + self._bookings(body.get("Espera"), True)
        return Services(start, end, credits, credits_end, bookings)

    @staticmethod
    def _credits(value: Any) -> int | None:
        if type(value) not in (int, float):
            return None
        if type(value) is float and (not math.isfinite(value) or value != math.floor(value)):
            return None
        return int(value)

    @staticmethod
    def _bookings(days: Any, waiting: bool) -> tuple[Booking, ...]:
        if not isinstance(days, list):
            raise _reject()
        found: list[Booking] = []
        for entry in days:
            day = _day_of(entry.get("Fecha")) if isinstance(entry, dict) else None
            classes = entry.get("Clases") if isinstance(entry, dict) else None
            if day is None or not isinstance(classes, list):
                raise _reject()
            for item in classes:
                found.append(WodBusterClient._booking(day, item, waiting))
        return tuple(found)

    @staticmethod
    def _booking(day: date, item: Any, waiting: bool) -> Booking:
        if not isinstance(item, dict):
            raise _reject()
        raw_id = item.get("Id")
        at = _time_of(item.get("Hora"))
        id_ok = type(raw_id) is int or (isinstance(raw_id, str) and raw_id != "")
        if not id_ok or at is None:
            raise _reject()
        if not waiting:
            lost, deleted = item.get("Perdida"), item.get("Borrada")
            if not isinstance(lost, bool) or not isinstance(deleted, bool) or lost or deleted:
                raise _reject()
        return Booking(str(raw_id), day, at, waiting)

    def send(self, action: Action, gym_class: GymClass, *, confirm: bool = False) -> WriteReply | None:
        """Send one write request and read the reply. Return None for a waiting list reply."""
        if confirm and action is not Action.CANCEL:
            raise ValueError("confirm applies to cancel only")
        params = self._params(gym_class.date)
        params = {"id": gym_class.id, **params, "connectionId": ""}
        if action is Action.CANCEL:
            params["l"] = "1"
            if confirm:
                params["confirm"] = "1"
        body = self._get(HANDLER_OF[action], params)
        if isinstance(body, dict) and "NeedConfirm" in body:
            need = body["NeedConfirm"]
            if not isinstance(need, bool):
                raise _reject()
            if need:
                if action is Action.CANCEL and not confirm and "Res" not in body:
                    return WriteReply(False, False, True)
                raise _reject()
        if action in WAITLIST:
            if not isinstance(body, dict) or not isinstance(body.get("Data"), list):
                raise _reject()
            if not _is_day(body.get("ToDay"), params["ticks"]):
                raise _reject("response is not for the requested day")
            return None
        reply = body.get("Res") if isinstance(body, dict) else None
        if not isinstance(reply, dict):
            raise _reject()
        correct = reply.get("EsCorrecto")
        needs = reply.get("NeedAdminConfirm")
        if not isinstance(correct, bool):
            raise _reject()
        if correct:
            if not isinstance(needs, bool):
                raise _reject()
            return WriteReply(True, needs)
        if needs is not None and not isinstance(needs, bool):
            raise _reject()
        return WriteReply(False, needs is True)

    def _params(self, day: date) -> dict[str, str]:
        ticks = int(datetime(day.year, day.month, day.day, tzinfo=UTC).timestamp())
        millis = int(datetime.now(UTC).timestamp() * 1000)
        return {"ticks": str(ticks), "idu": self._idu, "_": str(millis)}

    def _get(self, handler: str, params: dict[str, str]) -> Any:
        return self._get_path(f"{HANDLERS_PATH}{handler}.ashx", params)

    def _get_path(self, path: str, params: dict[str, str]) -> Any:
        url = f"{self._base_url}{path}"
        response = None
        failure: type[Exception] | None = None
        kind = ""
        try:
            response = self._http.get(url, params=params)
        except httpx.DecodingError:
            failure = UnexpectedResponse
        except (httpx.HTTPError, httpx.InvalidURL, RuntimeError) as error:
            failure = Unreachable
            kind = type(error).__name__
        if failure is UnexpectedResponse:
            raise UnexpectedResponse("response body cannot be decoded")
        if failure is Unreachable or response is None:
            raise Unreachable(f"platform is unreachable ({kind})" if kind else "platform is unreachable")
        return self._read(response)

    def _read(self, response: httpx.Response) -> Any:
        status = response.status_code
        media = _media_type(response)
        if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
            raise Blocked("request blocked by a challenge")
        if status == 200 and media == HTML_TYPE and EXPIRED_MARKER in response.content:
            raise SessionExpired("session expired")
        if status != 200 or media not in JSON_TYPES:
            raise _reject(f"unexpected response: status {status}, media type {media}")
        body = _parse_json(response.content)
        if body is None:
            raise _reject(f"unreadable body: status {status}, media type {media}")
        return body

    @staticmethod
    def _hour(day: date, hour: Any, seen: set[str]) -> list[GymClass]:
        if not isinstance(hour, dict):
            raise _reject()
        at = _time_of(hour.get("Hora"))
        values = hour.get("Valores")
        if at is None or not isinstance(values, list):
            raise _reject()
        return [WodBusterClient._value(day, at, item, seen) for item in values]

    @staticmethod
    def _value(day: date, at: time, item: Any, seen: set[str]) -> GymClass:
        valor = item.get("Valor") if isinstance(item, dict) else None
        state = item.get("TipoEstado") if isinstance(item, dict) else None
        waiting = item.get("BorrableAviso", False) if isinstance(item, dict) else None
        if not isinstance(valor, dict) or not isinstance(state, str) or not isinstance(waiting, bool):
            raise _reject()
        raw_id = valor.get("Id")
        name = valor.get("Nombre")
        capacity = valor.get("Plazas")
        athletes = valor.get("AtletasEntrenando")
        id_ok = (type(raw_id) is int) or (isinstance(raw_id, str) and raw_id != "")
        if not id_ok or not isinstance(name, str) or not name:
            raise _reject()
        if not _non_negative_int(capacity) or not isinstance(athletes, list):
            raise _reject()
        class_id = str(raw_id)
        if class_id in seen:
            raise _reject()
        seen.add(class_id)
        return GymClass(class_id, day, at, name, capacity, len(athletes), state, waiting and state == "")
