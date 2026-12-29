"""A deterministic web site on 127.0.0.1 for the crawler tests."""

import gzip
import io
import signal
import socket
import threading
import time
import zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from reportlab.pdfgen import canvas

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


@pytest.fixture(autouse=True)
def hard_timeout(request):
    """Fail a test that hangs. A module sets its own limit with HARD_TIMEOUT."""
    seconds = request.module.HARD_TIMEOUT

    def stop(*_):
        pytest.fail(f"The test hung: stopped after {seconds} seconds.")

    if hasattr(signal, "SIGALRM"):
        previous = signal.signal(signal.SIGALRM, stop)
        signal.setitimer(signal.ITIMER_REAL, seconds, 1)  # again each second, in case the clean-up hangs too
        yield
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
    else:
        yield


def make_pdf_bytes(text):
    buffer = io.BytesIO()
    page = canvas.Canvas(buffer, invariant=True)
    page.drawString(72, 720, text)
    page.save()
    return buffer.getvalue()


def html(body, head=""):
    return f"<!doctype html><html><head><title>T</title>{head}</head><body>{body}</body></html>".encode()


def links(*targets):
    return "".join(f'<a href="{target}">link</a> ' for target in targets)


PDF = make_pdf_bytes("Net revenue 1,250 USD")
ROBOTS = b"User-agent: *\nDisallow: /secret\n\nUser-agent: deepseek-vision\nDisallow: /secret\nDisallow: /only-us\n"


def zeros(size, compress):
    """``size`` bytes of a valid page start and filler, gzipped in small steps if asked for."""
    packer = zlib.compressobj(9, wbits=31)
    block = b" " * 2**20
    for number in range(size >> 20):
        data = b"<html><body>x" + block[13:] if number == 0 else block
        yield packer.compress(data) if compress else data
    if compress:
        yield packer.flush()


class Site(ThreadingHTTPServer):
    """``pages`` maps a path to a body or to ``(status, headers, body)``; ``requests`` lists (path, headers) seen."""

    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), _Handler)
        self.port = self.server_address[1]
        self.host = f"127.0.0.1:{self.port}"
        self.url = f"http://{self.host}"
        self.requests = []
        self.robots = ROBOTS
        self.active = self.most_active = 0
        self.lock = threading.Lock()
        self.pages = {
            "/": html(
                "<h1>Home</h1>"
                + links(
                    "/a",
                    "/a#part",
                    "/b",
                    "/nested/1",
                    "/broken",
                    "/redirect",
                    "/secret/x",
                    "/only-us",
                    "/",
                    "/report.pdf",
                    "/download?id=7",
                    "/photo.png",
                    "/archive.zip",
                    "mailto:x@example.com",
                    "javascript:void(0)",
                    "file:///etc/passwd",
                    "http://other.example/page",
                    "http://other.example/remote.pdf",
                    f"http://user:pw@{self.host}/a",
                )  # fmt: skip
            ),
            "/a": html("<p>Page A</p>" + links("/", "/nested/1")),
            "/b": html("<p>Page B</p>"),
            "/target": html("<p>Target</p>"),
            "/secret/x": html("<p>Secret</p>"),
            "/only-us": html("<p>Only us</p>"),
            "/nested/1": html("<p>One</p>" + links("2")),
            "/nested/2": html("<p>Two</p>" + links("3", "/deep.pdf")),
            "/nested/3": html("<p>Three</p>"),
            "/redirect": (302, {"Location": "/target"}, b""),
            "/loop": (302, {"Location": "/loop"}, b""),
            "/to-secret": (302, {"Location": "/secret/x"}, b""),
            "/to-file": (302, {"Location": "file:///etc/passwd"}, b""),
            "/to-metadata": (302, {"Location": "http://169.254.169.254/latest/meta-data/"}, b""),
            "/report.pdf": (200, {"Content-Type": "application/pdf"}, PDF),
            "/deep.pdf": (200, {"Content-Type": "application/pdf"}, PDF),
            "/download?id=7": (
                200,
                {
                    "Content-Type": "application/pdf",
                    "Content-Disposition": 'attachment; filename="../../Q1 report.pdf"',
                },
                PDF,
            ),
            "/table": (200, {"Content-Type": "text/csv; charset=utf-8"}, b"a,b\n1,2\n"),
            "/photo": (200, {"Content-Type": "image/png"}, b"\x89PNG"),
            "/readme.md": html("<p>A page about a file</p>"),
            "/empty": b"",
            "/latin": (
                200,
                {"Content-Type": "text/html"},
                "<meta charset=windows-1252><p>Café 5 €</p>".encode("cp1252"),
            ),
            "/js": html(
                "<div id=x>static</div>",
                '<script>addEventListener("load", () => setTimeout(() => {'
                'document.getElementById("x").innerHTML = "Total " + 40 * 3 + \' <a href="/b">b</a> <a href="/report.pdf">r</a>\';'
                "}, 300))</script>",
            ),
        }

    def __enter__(self):
        threading.Thread(target=self.serve_forever, args=(0.05,), daemon=True).start()
        return self

    def __exit__(self, *error):
        self.shutdown()
        self.server_close()

    def paths(self):
        return [path for path, _ in self.requests]


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        site = self.server
        with site.lock:
            site.requests.append((self.path, dict(self.headers)))
            site.active += 1
            site.most_active = max(site.most_active, site.active)
        try:
            self.answer(site)
        except OSError:
            pass  # the client hung up
        finally:
            with site.lock:
                site.active -= 1

    def answer(self, site):
        if self.path == "/robots.txt":
            return self.send(200, {"Content-Type": "text/plain"}, site.robots)
        if self.path.startswith("/slow"):
            time.sleep(20 if self.path == "/slow" else 0.3)
            return self.send(200, {}, html("<p>Slow</p>"))
        if self.path in ("/big", "/bomb", "/big.pdf", "/bomb.pdf") or self.path.startswith("/heavy"):
            compress = "bomb" in self.path
            kind = "application/pdf" if self.path.endswith("pdf") else "text/html"
            self.send_response(200)
            self.send_header("Content-Type", kind)
            if compress:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            size = 300 if compress else 45 if self.path.startswith("/heavy") else 60
            for block in zeros(size << 20, compress):
                self.wfile.write(block)
            return None
        page = site.pages.get(self.path, (404, {}, html("<h1>Not found</h1>")))
        status, headers, body = page if isinstance(page, tuple) else (200, {}, page)
        return self.send(status, headers, body)

    def send(self, status, headers, body):
        self.send_response(status)
        for name, value in ({"Content-Type": "text/html; charset=utf-8"} | headers).items():
            self.send_header(name, value)
        if "gzip" in self.headers.get("Accept-Encoding", "") and len(body) > 1000:
            body = gzip.compress(body)
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass
