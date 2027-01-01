"""Send one request and record the facts: status, timing, headers, body, DNS and TLS.

Written on the standard library's sockets rather than an HTTP client because the point is to
know *which step* failed (name, connection, certificate, response) and to hold every step,
including name lookup and a slowly dripping body, to one overall deadline.
"""

from __future__ import annotations

import errno
import http.client
import json
import re
import socket
import ssl
import string
import threading
import time
import zlib
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from http.cookiejar import CookieJar
from urllib.parse import quote, urljoin, urlsplit
from urllib.request import Request

from helix_watcher import __version__, guard
from helix_watcher.config import Check, JsonScalar
from helix_watcher.redact import keep_headers, redact, redact_url

#: As many as browsers follow.
MAX_REDIRECTS = 20
#: How much of a body is compared with expect_text and expect_json.
MAX_BODY_BYTES = 1024 * 1024
#: How much of it, with secrets removed, the cause rules may look at.
MAX_KEPT_CHARS = 64 * 1024

#: Encodings a page may name. Python knows many more, some of them slow or not for text.
_CHARSET = re.compile(
    r"(?:utf-?(?:8|16)|us-ascii|iso-(?:8859|2022)-|latin|windows-|cp125|shift|euc-|gb|big5|koi8)[\w-]*",
    re.I,
)
#: Compression that browsers understand and the standard library does not.
_UNREADABLE = re.compile(r"\b(?:br|zstd|compress)\b")
_META_CHARSET = re.compile(rb"<meta[^>]{0,200}charset=[\"']?([\w-]{1,40})", re.I)

_REDIRECTS = (301, 302, 303, 307, 308)


class ErrorKind(StrEnum):
    DNS = "dns"
    CONNECTION = "connection"
    CERTIFICATE = "certificate"
    TLS = "tls"
    TIMEOUT = "timeout"
    REDIRECT = "redirect"
    BAD_RESPONSE = "bad_response"
    #: Helix refused to open the address. This says nothing about the site.
    NOT_ALLOWED = "not_allowed"


class Step(StrEnum):
    """What the probe was doing, so an error can say where it happened."""

    DNS = "looking up the name"
    CONNECT = "connecting"
    TLS = "setting up the secure connection"
    RESPONSE = "waiting for the response"
    BODY = "reading the response body"


@dataclass(frozen=True)
class ProbeError:
    kind: ErrorKind
    step: Step
    message: str
    #: OpenSSL's verify code or the resolver's error number, which the cause rules read.
    code: int | None = None


@dataclass(frozen=True)
class Observation:
    """What one request showed. Everything here already had its secrets removed."""

    url: str
    method: str
    started_at: datetime
    seconds: float
    final_url: str
    status: int | None = None
    headers: Mapping[str, str] = field(default_factory=dict)
    body: str = ""
    addresses: tuple[str, ...] = ()
    tls_version: str | None = None
    certificate_issuer: str | None = None
    certificate_expires: datetime | None = None
    error: ProbeError | None = None
    #: How the response differs from what helix.yml expects; empty when it matches.
    mismatches: tuple[str, ...] = ()
    #: Why the content could not be compared, when nothing else was wrong.
    unsure: str | None = None
    #: How long each step took, over all redirects. Adds up to `seconds`.
    timings: Mapping[Step, float] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.error is None and not self.mismatches and self.unsure is None

    @property
    def got_response(self) -> bool:
        return self.status is not None

    @property
    def problems(self) -> tuple[str, ...]:
        if self.error is None:
            return self.mismatches
        return (f"{self.error.message} (while {self.error.step.value})", *self.mismatches)


@dataclass
class _Facts:
    """Filled in as the probe advances, so a failure keeps what was learned before it."""

    url: str
    redirected: bool = False
    step: Step = Step.DNS
    status: int | None = None
    headers: dict[str, str] = field(default_factory=dict)
    body: bytes = b""
    addresses: tuple[str, ...] = ()
    tls_version: str | None = None
    issuer: str | None = None
    expires: datetime | None = None
    #: Kept for the redirects of one probe. Some sites send everyone round until a cookie is back.
    cookies: CookieJar = field(default_factory=CookieJar)
    spent: dict[Step, float] = field(default_factory=lambda: dict.fromkeys(Step, 0.0))
    _since: float = field(default_factory=time.monotonic)

    def enter(self, step: Step) -> None:
        """Go on to a step. The time since the last call belongs to the step that ends here."""
        now = time.monotonic()
        self.spent[self.step] += now - self._since
        self._since = now
        self.step = step


class _ProbeFailed(Exception):
    def __init__(self, kind: ErrorKind, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.code = code


class _Deadline:
    def __init__(self, seconds: float) -> None:
        self._end = time.monotonic() + seconds

    def left(self) -> float:
        left = self._end - time.monotonic()
        if left <= 0:
            raise TimeoutError
        return left


def probe(check: Check) -> Observation:
    """Run a check once. Network trouble is a result, never an exception."""
    started_at = datetime.now(UTC)
    facts = _Facts(url=check.url)
    error: ProbeError | None = None
    try:
        _follow(check, facts, _Deadline(check.timeout))
    except _ProbeFailed as exc:
        error = ProbeError(exc.kind, facts.step, redact(str(exc)), exc.code)
    except TimeoutError:
        message = f"no answer within {check.timeout:g} s"
        if facts.step is Step.BODY:
            message = f"the response was not complete within {check.timeout:g} s"
        error = ProbeError(ErrorKind.TIMEOUT, facts.step, message)
    facts.enter(facts.step)
    text, doubt = _read_text(facts.body, facts.headers)
    mismatches: list[str] = []
    unsure = None
    if error is None and facts.status is not None:
        mismatches = compare_status(check, facts.status)
        content = compare_body(check, text)
        if doubt is None:
            mismatches += content
        elif content and not mismatches:
            unsure = f"the content could not be compared with helix.yml: {doubt}"
    return Observation(
        url=redact_url(check.url),
        method=check.method,
        started_at=started_at,
        seconds=sum(facts.spent.values()),
        final_url=redact_url(facts.url),
        status=facts.status,
        headers=keep_headers(facts.headers),
        body=redact(text[:MAX_KEPT_CHARS]),
        addresses=facts.addresses,
        tls_version=facts.tls_version,
        certificate_issuer=facts.issuer,
        certificate_expires=facts.expires,
        error=error,
        mismatches=tuple(redact(m) for m in mismatches),
        unsure=unsure,
        timings=facts.spent,
    )


def _read_text(body: bytes, headers: Mapping[str, str]) -> tuple[str, str | None]:
    """Unpack and decode a body as a browser would.

    Also returns why something that is missing from the text may still be on the page.
    """
    # The request asks for plain content, but some servers only have a compressed copy.
    encoding = headers.get("content-encoding", "").strip().lower()
    if packed := _UNREADABLE.search(encoding):
        return "", f"the page is compressed with {packed.group()}, which Helix cannot unpack"
    cut = len(body) >= MAX_BODY_BYTES
    if encoding in ("gzip", "x-gzip", "deflate"):
        # Zlib's own header or gzip's, then none at all, which some servers call deflate too.
        for header in (zlib.MAX_WBITS | 32, -zlib.MAX_WBITS):
            with suppress(zlib.error):  # when both fail it is shown as it came
                body = zlib.decompressobj(header).decompress(body, MAX_BODY_BYTES)
                cut = cut or len(body) >= MAX_BODY_BYTES
                break
    doubt = "Helix reads only the first 1 MB of a page" if cut else None
    named = re.search(r"charset=[\"']?([\w-]+)", headers.get("content-type", ""), re.I)
    meta = _META_CHARSET.search(body[:2048])
    charset = named.group(1) if named else meta.group(1).decode() if meta else "utf-8"
    if body.startswith(b"\xef\xbb\xbf"):
        charset = "utf-8-sig"
    if _CHARSET.fullmatch(charset):
        with suppress(LookupError):
            return body.decode(charset, errors="replace"), doubt
    text = body.decode(errors="replace")
    if "\ufffd" in text:
        doubt = doubt or "the page names a character encoding that Helix does not know"
    return text, doubt


def compare_status(check: Check, status: int) -> list[str]:
    if status in check.expect_status:
        return []
    return [f"status {status}, expected {' or '.join(str(s) for s in check.expect_status)}"]


def compare_body(check: Check, body: str) -> list[str]:
    """List how a body differs from what the check expects."""
    problems = []
    if check.expect_text is not None and check.expect_text not in body:
        problems.append(f"the text {_show(check.expect_text)} is not on the page")
    if not check.expect_json:
        return problems
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return [*problems, "the response is not valid JSON"]
    for path, expected in check.expect_json.items():
        found, value = _look_up(data, path)
        if not found:
            problems.append(f"the JSON has no field '{path}'")
        elif not _same(value, expected):
            problems.append(f"JSON field '{path}' is {_show(value)}, expected {_show(expected)}")
    return problems


def _look_up(data: object, path: str) -> tuple[bool, object]:
    if isinstance(data, dict) and path in data:  # a field name that itself contains a dot
        return True, data[path]
    for part in path.split("."):
        if isinstance(data, dict) and part in data:
            data = data[part]
        elif isinstance(data, list) and part.isascii() and part.isdigit() and int(part) < len(data):
            data = data[int(part)]
        else:
            return False, None
    return True, data


def _same(value: object, expected: JsonScalar) -> bool:
    if isinstance(value, bool) or isinstance(expected, bool):  # True == 1 in Python, not in JSON
        return value is expected
    return value == expected


def _show(value: object) -> str:
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 80 else text[:77] + "..."


def _follow(check: Check, facts: _Facts, deadline: _Deadline) -> None:
    """Send the request, following redirects unless the redirect itself is expected."""
    method, body = check.method, check.body
    first_host = urlsplit(check.url).hostname
    for _ in range(MAX_REDIRECTS + 1):
        # The setting covers the host that the settings file names, not where it redirects to.
        private_ok = check.allow_private and urlsplit(facts.url).hostname == first_host
        _request(facts, method, body, check.body_type, deadline, private_ok=private_ok)
        target = facts.headers.get("location")
        if facts.status not in _REDIRECTS or facts.status in check.expect_status or not target:
            return
        # Browsers accept an address with spaces or plain UTF-8 in it, so visitors get there.
        target = quote(target.encode("latin-1", "replace"), safe=string.punctuation)
        try:
            next_url = urljoin(facts.url, target)
            parts = urlsplit(next_url)
            usable = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
        except ValueError:
            usable = False
        if not usable:
            raise _ProbeFailed(ErrorKind.REDIRECT, "redirected to an address that is not valid")
        if facts.status == 303 or (facts.status in (301, 302) and method == "POST"):
            method, body = "GET", None
        if body is not None and parts.hostname != first_host:
            raise _ProbeFailed(
                ErrorKind.REDIRECT,
                "redirected to another host; the request body was not sent there",
            )
        facts.url = next_url
        facts.redirected = True
    raise _ProbeFailed(ErrorKind.REDIRECT, f"more than {MAX_REDIRECTS} redirects")


def _request(
    facts: _Facts,
    method: str,
    body: bytes | None,
    body_type: str | None,
    deadline: _Deadline,
    *,
    private_ok: bool,
) -> None:
    parts = urlsplit(facts.url)
    host = parts.hostname or ""
    port = parts.port or (443 if parts.scheme == "https" else 80)
    facts.status, facts.headers, facts.body = None, {}, b""
    facts.tls_version, facts.issuer, facts.expires = None, None, None

    facts.enter(Step.DNS)
    facts.addresses = _resolve(host, port, deadline)
    if not private_ok and not all(guard.is_public(a) for a in facts.addresses):
        facts.addresses = ()  # an issue can be public, so it does not say where this led
        if facts.redirected:
            # A hijacked site must not be able to point the watcher at the runner's own network.
            raise _ProbeFailed(ErrorKind.REDIRECT, "redirected to a private network address")
        raise _ProbeFailed(
            ErrorKind.NOT_ALLOWED,
            "the address leads to a private network. If that is meant to be, add "
            "'allow_private: true' to this site in helix.yml",
        )

    facts.enter(Step.CONNECT)
    sock = _connect(facts.addresses, port, deadline)
    try:
        if parts.scheme == "https":
            facts.enter(Step.TLS)
            sock = _secure(sock, host, facts, deadline)
        facts.enter(Step.RESPONSE)
        _exchange(sock, facts, method, body, body_type, deadline)
    finally:
        sock.close()


def _resolve(host: str, port: int, deadline: _Deadline) -> tuple[str, ...]:
    """Look a name up in a side thread, because the system resolver takes no timeout."""
    addresses: list[str] = []
    errors: list[OSError | UnicodeError] = []

    def look_up() -> None:
        try:
            infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
        except (OSError, UnicodeError) as exc:
            errors.append(exc)
        else:
            # IPv4 first: GitHub's runners have no IPv6 route.
            infos.sort(key=lambda info: info[0] != socket.AF_INET)
            addresses.extend(dict.fromkeys(str(info[4][0]) for info in infos))

    thread = threading.Thread(target=look_up, daemon=True)
    thread.start()
    thread.join(deadline.left())
    if errors:
        code = errors[0].errno if isinstance(errors[0], socket.gaierror) else None
        reason = getattr(errors[0], "strerror", None) or str(errors[0])
        raise _ProbeFailed(ErrorKind.DNS, f"the name {host} could not be found: {reason}", code)
    if thread.is_alive():
        raise TimeoutError
    return tuple(addresses)


def _connect(addresses: tuple[str, ...], port: int, deadline: _Deadline) -> socket.socket:
    errors: list[OSError] = []
    for index, address in enumerate(addresses):
        # Share the time, so one address that never answers leaves some for the next.
        share = deadline.left() / (len(addresses) - index)
        try:
            return socket.create_connection((address, port), timeout=share)
        except OSError as exc:
            errors.append(exc)
    deadline.left()
    # "No route" is about this machine. What another address answered says more about the site.
    last = next((e for e in errors if e.errno != errno.ENETUNREACH), next(iter(errors), None))
    if last is None or isinstance(last, TimeoutError):
        raise TimeoutError
    raise _ProbeFailed(
        ErrorKind.CONNECTION, f"could not connect: {last.strerror or last}", last.errno
    )


def _secure(sock: socket.socket, host: str, facts: _Facts, deadline: _Deadline) -> ssl.SSLSocket:
    context = ssl.create_default_context()
    context.set_alpn_protocols(["http/1.1"])
    sock.settimeout(deadline.left())
    try:
        secure = context.wrap_socket(sock, server_hostname=host)
    except ssl.SSLCertVerificationError as exc:
        raise _ProbeFailed(
            ErrorKind.CERTIFICATE, f"certificate refused: {exc.verify_message}", exc.verify_code
        ) from None
    except TimeoutError:
        raise
    except OSError as exc:  # includes ssl.SSLError
        reason = getattr(exc, "reason", None) or exc.strerror or type(exc).__name__
        raise _ProbeFailed(ErrorKind.TLS, f"no secure connection: {reason}") from None
    facts.tls_version = secure.version()
    facts.issuer, facts.expires = _certificate_facts(secure)
    return secure


def _certificate_facts(sock: ssl.SSLSocket) -> tuple[str | None, datetime | None]:
    certificate = sock.getpeercert() or {}
    issuer: dict[str, str] = {}
    for group in certificate.get("issuer", ()):
        for pair in group:
            issuer[str(pair[0])] = str(pair[1])
    expires = certificate.get("notAfter")
    return (
        issuer.get("organizationName") or issuer.get("commonName"),
        datetime.fromtimestamp(ssl.cert_time_to_seconds(expires), UTC)
        if isinstance(expires, str)
        else None,
    )


def _exchange(
    sock: socket.socket,
    facts: _Facts,
    method: str,
    body: bytes | None,
    body_type: str | None,
    deadline: _Deadline,
) -> None:
    parts = urlsplit(facts.url)
    host = parts.netloc.rpartition("@")[2]
    connection = http.client.HTTPConnection(host)
    connection.sock = sock
    target = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
    headers = {
        "Host": host,
        "User-Agent": f"helix-watcher/{__version__}",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Cache-Control": "no-cache",
        "Connection": "close",
    }
    if body_type is not None and body is not None:
        headers["Content-Type"] = body_type
    # The cookie jar of the standard library decides which cookies may go to which address.
    request = Request(facts.url)
    facts.cookies.add_cookie_header(request)
    if cookie := request.get_header("Cookie"):
        headers["Cookie"] = cookie

    # A socket timeout restarts with every byte, so a slow drip could last for ever. This ends
    # the connection at the deadline. It calls the plain socket's shutdown because the TLS
    # version of it discards state the reading thread is still using.
    expired = threading.Event()

    def hang_up() -> None:
        expired.set()
        with suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)

    left = deadline.left()
    sock.settimeout(left)
    timer = threading.Timer(left, hang_up)
    timer.daemon = True
    timer.start()
    try:
        connection.request(method, target, body=body, headers=headers)
        response = connection.getresponse()
        facts.cookies.extract_cookies(response, request)
        facts.status = response.status
        for name, value in response.getheaders():
            facts.headers.setdefault(name.lower(), value)
        facts.enter(Step.BODY)
        facts.body = response.read(MAX_BODY_BYTES)
        ended_early = bool(response.length) and len(facts.body) < MAX_BODY_BYTES
    except TimeoutError:
        raise
    except (OSError, http.client.HTTPException, ValueError) as exc:
        if expired.is_set():
            raise TimeoutError from None
        kind = ErrorKind.CONNECTION if isinstance(exc, OSError) else ErrorKind.BAD_RESPONSE
        detail = (isinstance(exc, OSError) and exc.strerror) or type(exc).__name__
        message = "the server closed the connection without a complete answer"
        raise _ProbeFailed(kind, f"{message}: {detail}") from None
    finally:
        timer.cancel()
    if expired.is_set():
        raise TimeoutError
    if ended_early:
        raise _ProbeFailed(ErrorKind.BAD_RESPONSE, "the response ended early")
