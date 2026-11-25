import logging
import threading
import traceback
from datetime import UTC, date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from stub_server import LOAD, Failure, LoginMode, StubServer
from wodbuster_cli.errors import (
    Blocked,
    ConfigError,
    LoginRejected,
    UnexpectedResponse,
    Unreachable,
)
from wodbuster_cli.login import (
    LOGIN_URL,
    PLATFORM,
    RESERVAS_PATH,
    Endpoints,
    is_platform_url,
    login,
    parse_box,
)
from wodbuster_cli.store import SavedSession

DAY = date(2026, 11, 25)
BOX = "demo.wodbuster.com"
EMAIL = "member@example.test"
PASSWORD = "test-password"
PREFIX = "ctl00$ctl00$body$body$"


class _MiniServer:
    """Minimal loopback HTTP server for protocol edge cases."""

    def __init__(self, handler_fn):
        self.requests = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _handle(self, method):
                length = int(self.headers.get("Content-Length", "0") or "0")
                body = self.rfile.read(length) if length else b""
                headers = {k.lower(): v for k, v in self.headers.items()}
                outer.requests.append((method, self.path, headers, body))
                status, resp_headers, resp_body = handler_fn(method, self.path, headers, body, outer)
                self.send_response(status)
                for key, value in resp_headers.items():
                    items = value if isinstance(value, list) else [value]
                    for item in items:
                        self.send_header(key, item)
                if not any(k.lower() == "content-length" for k in resp_headers):
                    self.send_header("Content-Length", str(len(resp_body)))
                self.end_headers()
                self.wfile.write(resp_body)

            def do_GET(self):
                self._handle("GET")

            def do_POST(self):
                self._handle("POST")

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.server.serve_forever, args=(0.05,), daemon=True)

    def endpoints(self):
        base = self.base_url
        return Endpoints(f"{base}/account/login.aspx", lambda _box: base, lambda u: u.startswith(base + "/") or u == base)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()


def _login_form_html(action="/account/login.aspx", submit_value="Sign in", extra_hidden=""):
    return (
        f'<html><body><form method="post" action="{action}">'
        f'<input type="hidden" name="login_token" value="tok-login-1">'
        f"{extra_hidden}"
        f'<input type="text" name="{PREFIX}CtlLogin$IoEmail">'
        f'<input type="password" name="{PREFIX}CtlLogin$IoPassword">'
        f'<input type="submit" name="{PREFIX}CtlLogin$CtlAceptar" value="{submit_value}">'
        f"</form></body></html>"
    ).encode()


def _chain_text(error):
    seen, texts = set(), []
    stack = [error]
    while stack:
        item = stack.pop()
        if item is None or id(item) in seen:
            continue
        seen.add(id(item))
        texts += [str(item), repr(item), repr(item.args), "".join(traceback.format_exception(item))]
        stack += [item.__cause__, item.__context__]
    return "\n".join(texts)


def test_constants_and_platform():
    assert LOGIN_URL == "https://wodbuster.com/account/login.aspx"
    assert RESERVAS_PATH == "/athlete/reservas.aspx"
    assert PLATFORM.login_url == LOGIN_URL
    assert PLATFORM.base_url_for("demo.wodbuster.com") == "https://demo.wodbuster.com"
    assert PLATFORM.allowed("https://demo.wodbuster.com/x") is True
    assert PLATFORM.allowed("https://evil.test/x") is False


def test_login(platform):
    before = datetime.now(UTC)
    saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert isinstance(saved, SavedSession)
    assert saved.session.auth == platform.session.auth
    assert saved.session.idu == platform.session.idu
    assert saved.session.base_url == platform.session.base_url
    assert saved.expires is not None
    assert saved.expires.utcoffset() == timedelta(0)
    delta = saved.expires - before
    assert timedelta(days=44, hours=23) <= delta <= timedelta(days=45, minutes=5)
    assert len(platform.login_posts) == 2
    assert platform.requests == ["LoadClass"]


