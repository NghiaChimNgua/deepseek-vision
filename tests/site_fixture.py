"""A deterministic web site on 127.0.0.1 for the crawler tests."""

import socket

import pytest

_ORIGINAL = {name: getattr(socket.socket, name) for name in ("connect", "connect_ex")}


@pytest.fixture
def loopback(no_key_and_no_network, monkeypatch):
    """Allow this process to connect to 127.0.0.1, and still to nothing else."""
    for name, original in _ORIGINAL.items():
        blocked = getattr(socket.socket, name)

        def call(sock, address, original=original, blocked=blocked):
            local = isinstance(address, tuple) and address[0] in ("127.0.0.1", "::1")
            return (original if local else blocked)(sock, address)

        monkeypatch.setattr(socket.socket, name, call)
