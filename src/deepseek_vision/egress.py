"""Forward proxy on 127.0.0.1 through which every request of a crawl goes.

It resolves each name once, refuses it unless all its addresses are on the public internet, and connects to an
address it checked. Redirects, robots.txt and requests made by page scripts are new proxy requests, so the same
rule covers them, and a name that changes its address between check and use (DNS rebinding) gains nothing.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable

PORTS = frozenset({80, 443, 8080, 8443})
MAX_HEAD_BYTES = 65_536
MAX_INTERIM_ANSWERS = 10  # such as 100 Continue
CONNECT_SECONDS = 10
CLOSE_SECONDS = 30

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_GLOBAL_UNICAST = ipaddress.ip_network("2000::/3")
# Protocol assignments and documentation. No site is there, but Python calls parts of them global.
_NO_SITES = (ipaddress.ip_network("2001::/23"), ipaddress.ip_network("3fff::/20"))
_AUTHORITY_RE = re.compile(r"(?:\[([0-9A-Fa-f:.]+)\]|([A-Za-z0-9_.-]{1,253}))(?::([0-9]{1,5}))?")
# Resolvers and browsers read a name that ends in a number as an IPv4 address: 127.1, 0x7f000001, 0177.0.0.1.
_NUMERIC_RE = re.compile(r"(?:.*\.)?(?:[0-9]+|0[xX][0-9A-Fa-f]*)\.?")
_HOP_HEADERS = {b"connection", b"keep-alive", b"proxy-connection", b"proxy-authorization", b"te", b"upgrade", b"expect"}


class Refused(Exception):
    """A destination the crawler must not reach. The message is safe to show."""


class _Malformed(Exception):
    pass


def is_public(address: str) -> bool:
    """Whether an IP address is globally routable, also inside IPv6 forms that carry an IPv4 address."""
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    if ip.version == 6:
        embedded = ip.ipv4_mapped or ip.sixtofour
        if embedded is None and ip in _NAT64:
            embedded = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        if embedded is not None:
            ip = embedded
        elif ip not in _GLOBAL_UNICAST or any(ip in network for network in _NO_SITES):
            return False
    return ip.is_global and not ip.is_multicast


def split_authority(authority: str) -> tuple[str, int | None]:
    """Split ``host[:port]``; raises ``ValueError`` for anything unusual, such as credentials or a zone."""
    match = _AUTHORITY_RE.fullmatch(authority)
    if match is None:
        raise ValueError("Malformed host.")
    literal, name, port = match.groups()
    if port is not None and not 1 <= int(port) <= 65535:
        raise ValueError("Malformed port.")
    host = str(ipaddress.IPv6Address(literal)) if literal else name.lower()
    return host, None if port is None else int(port)


def parse_private_hosts(value: str | None) -> frozenset[tuple[str, int]]:
    """Parse ``DEEPSEEK_VISION_PRIVATE_HOSTS``: exact ``host:port`` pairs that may be private, separated by commas."""
    pairs = [split_authority(item.strip()) for item in (value or "").split(",") if item.strip()]
    if any(port is None for _, port in pairs):
        raise ValueError("Each host needs a port.")
    return frozenset(pairs)


async def _resolve(host: str, port: int) -> list[str]:
    answers = await asyncio.get_running_loop().getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(answer[4][0] for answer in answers))


class EgressProxy:
    """The proxy, as an async context manager. ``refusals`` maps ``(host, port)`` to why it is not connected."""

    def __init__(
        self,
        max_bytes: int = 200 * 2**20,
        private_hosts: frozenset[tuple[str, int]] = frozenset(),
        resolve: Callable[[str, int], Awaitable[list[str]]] = _resolve,
    ) -> None:
        self.max_bytes = max_bytes
        self.private_hosts = private_hosts
        self.resolve = resolve
        self.transferred = 0
        self.refusals: dict[tuple[str, int], str] = {}

    @property
    def exhausted(self) -> bool:
        return self.transferred > self.max_bytes

    async def __aenter__(self) -> EgressProxy:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=MAX_HEAD_BYTES)
        self.port = self._server.sockets[0].getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}"
        return self

    async def __aexit__(self, *error: object) -> None:
        self._server.close()

    async def addresses(self, host: str, port: int) -> list[str]:
        """The addresses that may be connected to for this destination, or ``Refused``."""
        try:
            literal = str(ipaddress.ip_address(host))
        except ValueError:
            literal = None
            if _NUMERIC_RE.fullmatch(host):
                raise Refused("The host is an unusual spelling of an IP address.") from None
        private = (literal or host.lower(), port) in self.private_hosts
        if port not in PORTS and not private:
            raise Refused(f"Only the ports {', '.join(map(str, sorted(PORTS)))} are allowed.")
        if literal:
            answers = [literal]
        else:
            try:
                answers = await asyncio.wait_for(self.resolve(host, port), CONNECT_SECONDS)
            except (OSError, UnicodeError):  # includes TimeoutError
                answers = []
        if not answers:
            raise Refused("The host could not be found.")
        if not private and not all(map(is_public, answers)):
            raise Refused("The host is on a private or local network.")
        return answers

    async def _connect(self, host: str, port: int) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        self.refusals.pop((host, port), None)
        try:
            if self.exhausted:
                raise Refused("The crawl reached its download limit.")
            answers = await self.addresses(host, port)
        except Refused as error:
            self._note(host, port, str(error))
            raise
        for address in answers[:4]:
            try:
                return await asyncio.wait_for(
                    asyncio.open_connection(address, port, limit=MAX_HEAD_BYTES), CONNECT_SECONDS
                )
            except OSError:
                continue
        self._note(host, port, "The host does not accept connections.")
        raise OSError("No address accepted the connection.")

    def _note(self, host: str, port: int, reason: str) -> None:
        if len(self.refusals) < 1000:  # a page script can try any number of hosts
            self.refusals[host, port] = reason

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        upstream = None
        started = False
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), CONNECT_SECONDS)
            method, authority, path, headers, length = _parse_request(head)
            host, port = split_authority(authority)
            upstream = await self._connect(host, port or 80)
            if method == b"CONNECT":
                started = True
                writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
                await _first(self._pipe(reader, upstream[1]), self._pipe(upstream[0], writer))
                return
            host_header = b"Host: " + authority.encode()
            lines = [method + b" " + path + b" HTTP/1.1", host_header, *headers, b"Connection: close"]
            upstream[1].write(b"\r\n".join(lines) + b"\r\n\r\n")
            while length:
                data = await reader.read(min(length, MAX_HEAD_BYTES))
                if not data:
                    return
                length -= len(data)
                await self._forward(data, upstream[1])

            async def deliver() -> None:
                nonlocal started
                chunked = await self._answer(method, upstream[0], writer)
                started = True
                await self._pipe(upstream[0], writer, chunked)

            await _first(deliver(), _discard(reader))
        except (ValueError, _Malformed, asyncio.LimitOverrunError):
            _refuse(writer, b"400 Bad Request")
        except Refused:
            _refuse(writer, b"403 Forbidden")
        except (OSError, asyncio.IncompleteReadError):
            if not started:
                _refuse(writer, b"502 Bad Gateway")
        finally:
            if upstream is not None:
                upstream[1].close()
            await _hang_up(reader, writer)

    async def _answer(self, method: bytes, upstream: asyncio.StreamReader, writer: asyncio.StreamWriter) -> bool:
        """Pass on the head of the answer, marked as the last on this connection.

        Returns whether the body has to be sent in chunks. That is so if it would end with the connection, because
        clients then take an answer that was cut off for a complete one.
        """
        for _ in range(MAX_INTERIM_ANSWERS + 1):
            try:
                status, *lines = (await upstream.readuntil(b"\r\n\r\n"))[:-4].split(b"\r\n")
            except asyncio.LimitOverrunError:
                raise OSError("The answer has too many headers.") from None
            if not re.match(rb"HTTP/1\.[01] [1-9][0-9]{2}(?: |$)", status) or status[9:12] == b"101":
                raise OSError("The answer is not HTTP.")
            if status[9:10] != b"1":
                break
        else:
            raise OSError("The server sends only interim answers.")
        names = [line.partition(b":")[0].strip().lower() for line in lines]
        kept = [line for name, line in zip(names, lines, strict=True) if name not in _HOP_HEADERS]
        has_body = method != b"HEAD" and status[9:12] not in (b"204", b"304")
        chunked = has_body and not {b"content-length", b"transfer-encoding"} & set(names)
        if chunked:
            status = b"HTTP/1.1" + status[8:]
            kept.append(b"Transfer-Encoding: chunked")
        await self._forward(b"\r\n".join([status, *kept, b"Connection: close"]) + b"\r\n\r\n", writer)
        return chunked

    async def _pipe(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, chunked: bool = False) -> None:
        while data := await reader.read(MAX_HEAD_BYTES):
            await self._forward(b"%x\r\n%b\r\n" % (len(data), data) if chunked else data, writer)
        if chunked:
            await self._forward(b"0\r\n\r\n", writer)

    async def _forward(self, data: bytes, writer: asyncio.StreamWriter) -> None:
        self.transferred += len(data)
        if self.exhausted:
            raise ConnectionAbortedError
        writer.write(data)
        await writer.drain()


def _parse_request(head: bytes) -> tuple[bytes, str, bytes, list[bytes], int]:
    """Method, authority, path, headers to forward, and body length of a proxy request."""
    line, *headers = head[:-4].split(b"\r\n")
    match = re.fullmatch(rb"([A-Z]{1,20}) ([\x21-\x7e]+) HTTP/1\.[01]", line)
    if match is None:
        raise _Malformed
    method, target = match.groups()
    lengths = set()
    kept = []
    for header in headers:
        name, colon, value = header.partition(b":")
        if not colon or not re.fullmatch(rb"[!#$%&'*+.^_`|~0-9A-Za-z-]+", name) or re.search(rb"[\r\n\0]", value):
            raise _Malformed
        name = name.lower()
        if name == b"transfer-encoding":
            raise _Malformed
        if name == b"content-length":
            lengths.add(value.strip())
        if name != b"host" and name not in _HOP_HEADERS:
            kept.append(header)
    if len(lengths) > 1 or not all(re.fullmatch(rb"[0-9]{1,12}", length) for length in lengths):
        raise _Malformed
    length = int(lengths.pop()) if lengths else 0
    if method == b"CONNECT":
        if not re.fullmatch(rb".+:[0-9]+", target):
            raise _Malformed
        return method, target.decode(), b"", [], 0
    match = re.fullmatch(rb"(?i:http)://([^/?#]+)([^#]*)", target)
    if match is None:
        raise _Malformed
    authority, path = match.groups()
    return method, authority.decode(), path if path.startswith(b"/") else b"/" + path, kept, length


def _refuse(writer: asyncio.StreamWriter, status: bytes) -> None:
    if not writer.is_closing():
        writer.write(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")


async def _hang_up(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Send the end of the stream and let the client close first.

    Closing with unread data makes the system send a TCP reset instead. macOS drops a reset that arrives while the
    receive window of the client is full, and the client then waits forever.
    """
    try:
        writer.write_eof()
        await asyncio.wait_for(_discard(reader), CLOSE_SECONDS)
    except (OSError, RuntimeError):  # it is gone already, or does not react
        pass
    finally:
        writer.close()


async def _discard(reader: asyncio.StreamReader) -> None:
    """Wait for the client to hang up. Anything it still sends is not a request: the connection serves one."""
    while await reader.read(MAX_HEAD_BYTES):
        pass


async def _first(*steps: Awaitable[object]) -> None:
    """Run the steps together until one ends, and stop the others."""
    tasks = [asyncio.ensure_future(step) for step in steps]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
