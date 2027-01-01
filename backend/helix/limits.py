"""How often Helix may be used. The numbers are those of the build plan and the same everywhere."""

from __future__ import annotations

import hashlib
import hmac
from datetime import UTC, datetime

from helix.problems import Code, Problem
from helix.store import Rule, Taken

TEN_MINUTES = 600
DAY = 24 * 3600

VISITOR_PER_TEN_MINUTES = 10
VISITOR_PER_DAY = 30
HOST_PER_TEN_MINUTES = 6
IP_PER_TEN_MINUTES = 30
EVERYONE_PER_DAY = 300
AT_ONCE = 5
#: The same address within this time gets the earlier result.
REUSE_SECONDS = 60
#: A place that was never given back, because its process was ended, is free after this time. It
#: must be longer than the longest check: 120 seconds for a free Render service, and lookups.
PLACE_SECONDS = 180

EVERYONE = "everyone"
PLACE = "place"


class Keys:
    """Turns who and what is counted into salted hashes. Only those are ever written down."""

    def __init__(self, salt: str) -> None:
        self._salt = salt.encode()

    def _hash(self, kind: str, value: str) -> str:
        text = f"{kind}:{value}".encode()
        return f"{kind}:{hmac.new(self._salt, text, hashlib.sha256).hexdigest()[:32]}"

    def visitor(self, network: str) -> list[Rule]:
        key = self._hash("visitor", network)
        return [
            Rule(key, VISITOR_PER_TEN_MINUTES, TEN_MINUTES),
            Rule(key, VISITOR_PER_DAY, DAY),
        ]

    def target(self, host: str, ips: list[str]) -> list[Rule]:
        return [
            Rule(self._hash("host", host), HOST_PER_TEN_MINUTES, TEN_MINUTES),
            *(Rule(self._hash("ip", ip), IP_PER_TEN_MINUTES, TEN_MINUTES) for ip in ips),
        ]

    def everyone(self) -> list[Rule]:
        return [Rule(EVERYONE, EVERYONE_PER_DAY, DAY), Rule(PLACE, AT_ONCE, PLACE_SECONDS)]

    def address(self, url: str) -> str:
        return self._hash("address", url)


def refusal(rules: list[Rule], taken: Taken, now: float) -> Problem:
    """Explain a refusal by the limit that takes longest to free up again."""
    waits = [
        (use.oldest + rule.seconds, rule)
        for rule, use in zip(rules, taken.usage, strict=True)
        if use.used >= rule.most and use.oldest is not None
    ]
    others = [wait for wait in waits if wait[1].key != PLACE]
    if not others:
        # Checks usually take a second or two, so the end of the lease would be far too late.
        # It also covers a limit that became free between the decision and the count.
        return Problem(Code.BUSY, "Helix is busy with other checks. Try again shortly.", now + 10)
    at, rule = max(others, key=lambda wait: wait[0])
    if rule.key == EVERYONE:
        return Problem(
            Code.DAILY_LIMIT,
            f"Helix makes at most {EVERYONE_PER_DAY} checks a day for everyone together, "
            "and they are used up.",
            at,
        )
    if rule.key.startswith("visitor:"):
        span = "24 hours" if rule.seconds == DAY else "10 minutes"
        return Problem(
            Code.VISITOR_LIMIT,
            f"You have used your {rule.most} checks for {span}. "
            "People on the same network are counted together.",
            at,
        )
    return Problem(
        Code.SITE_LIMIT,
        "This site, or the server it is on, was checked many times in the last 10 minutes. "
        "Helix waits before it sends more requests there.",
        at,
    )


def as_time(seconds: float) -> str:
    return datetime.fromtimestamp(seconds, UTC).isoformat(timespec="seconds")