@pytest.mark.parametrize(
    "remember, choice, target",
    [
        (True, "CtlSeguro", f"{PREFIX}CtlConfiar$CtlSeguro"),
        (False, "CtlNoSeguro", f"{PREFIX}CtlConfiar$CtlNoSeguro"),
    ],
)
def test_remember_choice(platform, remember, choice, target):
    login(BOX, EMAIL, PASSWORD, remember, today=DAY, endpoints=platform.login_endpoints())
    assert len(platform.login_posts) == 2
    remember_post = platform.login_posts[1]
    assert remember_post[f"{PREFIX}CtlConfiar$dispositivo"] == choice
    assert remember_post["__EVENTTARGET"] == target


def test_hidden_fields(platform):
    login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    first, second = platform.login_posts
    for key, value in platform.login_hidden_tokens[0].items():
        assert first[key] == value
    assert first[f"{PREFIX}CtlLogin$CtlAceptar"] == platform.login_submit_value
    assert first[f"{PREFIX}CtlLogin$IoEmail"] == EMAIL
    assert first[f"{PREFIX}CtlLogin$IoPassword"] == PASSWORD
    for key, value in platform.login_hidden_tokens[1].items():
        if key != "__EVENTTARGET":
            assert second[key] == value


def test_no_remember_page(platform):
    platform.login_mode = LoginMode.NO_REMEMBER_PAGE
    saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert saved.session.auth == platform.session.auth
    assert saved.session.idu == platform.session.idu
    assert len(platform.login_posts) == 1
    assert platform.requests == ["LoadClass"]


def test_rejected(platform):
    platform.login_mode = LoginMode.REJECT
    with pytest.raises(LoginRejected) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.code == "login_rejected"
    assert exc.value.attempts_left == 4
    assert exc.value.__context__ is None
    assert len(platform.login_posts) == 1
    assert "ask" in str(exc.value).lower()


def test_rejected_no_count(platform):
    platform.login_mode = LoginMode.REJECT_NO_COUNT
    with pytest.raises(LoginRejected) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.attempts_left is None
    assert exc.value.__context__ is None
    assert len(platform.login_posts) == 1


@pytest.mark.parametrize(
    "mode",
    [
        LoginMode.STRANGE_PAGE,
        LoginMode.STRANGE_AFTER_REMEMBER,
        LoginMode.REDIRECT_AWAY,
        LoginMode.REDIRECT_LOOP,
        LoginMode.NO_IDU,
        LoginMode.TWO_IDU,
        LoginMode.BAD_LOADCLASS,
    ],
)
def test_unexpected(platform, mode):
    platform.login_mode = mode
    with pytest.raises(UnexpectedResponse) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.__context__ is None
    if mode is LoginMode.STRANGE_PAGE:
        assert platform.login_posts == []


def test_redirect_away(platform):
    def refuse_handler(method, path, headers, body, srv):
        return (200, {"Content-Type": "text/html"}, b"should never be reached")

    with _MiniServer(refuse_handler) as other:
        platform.redirect_target = f"{other.base_url}/steal"
        platform.login_mode = LoginMode.REDIRECT_AWAY
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
        assert other.requests == []


@pytest.mark.parametrize(
    "mode, expected_posts",
    [
        (LoginMode.CHALLENGE_GET, 0),
        (LoginMode.CHALLENGE_POST, 1),
        (LoginMode.CHALLENGE_REMEMBER, 2),
    ],
)
def test_challenge(platform, mode, expected_posts):
    platform.login_mode = mode
    with pytest.raises(Blocked) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.__context__ is None
    assert len(platform.login_posts) == expected_posts
    assert platform.requests == []


def test_unreachable():
    ep = Endpoints(
        "http://127.0.0.1:1/account/login.aspx",
        lambda _box: "http://127.0.0.1:1",
        lambda url: url.startswith("http://127.0.0.1:1"),
    )
    with pytest.raises(Unreachable) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=ep, timeout=1.0)
    assert exc.value.__context__ is None


