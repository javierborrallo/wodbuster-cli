import pytest

from stub_server import StubServer


@pytest.fixture
def platform():
    with StubServer() as stub:
        yield stub
