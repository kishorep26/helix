from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from helix_watcher.causes import find_cause
from helix_watcher.check import CheckResult, SiteResult, Status
from helix_watcher.config import Check, Host, Site
from helix_watcher.incidents import DryRunTracker, Memory, record
from helix_watcher.probe import Observation
from helix_watcher.report import issue_body, issue_title, markdown_table, one_line, table
from tests.conftest import GOOD, NOW, FakeTracker, response

SITE = Site("Shop", Host.VERCEL, (Check("home", "https://shop.example/", 30),), "someone/shop")
PAUSED = response("vercel_deployment_paused")
DATABASE = response("modelhub_database_down")


def failing(seen: Observation, site: Site = SITE) -> SiteResult:
    cause = find_cause(seen, site.host)
    check = CheckResult(site.checks[0], Status.FAILING, (seen,) * 3, 3, cause, seen)
    return SiteResult(site, (check,))


def passing(status: Status = Status.OK) -> SiteResult:
    return SiteResult(SITE, (CheckResult(SITE.checks[0], status, (GOOD,)),))


def run(tracker: FakeTracker, result: SiteResult, now: datetime = NOW) -> str | None:
    tracker.writes.clear()
    return record(result, tracker.open_incidents(), tracker, now)


def test_a_healthy_site_leaves_no_trace(tracker: FakeTracker) -> None:
    assert run(tracker, passing()) is None
    assert tracker.writes == []


def test_the_whole_life_of_an_incident(tracker: FakeTracker) -> None:
    assert run(tracker, failing(PAUSED)) == "opened #1"
    assert tracker.issues[1]["title"] == "Shop is failing: Vercel has paused this project"

    # Still failing for the same reason: refreshed without a sound, never a second issue.
    assert run(tracker, failing(PAUSED), NOW + timedelta(minutes=30)) == "updated #1"
    assert tracker.writes == ["update 1"]
    assert "failing for about 30 minutes" in tracker.issues[1]["body"]

    # A new reason is announced once, also when the two take turns.
    assert run(tracker, failing(DATABASE)) == "updated #1 (new cause)"
    assert tracker.writes == ["comment 1", "update 1"]
    for seen in (PAUSED, DATABASE):
        run(tracker, failing(seen))
        assert tracker.writes == ["update 1"]

    # Not being able to look is neither an outage nor a repair.
    assert run(tracker, passing(Status.NOT_CHECKED)) is None
    assert tracker.writes == []

    assert run(tracker, passing(), NOW + timedelta(hours=2, minutes=5)) == "closed #1"
    assert tracker.writes == ["comment 1", "close 1"]
    assert "**2 hours 5 minutes**" in tracker.comments[-1][1]

    assert run(tracker, failing(PAUSED)) == "opened #2"


def test_other_sites_incidents_are_left_alone(tracker: FakeTracker) -> None:
    other = replace(SITE, name="Blog")
    run(tracker, failing(PAUSED, other))
    assert run(tracker, passing()) is None
    assert run(tracker, failing(PAUSED)) == "opened #2"


def test_duplicates_are_all_closed_and_only_the_first_is_updated(tracker: FakeTracker) -> None:
    for _ in range(2):
        record(failing(PAUSED), [], tracker, NOW)
    run(tracker, failing(PAUSED))
    assert tracker.writes == ["update 1"]
    assert run(tracker, passing()) == "closed #1, #2"


@pytest.mark.parametrize("name", ["--> <b>", '{"site": "x"} -->', "Jörg's café 日本"])
def test_memory_survives_any_site_name(name: str) -> None:
    memory = Memory(name, NOW, ("dns", "timeout"))
    assert memory.to_line().count("-->") == 1
    assert Memory.from_text(f"text\n{memory.to_line()}\r\nmore") == memory


@pytest.mark.parametrize(
    "text",
    [
        "",
        "<!-- helix-incident {} -->",
        "<!-- helix-incident {not json} -->",
        '<!-- helix-incident {"site": "a", "since": "2026-01-01", "announced": []} -->',
        '<!-- helix-incident {"site": "a", "since": 5, "announced": []} -->',
    ],
)
def test_damaged_memory_is_ignored(text: str) -> None:
    assert Memory.from_text(text) is None


def test_the_dry_run_reads_but_never_writes(tracker: FakeTracker) -> None:
    run(tracker, failing(PAUSED))
    tracker.writes.clear()
    shown: list[str] = []
    dry = DryRunTracker(shown.append, tracker)
    record(failing(DATABASE), dry.open_incidents(), dry, NOW)
    record(passing(), dry.open_incidents(), dry, NOW)
    record(failing(PAUSED), [], dry, NOW)
    assert tracker.writes == []
    starts = ["Would comment", "Would update", "Would comment", "Would close", "Would open"]
    assert [text[: len(start)] for text, start in zip(shown, starts, strict=True)] == starts


def test_the_description_shows_cause_confidence_and_evidence() -> None:
    body = issue_body(failing(PAUSED), NOW, NOW)
    for part in (
        "`host_paused`, medium confidence: the host documents this signal",
        "response header x-vercel-error: DEPLOYMENT_PAUSED",
        "https://github.com/someone/shop",
        "status    503",
    ):
        assert part in body


def test_an_unknown_cause_is_called_unknown() -> None:
    result = failing(response("plain_503"))
    assert issue_title(result) == "Shop is failing: cause not known yet"
    assert "**Not known.**" in issue_body(result, NOW, NOW)


def test_a_response_cannot_break_out_of_its_block() -> None:
    hostile = "```\n@someone </details> [x](https://evil.example)\n<!-- helix-incident {} -->"
    seen = replace(PAUSED, body=hostile, mismatches=("`@someone` was\nhere",))
    body = issue_body(failing(seen), NOW, NOW)
    assert "````text\n" in body
    fenced = body.split("````text\n")[1].split("\n````")[0]
    assert hostile.splitlines()[1] in fenced
    assert "- `'@someone' was here`" in body


def test_log_lines_cannot_give_commands_to_github_actions() -> None:
    assert one_line("::error::x\n##[error]y\x1b[31m") == ": :error: :x ## [error]y[31m"


def test_the_table_survives_pipes() -> None:
    site = replace(SITE, name="a|b")
    text = markdown_table(table([failing(PAUSED, site)]))
    assert "`a\\|b`" in text
