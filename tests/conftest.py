import socket

import pytest


class NetworkBlocked(RuntimeError):
    """Not an OSError, so HTTP clients cannot mistake it for a connection failure."""


@pytest.fixture(autouse=True)
def no_key_and_no_network(monkeypatch):
    """No test may reach the real DeepSeek API, or any other host."""
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    monkeypatch.delenv("DEEPSEEK_MODEL", raising=False)

    def guard(original):
        def call(sock, *args):
            if sock.family == getattr(socket, "AF_UNIX", None):
                return original(sock, *args)
            raise NetworkBlocked("network access is blocked in tests")

        return call

    def blocked(*args, **kwargs):
        raise NetworkBlocked("network access is blocked in tests")

    for name in ("connect", "connect_ex", "sendto"):
        monkeypatch.setattr(socket.socket, name, guard(getattr(socket.socket, name)))
    monkeypatch.setattr(socket, "getaddrinfo", blocked)


@pytest.fixture
def anyio_backend():
    return "asyncio"
