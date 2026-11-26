"""HTTP client for the platform handlers. The only module that sends requests."""

import json
import logging
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from typing import Any

import httpx

from .errors import Blocked, SessionExpired, UnexpectedResponse, Unreachable
from .models import Action, GymClass
from .session import Session

HANDLERS_PATH = "/athlete/handlers/"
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


def _no_constant(name: str) -> None:
    raise ValueError("non-finite number")


def _finite_float(text: str) -> float:
    value = float(text)
    if value in (float("inf"), float("-inf")):
        raise ValueError("non-finite number")
    return value


def _parse_json(body: bytes) -> Any:
    """Return the decoded JSON or None when the body is not valid JSON."""
    try:
        return json.loads(body.decode("utf-8-sig"), parse_constant=_no_constant,
                          parse_float=_finite_float)
    except (ValueError, RecursionError):
        return None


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

    def load_day(self, day: date) -> tuple[GymClass, ...]:
        """Read the classes of one day."""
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
        return tuple(classes)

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
        url = f"{self._base_url}{HANDLERS_PATH}{handler}.ashx"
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
        text = hour.get("Hora")
        parts = HOUR_PATTERN.fullmatch(text) if isinstance(text, str) else None
        values = hour.get("Valores")
        if parts is None or not isinstance(values, list):
            raise _reject()
        h, m, sec = (int(p) for p in parts.groups())
        if h > 23 or m > 59 or sec > 59:
            raise _reject()
        at = time(h, m, sec)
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
