import pytest

from wodbuster_cli.errors import (
    BookingError, Blocked, ConfigError, SessionExpired, UnexpectedResponse, Unreachable,
)
from wodbuster_cli.session import Session, load_session, make_session

IDU = "a" * 32
AUTH = "b" * 40
BASE = "https://example.test"


def env(**over):
    values = {"WODBUSTER_BASE_URL": BASE, "WODBUSTER_WBAUTH": AUTH, "WODBUSTER_IDU": IDU}
    values.update(over)
    return values


def test_loads_values():
    s = load_session(env())
    assert (s.base_url, s.auth, s.idu) == (BASE, AUTH, IDU)


@pytest.mark.parametrize("name", ["WODBUSTER_BASE_URL", "WODBUSTER_WBAUTH", "WODBUSTER_IDU"])
def test_missing_variable(name):
    e = env()
    del e[name]
    with pytest.raises(ConfigError):
        load_session(e)


@pytest.mark.parametrize("name", ["WODBUSTER_BASE_URL", "WODBUSTER_WBAUTH", "WODBUSTER_IDU"])
def test_empty_variable(name):
    with pytest.raises(ConfigError):
        load_session(env(**{name: ""}))


@pytest.mark.parametrize("idu", ["a" * 31, "a" * 33, "g" * 32, "A1" * 16 + " "])
def test_bad_idu(idu):
    with pytest.raises(ConfigError):
        load_session(env(WODBUSTER_IDU=idu))


def test_idu_accepts_mixed_case_hex():
    assert load_session(env(WODBUSTER_IDU="aB3" * 10 + "cd")).idu == "aB3" * 10 + "cd"


@pytest.mark.parametrize("auth", ["", "a b", "a;b", 'a"b', " ", "a\tb", "a\nb", "\u00e9"])
def test_bad_auth(auth):
    with pytest.raises(ConfigError):
        load_session(env(WODBUSTER_WBAUTH=auth))


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080", "http://localhost", "http://localhost:9"])
def test_http_loopback_accepted(url):
    assert load_session(env(WODBUSTER_BASE_URL=url)).base_url == url


@pytest.mark.parametrize("url", ["http://example.test", "http://127.0.0.2", "http://localhost.example.test"])
def test_http_other_host_rejected(url):
    with pytest.raises(ConfigError):
        load_session(env(WODBUSTER_BASE_URL=url))


def test_one_trailing_slash_removed():
    assert load_session(env(WODBUSTER_BASE_URL=BASE + "/")).base_url == BASE


@pytest.mark.parametrize(
    "url",
    [
        BASE + "//", BASE + "/api", BASE + "/api/", BASE + "?a=1", BASE + "/?a=1",
        BASE + "#x", "https://user@example.test", "https://user:pw@example.test",
        "ftp://example.test", "example.test", "https://", BASE + "?", "https://ex\nample.test",
        "https://example.test:", "http://127.0.0.1:", "https://example.test:0", "http://127.0.0.1:0",
        "https://example.test:abc", "https://example.test:80a", "https://example.test:99999",
        "https://example.test:-1", "https://example.test:\u0661", "https://exa\\mple.test",
        "https://example.test\\", "https://exa_mple.test", "https://exa mple.test", "https://exa%6dple.test",
        "https://exa!mple.test", "https://exa+mple.test", "https://exa,mple.test", "https://exa=mple.test",
    ],
)
def test_bad_url(url):
    with pytest.raises(ConfigError):
        load_session(env(WODBUSTER_BASE_URL=url))


def test_repr_has_no_secret():
    s = load_session(env())
    assert AUTH not in repr(s) and IDU not in repr(s) and BASE not in repr(s)


@pytest.mark.parametrize(
    "over",
    [{"WODBUSTER_WBAUTH": "x;" + "c" * 20}, {"WODBUSTER_IDU": "d" * 31 + "z"},
     {"WODBUSTER_BASE_URL": "http://" + "e" * 20 + ".test/p?q=1"}],
)
def test_config_error_has_no_secret(over):
    with pytest.raises(ConfigError) as exc:
        load_session(env(**over))
    text = str(exc.value) + repr(exc.value)
    assert list(over.values())[0] not in text
    assert AUTH not in text and IDU not in text


def test_error_codes():
    expected = {
        SessionExpired: "session_expired", Blocked: "blocked",
        UnexpectedResponse: "unexpected_response", Unreachable: "unreachable",
        ConfigError: "config_error",
    }
    for cls, code in expected.items():
        assert cls.code == code
        assert issubclass(cls, BookingError)


@pytest.mark.parametrize("url", ["http://127.0.0.1:", "http://127.0.0.1:0", "https://example.test:abc", BASE + "?", BASE + "\\"])
def test_base_url_error_has_no_context(url):
    with pytest.raises(ConfigError) as exc:
        load_session(env(WODBUSTER_BASE_URL=url))
    assert exc.value.__context__ is None
    assert exc.value.__cause__ is None


@pytest.mark.parametrize("url", ["https://example.test:443", "https://example.test:1", "http://localhost:65535", "https://[::1]:8443"])
def test_valid_ports_are_accepted(url):
    assert load_session(env(WODBUSTER_BASE_URL=url)).base_url == url


def test_make_session():
    s = make_session(BASE, AUTH, IDU)
    assert (s.base_url, s.auth, s.idu) == (BASE, AUTH, IDU)


@pytest.mark.parametrize("args, name", [((BASE + "/api", AUTH, IDU), "base URL"),
                                        ((BASE, "a b", IDU), "auth"),
                                        ((BASE, AUTH, "z" * 32), "idu")])
def test_make_session_neutral_names(args, name):
    with pytest.raises(ConfigError) as exc:
        make_session(*args)
    assert name in str(exc.value) and "WODBUSTER_" not in str(exc.value)


def test_make_session_empty_auth():
    with pytest.raises(ConfigError):
        make_session(BASE, "", IDU)
