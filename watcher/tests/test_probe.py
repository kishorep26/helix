"""The probe against a real server on this machine, including one that misbehaves."""

from __future__ import annotations

import http.server
import json
import shutil
import socket
import ssl
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from helix_watcher import probe as probe_module
from helix_watcher.config import Check, JsonScalar
from helix_watcher.probe import ErrorKind, Step, compare, probe


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        path = self.path.partition("?")[0]
        if path == "/drip":  # never idle for long, never done
            self._start(200, {"Content-Length": "100000"})
            for _ in range(100):
                try:
                    self.wfile.write(b"x")
                    self.wfile.flush()
                except OSError:
                    return
                time.sleep(0.05)
        elif path == "/silent":
            time.sleep(1.5)
        elif path == "/short":
            self._start(200, {"Content-Length": "100"})
            self.wfile.write(b"only this")
        elif path == "/garbage":
            self.wfile.write(b"this is not http\r\n\r\n")
        elif path == "/moved":
            self._start(302, {"Location": "/ok?token=abc"})
        elif path == "/loop":
            self._start(302, {"Location": "/loop"})
        elif path == "/elsewhere":
            port = self.headers["Host"].partition(":")[2]
            self._start(307, {"Location": f"http://127.0.0.1:{port}/ok"})
        elif path == "/bad-target":
            self._start(302, {"Location": "file:///etc/passwd"})
        elif path == "/big":
            self._start(200, {})
            self.wfile.write(b"x" * (2 * 1024 * 1024))
        elif path == "/secret":
            self._start(500, {"Set-Cookie": "id=hunter2"})
            self.wfile.write(b'{"password": "hunter2", "database": false}')
        else:
            self._start(200, {"Content-Type": "application/json"})
            self.wfile.write(json.dumps({"path": self.path}).encode())

    def do_POST(self) -> None:
        body = self.rfile.read(int(self.headers["Content-Length"])).decode()
        if self.path == "/elsewhere":
            self.do_GET()
            return
        self._start(200, {})
        answer = {"got": json.loads(body), "type": self.headers["Content-Type"]}
        self.wfile.write(json.dumps(answer).encode())

    def do_HEAD(self) -> None:
        self._start(200, {"Content-Length": "5"})

    def _start(self, status: int, headers: dict[str, str]) -> None:
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.end_headers()

    def log_message(self, format: str, *args: object) -> None:
        pass


class Server(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # clients that hang up early are part of these tests


def serve(context: ssl.SSLContext | None = None) -> Iterator[int]:
    server = Server(("127.0.0.1", 0), Handler)
    if context is not None:
        server.socket = context.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1]
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="module")
def port() -> Iterator[int]:
    yield from serve()


def ask(
    port: int,
    path: str,
    *,
    timeout: float = 5,
    method: str = "GET",
    body: bytes | None = None,
    status: int = 200,
    host: str = "127.0.0.1",
) -> probe_module.Observation:
    return probe(
        Check(
            "test",
            f"http://{host}:{port}{path}",
            timeout,
            method=method,
            expect_status=(status,),
            body=body,
            body_type="application/json" if body else None,
        )
    )


def test_a_good_response(port: int) -> None:
    seen = ask(port, "/ok")
    assert seen.ok
    assert (seen.status, seen.addresses) == (200, ("127.0.0.1",))
    assert json.loads(seen.body) == {"path": "/ok"}
    assert seen.headers["content-type"] == "application/json"


def test_post_sends_the_body(port: int) -> None:
    seen = ask(port, "/", method="POST", body=b'{"a": 1}')
    assert json.loads(seen.body) == {"got": {"a": 1}, "type": "application/json"}


def test_head(port: int) -> None:
    assert ask(port, "/", method="HEAD").ok


@pytest.mark.parametrize(("path", "step"), [("/silent", Step.RESPONSE), ("/drip", Step.BODY)])
def test_the_timeout_covers_silence_and_dripping(port: int, path: str, step: Step) -> None:
    start = time.monotonic()
    seen = ask(port, path, timeout=0.5)
    assert time.monotonic() - start < 1.2
    assert seen.error is not None
    assert (seen.error.kind, seen.error.step) == (ErrorKind.TIMEOUT, step)


def test_a_slow_name_lookup_ends_at_the_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    def slow(*args: object, **kwargs: object) -> list[object]:
        time.sleep(1)
        return []

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    seen = ask(80, "/", timeout=0.2)
    assert seen.error is not None
    assert (seen.error.kind, seen.error.step) == (ErrorKind.TIMEOUT, Step.DNS)


