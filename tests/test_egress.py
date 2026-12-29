"""The egress proxy is the crawler's network boundary. Names are resolved by an injected resolver: no DNS, no internet."""

import asyncio
import contextlib
import socket
import struct

import pytest
from site_fixture import hard_timeout, loopback  # noqa: F401  (fixtures)

from deepseek_vision import egress
from deepseek_vision.egress import EgressProxy, Refused, is_public, parse_private_hosts

HARD_TIMEOUT = 10
pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("loopback")]


def resolver(*answers):
    """A resolver that gives each answer once and then repeats the last one."""
    calls = []

    async def resolve(host, port):
        calls.append(host)
        return list(answers[min(len(calls), len(answers)) - 1])

    resolve.calls = calls
    return resolve


async def exchange(proxy, data):
    """Everything the proxy answers to raw bytes."""
    reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
    writer.write(data)
    try:
        return await asyncio.wait_for(reader.read(), 5)
    except ConnectionError:
        return b""
    finally:
        writer.close()


class Upstream:
    """A raw server that records what it receives and sends a fixed answer."""

    def __init__(self, answer=b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi", hold=False):
        self.answer, self.hold, self.received = answer, hold, []

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def handle(self, reader, writer):
        data = await reader.read(65536)
        if b"Content-Length: 4\r\n" in data and data.endswith(b"\r\n\r\n"):
            data += await reader.readexactly(4)  # the body can arrive later than the head
        self.received.append(data)
        writer.write(self.answer)
        try:
            await writer.drain()
            if self.hold:  # as a server does that ignores "Connection: close"
                await reader.read()
        except ConnectionError:
            pass
        writer.close()

    async def __aexit__(self, *error):
        self.server.close()


@pytest.mark.parametrize(
    "address",
    ["93.184.216.34", "8.8.8.8", "2606:4700:4700::1111", "::ffff:8.8.8.8", "64:ff9b::808:808", "2002:808:808::1"],
)
async def test_public_addresses(address):
    assert is_public(address)


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1", "127.9.9.9", "0.0.0.0", "0.1.2.3", "10.0.0.1", "172.16.0.1", "192.168.1.1", "169.254.169.254",
        "100.64.0.1", "100.100.100.200", "192.0.2.1", "198.18.0.1", "224.0.0.1", "239.1.1.1", "240.0.0.1",
        "255.255.255.255",
        "::", "::1", "fe80::1", "fe80::1%en0", "fc00::1", "fd00:ec2::254", "fec0::1", "ff02::1", "2001:db8::1",
        "::ffff:127.0.0.1", "::ffff:a9fe:a9fe",  # IPv4-mapped
        "::127.0.0.1", "::7f00:1",  # IPv4-compatible
        "64:ff9b::7f00:1", "64:ff9b::a9fe:a9fe", "64:ff9b:1::7f00:1",  # NAT64
        "2002:7f00:1::", "2002:c0a8:101::1",  # 6to4
        "2001:0:4136:e378:8000:63bf:3fff:fdd2",  # Teredo
        "2001:20::1", "2001:30::1", "3fff::1",  # identifiers and documentation, which some Python versions call global
        "::ffff:0:127.0.0.1", "100::1", "not an address",
    ],
)  # fmt: skip
async def test_addresses_that_are_not_public(address):
    assert not is_public(address)


@pytest.mark.parametrize(
    "answers",
    [["10.0.0.1"], ["93.184.216.34", "127.0.0.1"], ["::1", "93.184.216.34"], ["93.184.216.34", "::ffff:10.0.0.1"]],
)
async def test_one_private_answer_refuses_the_name(answers):
    with pytest.raises(Refused, match="private"):
        await EgressProxy(resolve=resolver(answers)).addresses("mixed.example", 80)


async def test_public_name_gives_its_addresses():
    answers = ["93.184.216.34", "2606:4700:4700::1111"]
    assert await EgressProxy(resolve=resolver(answers)).addresses("site.example", 443) == answers


async def test_name_without_an_address():
    with pytest.raises(Refused, match="could not be found"):
        await EgressProxy(resolve=resolver([])).addresses("none.example", 80)


@pytest.mark.parametrize(
    "host",
    ["2130706433", "0x7f000001", "0x7f.1", "0177.0.0.1", "017700000001", "127.1", "127.0.1", "010.0.0.1", "1.2.3.4.5",
     "256.1.1.1", "08.8.8.8", "a.b.0x7F", "127.0.0.1.", "2130706433."],
)  # fmt: skip
async def test_unusual_spellings_of_ipv4_never_reach_the_resolver(host):
    resolve = resolver(["93.184.216.34"])
    with pytest.raises(Refused):
        await EgressProxy(resolve=resolve).addresses(host, 80)
    assert resolve.calls == []


@pytest.mark.parametrize("port", [0, 21, 22, 25, 81, 3306, 6379, 11211, 65535])
async def test_other_ports_are_refused(port):
    with pytest.raises(Refused, match="port"):
        await EgressProxy(resolve=resolver(["93.184.216.34"])).addresses("site.example", port)


@pytest.mark.parametrize("port", [80, 443, 8080, 8443])
async def test_web_ports_are_allowed(port):
    assert await EgressProxy(resolve=resolver(["93.184.216.34"])).addresses("site.example", port)


async def test_the_checked_address_is_the_one_connected_to(monkeypatch):
    """DNS rebinding: the second answer would be loopback, so a second lookup or a lookup by the OS would show."""
    resolve = resolver(["93.184.216.34"], ["127.0.0.1"])
    dialled = []

    async def open_connection(host, port, **options):
        dialled.append((host, port))
        raise OSError

    proxy = EgressProxy(resolve=resolve)
    async with proxy:
        client = await asyncio.open_connection("127.0.0.1", proxy.port)
        monkeypatch.setattr(asyncio, "open_connection", open_connection)
        client[1].write(b"GET http://rebind.example/ HTTP/1.1\r\nHost: rebind.example\r\n\r\n")
        assert (await client[0].read()).startswith(b"HTTP/1.1 502 ")
        client[1].close()
    assert dialled == [("93.184.216.34", 80)]
    assert resolve.calls == ["rebind.example"]


async def test_rebinding_between_two_requests_is_refused():
    proxy = EgressProxy(resolve=resolver(["93.184.216.34"], ["127.0.0.1"]))
    assert await proxy.addresses("rebind.example", 80)
    with pytest.raises(Refused, match="private"):
        await proxy.addresses("rebind.example", 80)


@pytest.mark.parametrize(
    "target", ["127.0.0.1:{port}", "[::1]:{port}", "localhost:{port}", "[::ffff:127.0.0.1]:{port}"]
)
@pytest.mark.parametrize("request_line", ["GET http://{target}/ HTTP/1.1", "CONNECT {target} HTTP/1.1"])
async def test_loopback_is_never_reached(monkeypatch, target, request_line):
    async with Upstream() as upstream, EgressProxy(resolve=resolver(["127.0.0.1"])) as proxy:
        monkeypatch.setattr(egress, "PORTS", {upstream.port})
        line = request_line.format(target=target.format(port=upstream.port))
        answer = await exchange(proxy, f"{line}\r\nHost: public.example\r\n\r\n".encode())
        assert answer.startswith(b"HTTP/1.1 403 ")
        assert upstream.received == []
        (((_, port), reason),) = proxy.refusals.items()
        assert port == upstream.port and "private" in reason


@pytest.mark.parametrize(
    "head",
    [
        b"GET / HTTP/1.1", b"GET https://site.example/ HTTP/1.1", b"GET file:///etc/passwd HTTP/1.1",
        b"GET ftp://site.example/ HTTP/1.1", b"GET http://user:pw@site.example/ HTTP/1.1", b"GET http:///x HTTP/1.1",
        b"GET http://site.example:99999/ HTTP/1.1", b"GET http://site.example:/ HTTP/1.1",
        b"GET http://a.example\\@127.0.0.1/ HTTP/1.1", b"GET http://[fe80::1%25en0]/ HTTP/1.1", b"CONNECT site.example HTTP/1.1",
        b"CONNECT site.example:443/x HTTP/1.1", b"GET http://site.example/ HTTP/1.1 x", b"nonsense", b"",
        "GET http://１２７.0.0.1/ HTTP/1.1".encode(), b"GET http://site.example/ HTTP/1.1\r\n folded: header",
        b"GET http://site.example/ HTTP/1.1\r\nno colon", b"GET http://site.example/ HTTP/1.1\r\na: b\nc: d",
        b"POST http://site.example/ HTTP/1.1\r\nTransfer-Encoding: chunked",
        b"POST http://site.example/ HTTP/1.1\r\nContent-Length: +5",
        b"POST http://site.example/ HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2",
    ],
)  # fmt: skip
async def test_malformed_requests_are_refused_before_any_lookup(head):
    resolve = resolver(["93.184.216.34"])
    async with EgressProxy(resolve=resolve) as proxy:
        assert (await exchange(proxy, head + b"\r\n\r\n")).startswith(b"HTTP/1.1 400 ")
    assert resolve.calls == []


async def test_oversized_request_head():
    async with EgressProxy() as proxy:
        answer = await exchange(proxy, b"GET http://a.example/ HTTP/1.1\r\nx: " + b"y" * 200_000)
        assert answer.startswith(b"HTTP/1.1 400 ") or answer == b""


async def test_forwarded_request_and_answer():
    answer = b"HTTP/1.1 200 OK\r\nConnection: keep-alive\r\nKeep-Alive: timeout=5\r\nX-Kept: 1\r\nContent-Length: 2\r\n\r\nhi"
    async with Upstream(answer) as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
            received = await exchange(
                proxy,
                f"POST http://{host}?q=1 HTTP/1.1\r\nHost: evil.example\r\nProxy-Authorization: secret\r\n"
                "Connection: keep-alive\r\nContent-Length: 4\r\nX-Kept: 1\r\n\r\nbodyGET http://second.example/ HTTP/1.1\r\n\r\n".encode(),
            )
        # One request per connection: a second one could otherwise reach the wrong server.
        assert received == b"HTTP/1.1 200 OK\r\nX-Kept: 1\r\nContent-Length: 2\r\nConnection: close\r\n\r\nhi"
        (sent,) = upstream.received
        assert sent == (
            f"POST /?q=1 HTTP/1.1\r\nHost: {host}\r\nContent-Length: 4\r\nX-Kept: 1\r\nConnection: close\r\n\r\nbody".encode()
        )


async def test_interim_answers_are_skipped():
    async with Upstream(
        b"HTTP/1.1 103 Early Hints\r\nLink: x\r\n\r\nHTTP/1.1 204 No Content\r\n\r\n", hold=True
    ) as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(f"GET http://{host}/ HTTP/1.1\r\n\r\n".encode())
            assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n"
            writer.close()


async def test_connect_tunnels_bytes():
    async with Upstream(b"pong") as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(f"CONNECT {host} HTTP/1.1\r\nHost: {host}\r\n\r\n".encode())
            assert await reader.readuntil(b"\r\n\r\n") == b"HTTP/1.1 200 OK\r\n\r\n"
            writer.write(b"ping")
            assert await reader.readexactly(4) == b"pong"
            writer.close()
        assert upstream.received == [b"ping"]


async def test_an_answer_that_breaks_off_is_not_passed_off_as_complete():
    async def cut_off(reader, writer):
        await reader.readuntil(b"\r\n\r\n")
        writer.write(b"HTTP/1.1 200 OK\r\n\r\nhalf")
        await writer.drain()
        await asyncio.sleep(0.1)
        connection = writer.get_extra_info("socket")
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # a TCP reset
        writer.transport.abort()

    server = await asyncio.start_server(cut_off, "127.0.0.1", 0)
    host = f"127.0.0.1:{server.sockets[0].getsockname()[1]}"
    async with server, EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
        reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
        writer.write(f"GET http://{host}/ HTTP/1.1\r\n\r\n".encode())
        assert (await reader.read()).endswith(b"\r\n\r\n4\r\nhalf\r\n")  # without the last chunk
        writer.close()


async def test_an_answer_without_a_length_is_sent_in_chunks():
    async with Upstream(b"HTTP/1.0 200 OK\r\nX-Kept: 1\r\n\r\nwhole") as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
            received = await exchange(proxy, f"GET http://{host}/ HTTP/1.1\r\n\r\n".encode())
            assert received.startswith(b"HTTP/1.1 200 OK\r\nX-Kept: 1\r\nTransfer-Encoding: chunked\r\n")
            assert received.endswith(b"\r\n\r\n5\r\nwhole\r\n0\r\n\r\n")
            received = await exchange(proxy, f"HEAD http://{host}/ HTTP/1.1\r\n\r\n".encode())
            assert b"Transfer-Encoding" not in received


@pytest.mark.parametrize("answer", [b"", b"SSH-2.0-x\r\n\r\n", b"HTTP/1.1 101 Switching\r\n\r\n"])
async def test_an_answer_that_is_not_http(answer):
    async with Upstream(answer) as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(private_hosts=parse_private_hosts(host)) as proxy:
            assert (await exchange(proxy, f"GET http://{host}/ HTTP/1.1\r\n\r\n".encode())).startswith(b"HTTP/1.1 502 ")


