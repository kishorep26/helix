"""The life of an incident: opened once, kept up to date, closed when the site works again.

The only memory between runs is the issue itself. A hidden line in its description holds which
site it is about, when the failure was first seen, and which causes were already announced.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from helix_watcher import report
from helix_watcher.check import SiteResult, Status

LABEL = "helix:incident"

#: On a line of its own. The last one counts: everything Helix quotes stands above it.
_MEMORY = re.compile(r"^<!-- helix-incident (\{.*\}) -->\s*$", re.M)
#: Only a safety limit: a site has far fewer different ways to fail.
MAX_ANNOUNCED = 20


@dataclass(frozen=True)
class Memory:
    site: str
    since: datetime
    announced: tuple[str, ...] = ()

    def to_line(self) -> str:
        data = {"site": self.site, "since": self.since.isoformat(), "announced": self.announced}
        # Written so that no site name can end the HTML comment early.
        text = json.dumps(data).replace("<", "\\u003c").replace(">", "\\u003e")
        return f"<!-- helix-incident {text} -->"

    @classmethod
    def from_text(cls, text: str) -> Memory | None:
        lines = _MEMORY.findall(text)
        if not lines:
            return None
        try:
            data = json.loads(lines[-1])
            since = datetime.fromisoformat(data["since"])
            announced = tuple(str(a) for a in data["announced"])
            site = str(data["site"])
        except (ValueError, KeyError, TypeError):
            return None
        return cls(site, since, announced) if since.tzinfo is not None else None


@dataclass(frozen=True)
class Incident:
    """An open issue that belongs to the watcher."""

    number: int
    memory: Memory


class TrackerError(Exception):
    """The incident could not be read or written. The message says what to do about it."""


class Tracker(Protocol):
    """Where incidents are kept. GitHub Issues in production, a list in the tests."""

    def open_incidents(self) -> list[Incident]: ...
    def open(self, title: str, body: str) -> str:
        """Open an incident and return how to refer to it."""
        ...

    def update(self, number: int, title: str, body: str) -> None: ...
    def comment(self, number: int, text: str) -> None: ...
    def close(self, number: int) -> None: ...


class DryRunTracker:
    """Shows each write instead of making it. Reads go through, when there is anywhere to read."""

    def __init__(self, show: Callable[[str], None], inner: Tracker | None = None) -> None:
        self._show = show
        self._inner = inner

    def open_incidents(self) -> list[Incident]:
        return self._inner.open_incidents() if self._inner else []

    def open(self, title: str, body: str) -> str:
        self._show(f"Would open an issue labelled {LABEL}:\n\n# {title}\n\n{body}")
        return "(dry run)"

    def update(self, number: int, title: str, body: str) -> None:
        self._show(f"Would update issue #{number}:\n\n# {title}\n\n{body}")

    def comment(self, number: int, text: str) -> None:
        self._show(f"Would comment on issue #{number}:\n\n{text}")

    def close(self, number: int) -> None:
        self._show(f"Would close issue #{number}")


def record(
    result: SiteResult, incidents: Sequence[Incident], tracker: Tracker, now: datetime
) -> str | None:
    """Bring a site's incident in line with its result. Returns what was done, if anything."""
    mine = sorted(
        (i for i in incidents if i.memory.site == result.site.name), key=lambda i: i.number
    )
    if result.status is Status.FAILING:
        return _keep(result, mine[0], tracker, now) if mine else _open(result, tracker, now)
    if result.status is Status.OK and mine:
        for incident in mine:
            # Closed first: if GitHub refuses that, the next run must not comment once more.
            tracker.close(incident.number)
            tracker.comment(incident.number, report.recovery_comment(incident.memory.since, now))
        return "closed " + ", ".join(f"#{i.number}" for i in mine)
    return None  # healthy, or not checked: then an open incident stays as it is


def _open(result: SiteResult, tracker: Tracker, now: datetime) -> str:
    started = [seen.started_at for check in result.failing for seen in check.tries if not seen.ok]
    memory = Memory(result.site.name, min(started, default=now), (_kind_of_failure(result),))
    reference = tracker.open(report.issue_title(result), _body(result, memory, now))
    return f"opened {reference}"


def _keep(result: SiteResult, incident: Incident, tracker: Tracker, now: datetime) -> str:
    """Refresh the description, which is silent, and comment only on something new.

    A comment reaches the owner's phone, so each kind of failure is announced once, also when
    the site goes back and forth between two of them.
    """
    kind = _kind_of_failure(result)
    memory = incident.memory
    is_new = kind not in memory.announced
    if is_new:
        announced = (*memory.announced, kind)[-MAX_ANNOUNCED:]
        memory = Memory(memory.site, memory.since, announced)
    # Before the comment, so that one is never repeated because its memory could not be saved.
    tracker.update(incident.number, report.issue_title(result), _body(result, memory, now))
    if is_new:
        tracker.comment(incident.number, report.change_comment(result))
    return f"updated #{incident.number}" + (" (new cause)" if is_new else "")


def _body(result: SiteResult, memory: Memory, now: datetime) -> str:
    return f"{report.issue_body(result, memory.since, now)}\n\n{memory.to_line()}"


def _kind_of_failure(result: SiteResult) -> str:
    cause = result.main_cause
    return cause.name.value if cause else "unknown"