def test_session_cookie(platform):
    platform.login_mode = LoginMode.SESSION_COOKIE
    saved = login(BOX, EMAIL, PASSWORD, False, today=DAY, endpoints=platform.login_endpoints())
    assert saved.expires is None


def test_repeated_idu(platform):
    platform.login_mode = LoginMode.REPEATED_IDU
    saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert saved.session.idu == platform.session.idu


@pytest.mark.parametrize(
    "url, ok",
    [
        ("https://wodbuster.com/x", True),
        ("https://a.wodbuster.com", True),
        ("http://wodbuster.com", False),
        ("https://evilwodbuster.com", False),
        ("https://wodbuster.com.evil.test", False),
        ("https://wodbuster.com@evil.test", False),
        ("https://u@wodbuster.com", False),
        ("https://wodbuster.com:444", False),
        ("https://wodbuster.com:/x", False),
        ("https://.wodbuster.com", False),
        ("https://a..wodbuster.com", False),
        ("https://wodbuster.com\n/x", False),
        ("https://wodbuster.com\\x", False),
        ("https://wodbuster.com /x", False),
    ],
)
def test_is_platform_url(url, ok):
    assert is_platform_url(url) is ok


@pytest.mark.parametrize(
    "raw, host",
    [
        ("Demo.wodbuster.com", "demo.wodbuster.com"),
        (" https://demo.wodbuster.com/ ", "demo.wodbuster.com"),
    ],
)
def test_parse_box(raw, host):
    assert parse_box(raw) == host


@pytest.mark.parametrize(
    "raw",
    ["", "wodbuster.com", "demo.example.test", "demo.wodbuster.com/x", "a.b.wodbuster.com"],
)
def test_parse_box_invalid(raw):
    with pytest.raises(ConfigError) as exc:
        parse_box(raw)
    assert exc.value.__context__ is None
    if raw:
        assert raw not in str(exc.value)


def test_no_leak(platform, caplog):
    root_level = logging.getLogger().level
    for mode in LoginMode:
        platform.reset()
        platform.login_mode = mode
        with caplog.at_level(logging.DEBUG):
            try:
                saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
                text = repr(saved)
            except Exception as error:
                assert error.__cause__ is None
                assert error.__context__ is None
                text = _chain_text(error)
        for secret in (BOX, EMAIL, PASSWORD, platform.session.auth, platform.session.idu, platform.stub_page_marker):
            assert secret not in text
            assert secret not in caplog.text
        assert not [r for r in caplog.records if r.name.split(".")[0] in ("httpx", "httpcore")]
        caplog.clear()
    assert logging.getLogger().level == root_level


