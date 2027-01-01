from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path

import pytest

from helix_watcher.check import Control
from helix_watcher.config import Check
from helix_watcher.incidents import Incident, Memory
from helix_watcher.probe import ErrorKind, Observation, ProbeError, Step
from helix_watcher.redact import keep_headers, redact

FIXTURES = Path(__file__).parent / "fixtures"
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=UTC)

DNS_ERROR = ProbeError(ErrorKind.DNS, Step.DNS, "the name x.example could not be found", 8)
TIMEOUT = ProbeError(ErrorKind.TIMEOUT, Step.RESPONSE, "no answer within 30 s")


def response(name: str) -> Observation:
    """A response from tests/fixtures, as the probe would have handed it over."""
    data = json.loads((FIXTURES / f"{name}.json").read_text())
    return Observation(
        url=data["url"],
        method="GET",
        started_at=NOW,
        seconds=0.3,
        final_url=data["url"],
        status=data["status"],
        headers=keep_headers(data["headers"]),
        body=redact(data["body"]),
        mismatches=(f"status {data['status']} or its content is not as expected",),
    )


GOOD = replace(response("canary_healthy"), mismatches=())


def no_response(error: ProbeError) -> Observation:
    return replace(GOOD, status=None, headers={}, body="", error=error)


class Script:
    """Stands in for the probe: hands out prepared observations, by check name, in order."""

    def __init__(self, answers: dict[str, list[Observation]]) -> None:
        self.answers = answers
        self.asked: list[str] = []

    def __call__(self, check: Check) -> Observation:
        self.asked.append(check.name)
        answers = self.answers[check.name]
        return answers.pop(0) if len(answers) > 1 else answers[0]


class Pauses:
    """A sleep that only notes how long it was asked to sleep."""

    def __init__(self) -> None:
        self.taken: list[float] = []

    def __call__(self, seconds: float) -> None:
        self.taken.append(seconds)


def network(works: bool) -> Control:
    seen = GOOD if works else no_response(DNS_ERROR)
    return Control(("https://control.example/",), ask=lambda check: seen)


@dataclass
class FakeTracker:
    """Keeps issues in memory and logs every write."""

    issues: dict[int, dict[str, str]] = field(default_factory=dict)
    comments: list[tuple[int, str]] = field(default_factory=list)
    writes: list[str] = field(default_factory=list)

    def open_incidents(self) -> list[Incident]:
        found = []
        for number, issue in self.issues.items():
            memory = Memory.from_text(issue["body"])
            if issue["state"] == "open" and memory:
                found.append(Incident(number, memory))
        return found

    def open(self, title: str, body: str) -> str:
        number = len(self.issues) + 1
        self.issues[number] = {"title": title, "body": body, "state": "open"}
        self.writes.append(f"open {number}")
        return f"#{number}"

    def update(self, number: int, title: str, body: str) -> None:
        self.issues[number].update(title=title, body=body)
        self.writes.append(f"update {number}")

    def comment(self, number: int, text: str) -> None:
        self.comments.append((number, text))
        self.writes.append(f"comment {number}")

    def close(self, number: int) -> None:
        self.issues[number]["state"] = "closed"
        self.writes.append(f"close {number}")


@pytest.fixture
def tracker() -> FakeTracker:
    return FakeTracker()
