"""Count first, then let the engine look.

The engine asks `Hosted.vet_url` about every address just before it opens it: the typed one, and
each one a redirect leads to. `_Counting` uses that moment to count, so nobody can get around the
limits for a site by sending Helix there through a redirect.
"""

from __future__ import annotations

import secrets
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from typing import Any
from urllib.parse import urlsplit

from helix.engine import (
    DEFAULT_CONTROL_URLS,
    Check,
    Hosted,
    WebResult,
    check_address,
    is_public,
    probe,
    redact,
)
from helix.limits import PLACE, REUSE_SECONDS, Keys, refusal
from helix.logs import log
from helix.opt_out import OptOutAnswer, file_address, read_wish
from helix.problems import Code, Problem, opted_out, unavailable
from helix.store import Rule, Store, StoreDown, Taken, Usage

LOOKUP_SECONDS = 5
#: More addresses than any ordinary name has. Counting them all would only make work.
MAX_IPS = 16


@dataclass(frozen=True)
class Answer:
    result: dict[str, Any]
    #: True when this is the result of an earlier check of the same address.
    reused: bool
    #: What the visitor has left: in these ten minutes, and in these 24 hours.
    remaining: tuple[int, int]


class _Reused(Exception):
    def __init__(self, result: dict[str, Any]) -> None:
        self.result = result


@dataclass(frozen=True, kw_only=True)
class _Counting(Hosted):
    before_opening: Callable[[str], None]

    def vet_url(self, url: str) -> None:
        super().vet_url(url)
        self.before_opening(url)


def look_up(host: str) -> list[str]:
    """The public IPv4 addresses of a name, which are the ones the engine may connect to."""
    found: list[str] = []

    def ask() -> None:
        try:
            infos = socket.getaddrinfo(host, None, socket.AF_INET, socket.SOCK_STREAM)
        except (OSError, UnicodeError):
            return  # the engine will find out the same and say it better
        found.extend(dict.fromkeys(str(info[4][0]) for info in infos))

    thread = threading.Thread(target=ask, daemon=True)  # the system's lookup takes no time limit
    thread.start()
    thread.join(LOOKUP_SECONDS)
    return [ip for ip in found if is_public(ip)][:MAX_IPS]


class Checker:
    def __init__(self, store: Store, hosted: Hosted, salt: str) -> None:
        self._store = store
        self._hosted = hosted
        self._keys = Keys(salt)

    def check(self, typed: str, network: str) -> Answer:
        """Check an address for the visitor in this network, or raise a Problem that says why not.

        Blocks for as long as the check takes.
        """
        started = time.monotonic()
        remaining = self._count_visitor(network)
        gate = _Gate(self._store, self._keys, self._take)
        result: WebResult | None = None
        try:
            result = check_address(typed, self._counting(gate.before_opening))
        except _Reused as earlier:
            log("check", outcome="reused")
            return Answer(earlier.result, True, remaining)
        finally:
            gate.close(result)
        if gate.stopped is not None:  # the engine took it for a fault of its own
            raise gate.stopped
        log(
            "check",
            outcome=result["verdict"],
            cause=result["cause"]["name"] if result["cause"] else None,
            # Never for a refused address, and never more than the name of the site.
            host=redact(urlsplit(result["address"] or "").hostname or "") or None,
            status=result["status"],
            tries=result["tries"],
            seconds=round(time.monotonic() - started, 2),
        )
        if result["verdict"] == "not allowed":
            raise Problem(Code.ADDRESS_NOT_ALLOWED, f"{result['summary']}.")
        return Answer(dict(result), False, remaining)

    def opt_out(self, typed: str, network: str) -> OptOutAnswer:
        """Read the one file in which a site's owner can ask Helix to stay away, or to come back.

        The file is the proof: nobody else can put it there. So it is asked for on the site's own
        name and without following a redirect, which could lead to somebody else's file.
        """
        remaining = self._count_visitor(network)
        host, url = file_address(typed)
        gate = _Gate(self._store, self._keys, self._take)
        hosted = replace(self._counting(gate.before_opening_the_file), max_redirects=0)
        try:
            seen = probe(Check("opt-out", url, hosted.seconds_per_try), hosted)
        finally:
            gate.close(None)
        wish = read_wish(seen)
        try:
            if wish.blocked is None:
                blocked_by = self._store.blocked_by(host)
            else:
                blocked_by = self._store.set_blocked(host, wish.blocked, time.time())
        except StoreDown as exc:
            log("store_down", reason=str(exc))
            raise unavailable() from None
        log("opt_out", host=redact(host), wish=wish.blocked, status=seen.status)
        return OptOutAnswer(host, wish, blocked_by, self._store.lasting, remaining)

    def _counting(self, before_opening: Callable[[str], None]) -> _Counting:
        same = {field.name: getattr(self._hosted, field.name) for field in fields(Hosted)}
        return _Counting(**same, before_opening=before_opening)

    def _count_visitor(self, network: str) -> tuple[int, int]:
        """Count a request and say how many are left, in ten minutes and in a day.

        Comes before anything is known about the address, so that trying out what Helix refuses
        is not free either.
        """
        rules = self._keys.visitor(network)
        ten_minutes, day = (
            max(0, rule.most - use.used) for rule, use in zip(rules, self._take(rules), strict=True)
        )
        return ten_minutes, day

    def _take(self, rules: list[Rule], holder: str | None = None) -> list[Usage]:
        now = time.time()
        try:
            taken: Taken = self._store.take(rules, now, holder)
        except StoreDown as exc:
            log("store_down", reason=str(exc))
            raise unavailable() from None
        if not taken.granted:
            problem = refusal(rules, taken, now)
            log("refused", code=problem.code.value[0])
            raise problem
        return taken.usage