@pytest.mark.parametrize("email, password", [("", PASSWORD), ("   ", PASSWORD), (EMAIL, "")])
def test_empty_credentials_fail_before_request(platform, email, password):
    with pytest.raises(ConfigError) as exc:
        login(BOX, email, password, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.__context__ is None
    assert platform.login_posts == []
    assert platform.login_requests == []
    assert platform.requests == []


def test_password_spaces_not_stripped(platform):
    spaced = "  test pw  "
    login(BOX, EMAIL, spaced, True, today=DAY, endpoints=platform.login_endpoints())
    assert platform.login_posts[0][f"{PREFIX}CtlLogin$IoPassword"] == spaced


def test_post_307_one_post_only():
    def handler(method, path, headers, body, srv):
        if method == "GET" and path == "/account/login.aspx":
            return (200, {"Content-Type": "text/html"}, _login_form_html())
        if method == "POST":
            return (307, {"Location": "/account/other.aspx", "Content-Type": "text/html"}, b"redirect")
        return (404, {}, b"")

    with _MiniServer(handler) as srv:
        with pytest.raises(UnexpectedResponse) as exc:
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert exc.value.__context__ is None
        posts = [r for r in srv.requests if r[0] == "POST"]
        gets = [r for r in srv.requests if r[0] == "GET"]
        assert len(posts) == 1
        assert len(gets) == 1


def test_user_agent_and_proxy_ignored(platform, monkeypatch):
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:1")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert platform.user_agents
    assert all(ua == "booking-client/0.1" for ua in platform.user_agents)


def test_40_hex_is_not_an_idu_match():
    idu = "0123456789abcdef" * 2
    forty_hex = "a" * 40
    auth = "b" * 40

    def make_handler(page_html):
        def handler(method, path, headers, body, srv):
            if method == "GET" and path == "/account/login.aspx":
                return (200, {"Content-Type": "text/html"}, _login_form_html())
            if method == "POST" and path == "/account/login.aspx":
                return (302, {"Location": RESERVAS_PATH, "Set-Cookie": f".WBAuth={auth}; Path=/"}, b"")
            if method == "GET" and path == RESERVAS_PATH:
                return (200, {"Content-Type": "text/html"}, page_html)
            if method == "GET" and path.startswith("/athlete/handlers/LoadClass.ashx"):
                return (200, {"Content-Type": "text/json"}, b'{"ToDay": 1795564800, "Data": []}')
            return (404, {}, b"")
        return handler

    with _MiniServer(make_handler(f"<html><body>{forty_hex}</body></html>".encode())) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())

    with _MiniServer(make_handler(f"<html><body>{forty_hex} {idu}</body></html>".encode())) as srv:
        saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert saved.session.idu == idu


def test_loadclass_expired_becomes_unexpected(platform):
    platform.fail_next(LOAD, Failure.EXPIRED)
    with pytest.raises(UnexpectedResponse) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())
    assert exc.value.__context__ is None


def test_loadclass_of_another_day_is_unexpected(platform):
    platform.today_shift = 86400
    with pytest.raises(UnexpectedResponse):
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=platform.login_endpoints())


def test_bad_wbauth_value_is_unexpected():
    idu = "0123456789abcdef" * 2

    def make_handler(cookies):
        def handler(method, path, headers, body, srv):
            if method == "GET" and path == "/account/login.aspx":
                return (200, {"Content-Type": "text/html"}, _login_form_html())
            if method == "POST" and path == "/account/login.aspx":
                return (200, {"Content-Type": "text/html", "Set-Cookie": cookies}, b"<html>ok</html>")
            if method == "GET" and path == RESERVAS_PATH:
                return (200, {"Content-Type": "text/html"}, f"<html>{idu}</html>".encode())
            if method == "GET" and path.startswith("/athlete/handlers/LoadClass.ashx"):
                return (200, {"Content-Type": "text/json"}, b'{"ToDay": 1795564800, "Data": []}')
            return (404, {}, b"")
        return handler

    with _MiniServer(make_handler([".WBAuth=bad value; Path=/"])) as srv:
        with pytest.raises(UnexpectedResponse) as exc:
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert exc.value.__context__ is None

    with _MiniServer(make_handler([".WBAuth=; Path=/"])) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())

    with _MiniServer(make_handler([".WBAuth=one; Path=/", ".WBAuth=two; Path=/account"])) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())


def test_form_action_outside_allowed_makes_no_post():
    def target_handler(method, path, headers, body, srv):
        return (200, {"Content-Type": "text/html"}, b"never")

    with _MiniServer(target_handler) as evil:
        def login_handler(method, path, headers, body, srv):
            return (200, {"Content-Type": "text/html"}, _login_form_html(action=f"{evil.base_url}/steal"))

        with _MiniServer(login_handler) as srv:
            with pytest.raises(UnexpectedResponse):
                login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
            assert evil.requests == []
            assert [r for r in srv.requests if r[0] == "POST"] == []


def test_box_base_url_checked_with_allowed(platform):
    ep = platform.login_endpoints()
    bad = Endpoints(ep.login_url, lambda _box: "http://127.0.0.1:1", ep.allowed)
    with pytest.raises(ConfigError) as exc:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=bad)
    assert exc.value.__context__ is None
    assert platform.login_requests == []


def test_attempts_left_zero():
    def handler(method, path, headers, body, srv):
        if method == "GET" and path == "/account/login.aspx":
            return (200, {"Content-Type": "text/html"}, _login_form_html())
        if method == "POST" and path == "/account/login.aspx":
            html = _login_form_html().decode() + "<div>te quedan 0 intentos</div>"
            return (200, {"Content-Type": "text/html"}, html.encode())
        return (404, {}, b"")

    with _MiniServer(handler) as srv:
        with pytest.raises(LoginRejected) as exc:
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert exc.value.attempts_left == 0


def test_redirect_limit_five_succeeds_six_fails():
    idu = "0123456789abcdef" * 2
    auth = "b" * 40

    def make_handler(hops):
        def handler(method, path, headers, body, srv):
            if method == "GET" and path == "/account/login.aspx":
                return (302, {"Location": "/hop/1"}, b"")
            if method == "GET" and path.startswith("/hop/"):
                step = int(path.rsplit("/", 1)[-1])
                if step < hops:
                    return (302, {"Location": f"/hop/{step + 1}"}, b"")
                return (200, {"Content-Type": "text/html"}, _login_form_html())
            if method == "POST" and path == "/account/login.aspx":
                return (302, {"Location": RESERVAS_PATH, "Set-Cookie": f".WBAuth={auth}; Path=/"}, b"")
            if method == "GET" and path == RESERVAS_PATH:
                return (200, {"Content-Type": "text/html"}, f"<html>{idu}</html>".encode())
            if method == "GET" and path.startswith("/athlete/handlers/LoadClass.ashx"):
                return (200, {"Content-Type": "text/json"}, b'{"ToDay": 1795564800, "Data": []}')
            return (404, {}, b"")
        return handler

    with _MiniServer(make_handler(5)) as srv:
        saved = login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert saved.session.idu == idu

    with _MiniServer(make_handler(6)) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert len(srv.requests) == 6


def test_post_redirect_away_sends_nothing_to_target():
    def target_handler(method, path, headers, body, srv):
        return (200, {"Content-Type": "text/html"}, b"never")

    with _MiniServer(target_handler) as evil:
        def handler(method, path, headers, body, srv):
            if method == "GET" and path == "/account/login.aspx":
                return (200, {"Content-Type": "text/html"}, _login_form_html())
            if method == "POST" and path == "/account/login.aspx":
                return (302, {"Location": f"{evil.base_url}/steal"}, b"")
            return (404, {}, b"")

        with _MiniServer(handler) as srv:
            with pytest.raises(UnexpectedResponse):
                login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
            assert evil.requests == []


@pytest.mark.parametrize(
    "status, headers",
    [
        (308, {"Location": "/account/other.aspx"}),
        (302, {}),
        (500, {}),
    ],
)
def test_bad_redirect_or_status_is_unexpected(status, headers):
    def handler(method, path, headers_in, body, srv):
        if method == "GET" and path == "/account/login.aspx":
            return (200, {"Content-Type": "text/html"}, _login_form_html())
        if method == "POST" and path == "/account/login.aspx":
            return (status, {"Content-Type": "text/html", **headers}, b"")
        return (404, {}, b"")

    with _MiniServer(handler) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert len([r for r in srv.requests if r[0] == "POST"]) == 1


def test_remember_missing_choice_makes_no_second_post():
    remember_only_no = (
        f'<html><body><form method="post" action="/account/remember.aspx">'
        f'<input type="radio" name="{PREFIX}CtlConfiar$dispositivo" value="CtlNoSeguro">'
        f"</form></body></html>"
    ).encode()

    def handler(method, path, headers, body, srv):
        if method == "GET" and path == "/account/login.aspx":
            return (200, {"Content-Type": "text/html"}, _login_form_html())
        if method == "POST" and path == "/account/login.aspx":
            return (200, {"Content-Type": "text/html"}, remember_only_no)
        return (404, {}, b"")

    with _MiniServer(handler) as srv:
        with pytest.raises(UnexpectedResponse):
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert len([r for r in srv.requests if r[0] == "POST"]) == 1