def test_an_unknown_name(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(*args: object, **kwargs: object) -> list[object]:
        raise socket.gaierror(socket.EAI_NONAME, "not known")

    monkeypatch.setattr(socket, "getaddrinfo", fail)
    seen = ask(80, "/")
    assert seen.error is not None
    assert (seen.error.kind, seen.error.code) == (ErrorKind.DNS, socket.EAI_NONAME)


def test_nobody_listening() -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
    seen = ask(port, "/")
    assert seen.error is not None
    assert seen.error.kind is ErrorKind.CONNECTION


@pytest.mark.parametrize("path", ["/short", "/garbage"])
def test_broken_responses(port: int, path: str) -> None:
    seen = ask(port, path)
    assert seen.error is not None
    assert seen.error.kind is ErrorKind.BAD_RESPONSE


def test_redirects_are_followed(port: int) -> None:
    seen = ask(port, "/moved")
    assert seen.ok
    assert seen.final_url.endswith("/ok?token=[hidden]")


def test_an_expected_redirect_is_not_followed(port: int) -> None:
    seen = ask(port, "/moved", status=302)
    assert seen.ok
    assert seen.status == 302


@pytest.mark.parametrize("path", ["/loop", "/bad-target"])
def test_bad_redirects(port: int, path: str) -> None:
    seen = ask(port, path)
    assert seen.error is not None
    assert seen.error.kind is ErrorKind.REDIRECT


def test_a_redirect_cannot_reach_a_private_address(port: int) -> None:
    seen = ask(port, "/elsewhere", host="localhost")
    assert seen.error is not None
    assert "private network" in seen.error.message


def test_a_body_is_not_sent_on_to_another_host(port: int) -> None:
    seen = ask(port, "/elsewhere", host="localhost", method="POST", body=b"{}")
    assert seen.error is not None
    assert "not sent there" in seen.error.message


def test_a_huge_body_is_cut(port: int) -> None:
    seen = ask(port, "/big")
    assert seen.ok
    assert len(seen.body) == probe_module.MAX_KEPT_CHARS


def test_an_observation_holds_no_secrets(port: int) -> None:
    seen = ask(port, "/secret?key=hunter2")
    assert "hunter2" not in repr(seen)
    assert seen.problems == ("status 500, expected 200",)


def certificate(folder: Path, name: str) -> Path:
    path = folder / "both.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
         "-subj", "/O=Test/CN=test", "-addext", f"subjectAltName={name}",
         "-keyout", str(path), "-out", str(folder / "cert.pem")],
        check=True, capture_output=True,
    )  # fmt: skip
    path.write_text(path.read_text() + (folder / "cert.pem").read_text())
    return path


@pytest.mark.skipif(shutil.which("openssl") is None, reason="needs openssl")
@pytest.mark.parametrize(
    ("name", "trusted", "code"),
    [("IP:127.0.0.1", True, None), ("IP:127.0.0.1", False, 18), ("DNS:other.example", True, 64)],
)
def test_certificates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, trusted: bool, code: int | None
) -> None:
    pem = certificate(tmp_path, name)
    if trusted:
        monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "cert.pem"))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    for port in serve(context):
        seen = probe(Check("test", f"https://127.0.0.1:{port}/", 5))
        if code is None:
            assert seen.ok
            assert seen.certificate_issuer == "Test"
            assert seen.certificate_expires is not None
        else:
            assert seen.error is not None
            assert (seen.error.kind, seen.error.code) == (ErrorKind.CERTIFICATE, code)


@pytest.mark.parametrize(
    ("body", "expected", "problem"),
    [
        ('{"a": {"b": [1, 2]}}', {"a.b.1": 2}, None),
        ('{"a.b": 1}', {"a.b": 1}, None),
        ('{"a": 1.0}', {"a": 1}, None),
        ('{"a": null}', {"a": None}, None),
        ('{"a": 1}', {"a": True}, "JSON field 'a' is 1, expected true"),
        ('{"a": "true"}', {"a": True}, "JSON field 'a' is \"true\", expected true"),
        ("{}", {"a": None}, "the JSON has no field 'a'"),
        ('{"a": [1]}', {"a.5": 1}, "the JSON has no field 'a.5'"),
        ("<html>", {"a": 1}, "the response is not valid JSON"),
    ],
)
def test_expected_json(body: str, expected: dict[str, JsonScalar], problem: str | None) -> None:
    check = Check("test", "https://a.example/", 5, expect_json=expected)
    assert compare(check, 200, body) == ([problem] if problem else [])


def test_expected_text_and_status() -> None:
    check = Check("test", "https://a.example/", 5, expect_status=(200, 204), expect_text="cart")
    assert compare(check, 204, "the cart") == []
    assert compare(check, 500, "oops", cut=True) == [
        "status 500, expected 200 or 204",
        'the text "cart" is not on the page in the first 1 MB',
    ]