class _Gate:
    """What one check has counted so far."""

    def __init__(
        self,
        store: Store,
        keys: Keys,
        take: Callable[[list[Rule], str | None], list[Usage]],
    ) -> None:
        self._store = store
        self._keys = keys
        self._take = take
        self._holder = secrets.token_hex(8)
        self._address: str | None = None
        self._hosts: set[str] = set()
        self._has_place = False
        #: Why the check was ended on the way. Nothing was sent to the address that caused it.
        self.stopped: Problem | None = None

    def before_opening(self, url: str) -> None:
        first = self._address is None
        host = _host(url)
        if not first and (host in self._hosts or url in DEFAULT_CONTROL_URLS):
            # A second try, a redirect within the site, or Helix testing its own network.
            return
        try:
            if first:
                self._address = self._keys.address(url)
            blocked_by, result = self._store.look(
                host, self._address if first else None, time.time() - REUSE_SECONDS
            )
            if blocked_by is not None:
                raise opted_out()
            if result is not None:
                raise _Reused(result)
            self._count(host, first)
        except StoreDown as exc:
            log("store_down", reason=str(exc))
            self.stopped = unavailable()
            raise self.stopped from None
        except Problem as problem:
            self.stopped = problem
            raise

    def before_opening_the_file(self, url: str) -> None:
        """Also for a blocked site, because its owner may want to lift that."""
        self._count(_host(url), first=True)

    def _count(self, host: str, first: bool) -> None:
        rules = self._keys.target(host, look_up(host))
        self._take([*self._keys.everyone(), *rules] if first else rules, self._holder)
        self._hosts.add(host)
        self._has_place = True

    def close(self, result: WebResult | None) -> None:
        """Give the place back, and keep the result for the next minute."""
        if not self._has_place:
            return
        # A fault in Helix and a limit are about now and not about the site.
        worth_keeping = (
            result is not None
            and self.stopped is None
            and result["verdict"] != "not allowed"
            and not (result["note"] or "").startswith("internal error")
        )
        keep = (self._address, result) if worth_keeping and self._address else None
        try:
            self._store.finish(PLACE, self._holder, time.time(), REUSE_SECONDS, keep)
        except StoreDown as exc:
            # The check was counted and is done. The place frees itself after a while.
            log("store_down", reason=str(exc), after_check=True)


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").removesuffix(".")
