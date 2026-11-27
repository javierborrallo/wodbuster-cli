"""Form login over HTTP."""

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from html.parser import HTMLParser
import re
from urllib.parse import urljoin, urlsplit

import httpx

from .client import WodBusterClient, silence_http_loggers
from .errors import (
    Blocked,
    BookingError,
    BoxNotFound,
    ConfigError,
    LoginRejected,
    SessionExpired,
    UnexpectedResponse,
    Unreachable,
)
from .session import Session, make_session
from .store import SavedSession

LOGIN_URL = "https://wodbuster.com/account/login.aspx"
ROADTOBOX_URL = "https://wodbuster.com/account/roadtobox.aspx"
RESERVAS_PATH = "/athlete/reservas.aspx"
RESERVED_HOSTS = frozenset({"wodbuster.com", "www.wodbuster.com", "my.wodbuster.com"})
PREFIX = "ctl00$ctl00$body$body$"
EMAIL_FIELD = f"{PREFIX}CtlLogin$IoEmail"
PASSWORD_FIELD = f"{PREFIX}CtlLogin$IoPassword"
SUBMIT_FIELD = f"{PREFIX}CtlLogin$CtlAceptar"
REMEMBER_FIELD = f"{PREFIX}CtlConfiar$dispositivo"
REMEMBER_CHOICES = {True: "CtlSeguro", False: "CtlNoSeguro"}
REMEMBER_TARGETS = {True: f"{PREFIX}CtlConfiar$CtlSeguro", False: f"{PREFIX}CtlConfiar$CtlNoSeguro"}
REDIRECT_CODES = (301, 302, 303)
MAX_REDIRECTS = 5

LABEL_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", re.ASCII)
BOX_HOST_PATTERN = re.compile(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.wodbuster\.com", re.ASCII)
ATTEMPTS_PATTERN = re.compile(r"te quedan (\d{1,3}) intentos", re.ASCII | re.IGNORECASE)
IDU_TOKEN_PATTERN = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])", re.ASCII)


def is_platform_url(url: str) -> bool:
    """Return True for an HTTPS URL on wodbuster.com or a subdomain."""
    if not isinstance(url, str) or not url:
        return False
    if any(ord(c) <= 0x20 or ord(c) == 0x7F or c.isspace() or c == "\\" for c in url):
        return False
    parsed = None
    try:
        parsed = urlsplit(url)
    except ValueError:
        parsed = None
    if parsed is None or parsed.scheme != "https":
        return False
    netloc = parsed.netloc
    if not netloc or "@" in netloc or ":" in netloc:
        return False
    host = netloc.lower()
    if parsed.hostname != host:
        return False
    labels = host.split(".")
    if any(not LABEL_PATTERN.fullmatch(label) for label in labels):
        return False
    return host == "wodbuster.com" or host.endswith(".wodbuster.com")


def parse_box(raw: str) -> str:
    """Normalise and validate a box host name, or raise ConfigError."""
    if not isinstance(raw, str):
        raise ConfigError("box host is missing")
    value = raw.strip()
    if value.lower().startswith("https://"):
        value = value[8:]
    if value.endswith("/"):
        value = value[:-1]
    value = value.lower()
    if value in RESERVED_HOSTS or not BOX_HOST_PATTERN.fullmatch(value):
        raise ConfigError("box host is not valid")
    return value


def platform_box_from_url(url: str) -> str | None:
    """Return the normalised box host of an allowed platform URL, or None for non-box hosts."""
    if not is_platform_url(url):
        return None
    host = urlsplit(url).hostname
    if host is None or host in RESERVED_HOSTS:
        return None
    try:
        return parse_box(host)
    except ConfigError:
        return None


@dataclass(frozen=True)
class Endpoints:
    login_url: str
    base_url_for: Callable[[str], str]
    allowed: Callable[[str], bool]
    roadtobox_url: str = ROADTOBOX_URL
    box_from_url: Callable[[str], str | None] = platform_box_from_url


PLATFORM = Endpoints(
    LOGIN_URL,
    lambda box: f"https://{box}",
    is_platform_url,
    ROADTOBOX_URL,
    platform_box_from_url,
)


@dataclass
class _Form:
    action: str
    method: str
    hidden: dict[str, str] = field(default_factory=dict)
    fields: dict[str, tuple[str, str]] = field(default_factory=dict)
    options: dict[str, set[str]] = field(default_factory=dict)


class _PageParser(HTMLParser):
    """Extract HTML forms, fields and visible text."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.forms: list[_Form] = []
        self._form: _Form | None = None
        self._select: str | None = None
        self._skip_depth = 0
        self._text: list[str] = []

    @property
    def visible_text(self) -> str:
        """Return collapsed visible text from the page."""
        return " ".join("".join(self._text).split())

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        name = tag.lower()
        if name in ("script", "style"):
            self._skip_depth += 1
            return
        attr_map = {k.lower(): ("" if v is None else v) for k, v in attrs}
        if name == "form":
            method = attr_map.get("method", "get").strip().lower()
            self._form = _Form(attr_map.get("action", ""), method)
            self.forms.append(self._form)
            return
        if self._form is None or "disabled" in attr_map:
            return
        if name == "select":
            field_name = attr_map.get("name", "")
            self._select = field_name or None
            if self._select is not None:
                self._form.fields[self._select] = ("select", "")
            return
        if name == "option" and self._select is not None:
            value = attr_map.get("value", "")
            self._form.options.setdefault(self._select, set()).add(value)
            return
        if name in ("input", "button"):
            field_name = attr_map.get("name", "")
            if not field_name:
                return
            default_type = "submit" if name == "button" else "text"
            field_type = attr_map.get("type", default_type).strip().lower() or default_type
            value = attr_map.get("value", "")
            if field_type == "hidden":
                self._form.hidden[field_name] = value
            self._form.fields[field_name] = (field_type, value)
            self._form.options.setdefault(field_name, set()).add(value)

    def handle_endtag(self, tag: str) -> None:
        name = tag.lower()
        if name in ("script", "style") and self._skip_depth > 0:
            self._skip_depth -= 1
        elif name == "form":
            self._form = None
            self._select = None
        elif name == "select":
            self._select = None

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._text.append(data)


def _parse_page(html: str) -> _PageParser:
    parser = _PageParser()
    parser.feed(html)
    parser.close()
    return parser


def _decode_html(response: httpx.Response) -> str:
    encoding = response.encoding or "utf-8"
    bad_codec = False
    try:
        return response.content.decode(encoding, errors="replace")
    except LookupError:
        bad_codec = True
    if bad_codec:
        return response.content.decode("utf-8", errors="replace")
    return ""


def _media_type(response: httpx.Response) -> str:
    return response.headers.get("content-type", "").split(";")[0].strip().lower()


def _perform(call: Callable[[], httpx.Response]) -> httpx.Response:
    response: httpx.Response | None = None
    failure: type[BookingError] | None = None
    try:
        response = call()
    except httpx.DecodingError:
        failure = UnexpectedResponse
    except (httpx.HTTPError, httpx.InvalidURL, RuntimeError):
        failure = Unreachable
    if failure is UnexpectedResponse:
        raise UnexpectedResponse("response body cannot be decoded")
    if failure is Unreachable or response is None:
        raise Unreachable("platform is unreachable")
    return response


def _check_challenge(response: httpx.Response) -> None:
    if response.headers.get("cf-mitigated", "").strip().lower() == "challenge":
        raise Blocked("request blocked by a challenge")


def _send_step(
    client: httpx.Client,
    method: str,
    url: str,
    allowed: Callable[[str], bool],
    data: Mapping[str, str] | None = None,
    headers: Mapping[str, str] | None = None,
) -> httpx.Response:
    """Send one GET or POST request and follow allowed redirects as GET."""
    if not allowed(url):
        raise UnexpectedResponse("request target is not allowed")
    if method == "POST":
        response = _perform(lambda: client.post(url, data=data, headers=headers))
    else:
        response = _perform(lambda: client.get(url, headers=headers))
    for _ in range(MAX_REDIRECTS):
        _check_challenge(response)
        if response.status_code not in REDIRECT_CODES:
            break
        location = response.headers.get("location", "")
        if not location:
            raise UnexpectedResponse("redirect without location")
        target = urljoin(str(response.url), location)
        if not allowed(target):
            raise UnexpectedResponse("redirect target is not allowed")
        response = _perform(lambda: client.get(target))
    _check_challenge(response)
    if response.status_code != 200:
        raise UnexpectedResponse(f"unexpected response: status {response.status_code}")
    media = _media_type(response)
    if media and media != "text/html":
        raise UnexpectedResponse("unexpected response media type")
    return response


def _wbauth_cookie(client: httpx.Client) -> tuple[str, datetime | None] | None:
    """Read the single non-empty .WBAuth cookie from the client jar."""
    cookies = [cookie for cookie in client.cookies.jar if cookie.name == ".WBAuth"]
    if not cookies:
        return None
    if len(cookies) > 1 or not cookies[0].value:
        raise UnexpectedResponse("unexpected session cookie")
    cookie = cookies[0]
    expires: datetime | None = None
    if cookie.expires is not None:
        bad_expiry = False
        try:
            expires = datetime.fromtimestamp(cookie.expires, tz=UTC)
        except (OverflowError, OSError, ValueError):
            bad_expiry = True
        if bad_expiry:
            raise UnexpectedResponse("unexpected session cookie expiry")
    return cookie.value, expires


def _find_login_form(forms: list[_Form]) -> _Form:
    """Return the form that carries the login fields, or raise UnexpectedResponse."""
    for form in forms:
        if form.method != "post":
            continue
        email = form.fields.get(EMAIL_FIELD)
        password = form.fields.get(PASSWORD_FIELD)
        submit = form.fields.get(SUBMIT_FIELD)
        if email is None or password is None or submit is None:
            continue
        if email[0] in ("hidden", "submit", "button", "radio", "checkbox"):
            continue
        if password[0] != "password" or submit[0] != "submit":
            continue
        return form
    raise UnexpectedResponse("unexpected login page")


def _has_password_field(forms: list[_Form]) -> bool:
    return any(field_type == "password" for form in forms for field_type, _ in form.fields.values())


def _find_remember_form(forms: list[_Form], choice: str) -> _Form | None:
    for form in forms:
        if form.method == "post" and choice in form.options.get(REMEMBER_FIELD, set()):
            return form
    return None


def _attempts_left(visible_text: str) -> int | None:
    match = ATTEMPTS_PATTERN.search(visible_text)
    return int(match.group(1)) if match is not None else None


def _post_form(
    client: httpx.Client,
    page_url: str,
    form: _Form,
    extra: Mapping[str, str],
    allowed: Callable[[str], bool],
) -> httpx.Response:
    target = urljoin(page_url, form.action)
    if not allowed(target):
        raise UnexpectedResponse("form action is not allowed")
    payload = dict(form.hidden)
    payload.update(extra)
    return _send_step(client, "POST", target, allowed, payload, headers={"Referer": page_url})


def _extract_idu(html: str) -> str:
    matches = set(IDU_TOKEN_PATTERN.findall(html))
    if len(matches) != 1:
        raise UnexpectedResponse("cannot determine unique idu")
    return next(iter(matches))


def _authenticate(
    client: httpx.Client,
    email: str,
    password: str,
    remember: bool,
    endpoints: Endpoints,
) -> tuple[str, datetime | None]:
    """Run the login form and optional remember form, then return auth and expiry."""
    login_page = _send_step(client, "GET", endpoints.login_url, endpoints.allowed)
    login_form = _find_login_form(_parse_page(_decode_html(login_page)).forms)
    submit_value = login_form.fields[SUBMIT_FIELD][1]
    login_fields = {
        EMAIL_FIELD: email,
        PASSWORD_FIELD: password,
        SUBMIT_FIELD: submit_value,
    }
    after_login = _post_form(client, str(login_page.url), login_form, login_fields, endpoints.allowed)

    cookie = _wbauth_cookie(client)
    if cookie is not None:
        return cookie

    parsed = _parse_page(_decode_html(after_login))
    if _has_password_field(parsed.forms):
        raise LoginRejected(
            "login rejected; ask the person before trying again",
            attempts_left=_attempts_left(parsed.visible_text),
        )

    choice = REMEMBER_CHOICES[remember]
    remember_form = _find_remember_form(parsed.forms, choice)
    if remember_form is None:
        raise UnexpectedResponse("unexpected page after login")

    remember_fields = {
        REMEMBER_FIELD: choice,
        "__EVENTTARGET": REMEMBER_TARGETS[remember],
    }
    _post_form(client, str(after_login.url), remember_form, remember_fields, endpoints.allowed)
    cookie = _wbauth_cookie(client)
    if cookie is None:
        raise UnexpectedResponse("login did not issue a session cookie")
    return cookie


def _resolve_box_url(raw_box: str, endpoints: Endpoints, *, from_server: bool = False) -> str:
    """Validate a box host from any source and return its allowed base URL."""
    try:
        host = parse_box(raw_box)
    except ConfigError as exc:
        if from_server:
            raise UnexpectedResponse("detected box host is not valid") from None
        raise exc
    base_url = endpoints.base_url_for(host)
    if not endpoints.allowed(base_url):
        if from_server:
            raise UnexpectedResponse("detected box URL is not allowed")
        raise ConfigError("endpoint URL is not allowed")
    return base_url


def _detect_box(client: httpx.Client, endpoints: Endpoints) -> tuple[str | None, tuple[str, datetime | None]]:
    """Query roadtobox.aspx once without following redirects and return (box_host_or_None, cookie)."""
    response = _perform(lambda: client.get(endpoints.roadtobox_url))
    _check_challenge(response)
    cookie = _wbauth_cookie(client)
    if cookie is None:
        raise UnexpectedResponse("login session cookie missing after box detection")
    if response.status_code in REDIRECT_CODES:
        location = response.headers.get("location", "")
        if not location:
            raise UnexpectedResponse("redirect without location")
        target = urljoin(str(response.url), location)
        if not endpoints.allowed(target):
            raise UnexpectedResponse("redirect target is not allowed")
        if urlsplit(target).path.lower() == urlsplit(endpoints.login_url).path.lower():
            raise UnexpectedResponse("unexpected login redirect while detecting box")
        return endpoints.box_from_url(target), cookie
    if response.status_code == 200:
        media = _media_type(response)
        if media and media != "text/html":
            raise UnexpectedResponse("unexpected response media type")
        parsed = _parse_page(_decode_html(response))
        if _has_password_field(parsed.forms):
            raise UnexpectedResponse("unexpected login page while detecting box")
        return None, cookie
    raise UnexpectedResponse(f"unexpected response: status {response.status_code}")


def login(
    box: str | None,
    email: str,
    password: str,
    remember: bool,
    *,
    today: date,
    endpoints: Endpoints = PLATFORM,
    timeout: float = 20.0,
    ask_box: Callable[[], str] | None = None,
) -> SavedSession:
    """Log in with the platform form and return a verified SavedSession."""
    base_url = None if box is None else _resolve_box_url(box, endpoints, from_server=False)
    if not isinstance(email, str) or not email.strip():
        raise ConfigError("email is missing or empty")
    if not isinstance(password, str) or password == "":
        raise ConfigError("password is missing or empty")
    if not endpoints.allowed(endpoints.login_url):
        raise ConfigError("endpoint URL is not allowed")
    if base_url is None and not endpoints.allowed(endpoints.roadtobox_url):
        raise ConfigError("endpoint URL is not allowed")

    silence_http_loggers()
    with httpx.Client(
        timeout=timeout,
        trust_env=False,
        follow_redirects=False,
        headers={"User-Agent": "booking-client/0.1"},
    ) as client:
        auth, expires = _authenticate(client, email, password, remember, endpoints)
        if base_url is None:
            detected, (auth, expires) = _detect_box(client, endpoints)
            if detected is not None:
                base_url = _resolve_box_url(detected, endpoints, from_server=True)
            elif ask_box is not None:
                base_url = _resolve_box_url(ask_box(), endpoints, from_server=False)
            else:
                raise BoxNotFound(
                    "Could not detect your box automatically. Run auth login again with --box HOST or WODBUSTER_BOX."
                )
        reservas_url = f"{base_url}{RESERVAS_PATH}"
        reservas_page = _send_step(client, "GET", reservas_url, endpoints.allowed)
        idu = _extract_idu(_decode_html(reservas_page))

    session: Session | None = None
    try:
        session = make_session(base_url, auth, idu)
    except ConfigError:
        session = None
    if session is None:
        raise UnexpectedResponse("login returned an unusable session")

    expired = False
    try:
        with WodBusterClient(session, timeout=timeout) as client:
            client.load_day(today)
    except SessionExpired:
        expired = True
    if expired:
        raise UnexpectedResponse("new session was rejected by the platform")
    return SavedSession(session, expires)