def test_undecodable_response_is_unexpected():
    def handler(method, path, headers, body, srv):
        return (200, {"Content-Type": "text/html", "Content-Encoding": "gzip"}, b"not gzip")

    with _MiniServer(handler) as srv:
        with pytest.raises(UnexpectedResponse) as exc:
            login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        assert exc.value.__context__ is None


def test_form_posts_send_referer(platform):
    ep = platform.login_endpoints()
    base = ep.base_url_for(BOX)
    login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=ep)
    assert platform.login_requests == [
        ("GET", "/account/login.aspx"),
        ("POST", "/account/login.aspx"),
        ("GET", "/account/remember.aspx"),
        ("POST", "/account/remember.aspx"),
        ("GET", RESERVAS_PATH),
        ("GET", RESERVAS_PATH),
    ]
    post_allowed = {
        "host", "accept", "accept-encoding", "connection",
        "user-agent", "content-length", "content-type", "referer",
    }
    posts = [h for req, h in zip(platform.login_requests, platform.login_headers) if req[0] == "POST"]
    gets = [h for req, h in zip(platform.login_requests, platform.login_headers) if req[0] == "GET"]
    assert all("referer" not in h for h in gets)
    assert len(posts) == 2
    assert posts[0]["referer"] == f"{base}/account/login.aspx"
    assert posts[1]["referer"] == f"{base}/account/remember.aspx"
    assert set(posts[0]) <= post_allowed
    assert set(posts[1]) <= post_allowed


def test_form_post_referer_uses_page_url_after_redirect():
    idu = "0123456789abcdef" * 2
    auth = "b" * 40
    remember_html = (
        f'<html><body><form method="post" action="/account/trust.aspx">'
        f'<input type="radio" name="{PREFIX}CtlConfiar$dispositivo" value="CtlSeguro">'
        f"</form></body></html>"
    ).encode()

    def handler(method, path, headers, body, srv):
        if method == "GET" and path == "/account/login.aspx":
            return (302, {"Location": "/account/moved.aspx"}, b"")
        if method == "GET" and path == "/account/moved.aspx":
            return (200, {"Content-Type": "text/html"}, _login_form_html(action="/account/submit.aspx"))
        if method == "POST" and path == "/account/submit.aspx":
            return (302, {"Location": "/account/remember.aspx"}, b"")
        if method == "GET" and path == "/account/remember.aspx":
            return (200, {"Content-Type": "text/html"}, remember_html)
        if method == "POST" and path == "/account/trust.aspx":
            return (302, {"Location": RESERVAS_PATH, "Set-Cookie": f".WBAuth={auth}; Path=/"}, b"")
        if method == "GET" and path == RESERVAS_PATH:
            return (200, {"Content-Type": "text/html"}, f"<html>{idu}</html>".encode())
        if method == "GET" and path.startswith("/athlete/handlers/LoadClass.ashx"):
            return (200, {"Content-Type": "text/json"}, b'{"ToDay": 1795564800, "Data": []}')
        return (404, {}, b"")

    with _MiniServer(handler) as srv:
        login(BOX, EMAIL, PASSWORD, True, today=DAY, endpoints=srv.endpoints())
        posts = [(path, headers) for method, path, headers, _ in srv.requests if method == "POST"]
        gets = [(path, headers) for method, path, headers, _ in srv.requests if method == "GET"]
        assert posts[0][0] == "/account/submit.aspx"
        assert posts[0][1]["referer"] == f"{srv.base_url}/account/moved.aspx"
        assert posts[1][0] == "/account/trust.aspx"
        assert posts[1][1]["referer"] == f"{srv.base_url}/account/remember.aspx"
        assert all("referer" not in headers for _, headers in gets)