@pytest.mark.parametrize("tunnel", [False, True])
async def test_the_byte_budget_ends_transfers(tunnel):
    async with Upstream(b"HTTP/1.1 200 OK\r\n\r\n" + b"x" * 5_000_000) as upstream:
        host = f"127.0.0.1:{upstream.port}"
        async with EgressProxy(max_bytes=1_000_000, private_hosts=parse_private_hosts(host)) as proxy:
            assert not proxy.exhausted
            line = f"CONNECT {host} HTTP/1.1\r\n\r\nping" if tunnel else f"GET http://{host}/ HTTP/1.1\r\n\r\n"
            reader, writer = await asyncio.open_connection("127.0.0.1", proxy.port, limit=10**7)
            writer.write(line.encode())
            received = await reader.read()
            writer.close()
            assert len(received) < 1_100_000 and not received.endswith(b"\r\n0\r\n\r\n")
            assert proxy.exhausted
            # Nothing more is fetched afterwards.
            assert (await exchange(proxy, line.encode())).startswith(b"HTTP/1.1 403 ")
        assert len(upstream.received) == 1


@pytest.mark.parametrize("uploading", [False, True])
async def test_a_client_that_reads_late_still_sees_the_end(uploading):
    """With its receive window full, a client misses a TCP reset on macOS, and waits forever."""
    async with Upstream(b"x" * 9_000_000) as upstream:
        host = f"127.0.0.1:{upstream.port}"
        for _ in range(8):
            async with EgressProxy(max_bytes=3_000_000, private_hosts=parse_private_hosts(host)) as proxy:
                with socket.socket() as client:
                    client.connect(("127.0.0.1", proxy.port))
                    client.setblocking(False)
                    loop = asyncio.get_running_loop()
                    await loop.sock_sendall(client, f"CONNECT {host} HTTP/1.1\r\n\r\nping".encode())
                    await asyncio.sleep(0.02)
                    if uploading:  # as much as the proxy takes, which leaves it with unread data
                        with contextlib.suppress(TimeoutError, ConnectionError):
                            await asyncio.wait_for(loop.sock_sendall(client, b"u" * 20_000_000), 0.05)
                    await asyncio.sleep(0.05)
                    received = 0
                    async with asyncio.timeout(3):
                        with contextlib.suppress(ConnectionError):
                            while data := await loop.sock_recv(client, 2**20):
                                received += len(data)
                    assert received < 9_000_000


async def test_private_hosts_are_exact():
    proxy = EgressProxy(private_hosts=parse_private_hosts(" 127.0.0.1:8080, Wiki.local:3000 ,[::1]:9000,"))
    assert await proxy.addresses("127.0.0.1", 8080) == ["127.0.0.1"]
    assert await proxy.addresses("0:0:0:0:0:0:0:1", 9000) == ["::1"]
    proxy.resolve = resolver(["10.0.0.5"])
    assert await proxy.addresses("WIKI.local", 3000) == ["10.0.0.5"]
    for host, port in [
        ("127.0.0.1", 8443),
        ("127.0.0.2", 8080),
        ("wiki.local", 80),
        ("a.wiki.local", 3000),
        ("::1", 8080),
    ]:
        with pytest.raises(Refused):
            await proxy.addresses(host, port)


async def test_no_private_hosts_by_default():
    assert parse_private_hosts("") == parse_private_hosts(None) == frozenset()


@pytest.mark.parametrize(
    "value", ["127.0.0.1", "*", "10.0.0.0/8", "http://127.0.0.1:80", "a:b", "host:0", "host:70000", "*:80"]
)
async def test_malformed_private_hosts(value):
    with pytest.raises(ValueError):
        parse_private_hosts(value)


INTERIM = b"HTTP/1.1 100 Continue\r\nX-Pad: a\r\n\r\n"


@pytest.mark.parametrize(("count", "status"), [(10, b"200 OK"), (11, b"502 Bad Gateway")])
async def test_interim_answers_are_limited(count, status):
    async with Upstream(INTERIM * count + b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nhi") as upstream:
        async with EgressProxy(private_hosts=frozenset({("127.0.0.1", upstream.port)})) as proxy:
            answer = await exchange(proxy, b"GET http://127.0.0.1:%d/ HTTP/1.1\r\n\r\n" % upstream.port)
    assert answer.startswith(b"HTTP/1.1 " + status)


async def test_a_client_that_leaves_before_the_answer_ends_the_request():
    left = asyncio.Event()

    async def silent(reader, writer):
        await reader.read()  # until the proxy hangs up
        left.set()
        writer.close()

    async with await asyncio.start_server(silent, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        async with EgressProxy(private_hosts=frozenset({("127.0.0.1", port)})) as proxy:
            _, writer = await asyncio.open_connection("127.0.0.1", proxy.port)
            writer.write(b"GET http://127.0.0.1:%d/ HTTP/1.1\r\n\r\n" % port)
            await asyncio.sleep(0.2)
            assert not left.is_set()
            writer.close()
            await asyncio.wait_for(left.wait(), 3)
