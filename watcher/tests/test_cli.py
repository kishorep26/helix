from __future__ import annotations

from pathlib import Path

import pytest

from helix_watcher import cli
from helix_watcher.check import check_sites
from helix_watcher.config import Config
from helix_watcher.incidents import TrackerError
from helix_watcher.probe import Observation
from tests.conftest import (
    DNS_ERROR,
    GOOD,
    FakeTracker,
    Pauses,
    Script,
    network,
    no_response,
    response,
)

BAD = response("vercel_page_missing")


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in ("GITHUB_TOKEN", "GITHUB_REPOSITORY", "GITHUB_STEP_SUMMARY", "GITHUB_ACTIONS"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "helix.yml").write_text("sites: [{name: Shop, checks: ['https://shop.example/']}]")


def answer(monkeypatch: pytest.MonkeyPatch, seen: Observation, works: bool = True) -> None:
    """Let the command run for real, except for the requests it would send."""

    def check(config: Config, open_sites: set[str]) -> object:
        return check_sites(
            config, open_sites, ask=Script({"/": [seen]}), control=network(works), sleep=Pauses()
        )

    monkeypatch.setattr(cli, "check_sites", check)


def use(monkeypatch: pytest.MonkeyPatch, tracker: FakeTracker) -> None:
    monkeypatch.setattr(cli, "_tracker", lambda dry_run: tracker)


def test_a_healthy_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer(monkeypatch, GOOD)
    assert cli.main(["check", "--dry-run"]) == cli.EXIT_OK
    assert "Would" not in capsys.readouterr().out


def test_a_failing_dry_run_shows_the_issue(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    answer(monkeypatch, BAD)
    assert cli.main(["check", "--dry-run"]) == cli.EXIT_FAILING
    out = capsys.readouterr().out
    assert "Would open an issue labelled helix:incident" in out
    assert "host_error (high)" in out
    assert cli.main(["check", "--dry-run", "--exit-zero"]) == cli.EXIT_OK


def test_incidents_open_and_close_over_two_runs(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tracker: FakeTracker
) -> None:
    use(monkeypatch, tracker)
    answer(monkeypatch, BAD)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_OK
    answer(monkeypatch, GOOD)
    assert cli.main(["check"]) == cli.EXIT_OK
    assert tracker.writes == ["open 1", "comment 1", "close 1"]
    assert "Shop: closed #1" in capsys.readouterr().out


def test_not_being_able_to_check_is_never_a_quiet_success(
    monkeypatch: pytest.MonkeyPatch, tracker: FakeTracker
) -> None:
    use(monkeypatch, tracker)
    answer(monkeypatch, no_response(DNS_ERROR), works=False)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_NOT_DONE
    assert tracker.writes == []


@pytest.mark.parametrize("broken", ["open_incidents", "open"])
def test_trouble_at_github_still_shows_the_table(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tracker: FakeTracker,
    broken: str,
) -> None:
    def fail(*args: object) -> None:
        raise TrackerError("GitHub is down")

    monkeypatch.setattr(tracker, broken, fail)
    use(monkeypatch, tracker)
    answer(monkeypatch, BAD)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_NOT_DONE
    out = capsys.readouterr().out
    assert "host_error" in out
    assert "GitHub is down" in out
    assert tracker.writes == []


def test_an_incident_of_a_removed_site_is_pointed_out(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tracker: FakeTracker
) -> None:
    use(monkeypatch, tracker)
    answer(monkeypatch, BAD)
    cli.main(["check"])
    Path("helix.yml").write_text("sites: [{name: New, checks: ['https://new.example/']}]")
    answer(monkeypatch, GOOD)
    assert cli.main(["check"]) == cli.EXIT_OK
    assert "issue #1 is about 'Shop'" in capsys.readouterr().out


def test_recording_needs_a_token(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["check"]) == cli.EXIT_CONFIG
    assert "--dry-run" in capsys.readouterr().err


def test_the_summary_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    answer(monkeypatch, BAD)
    cli.main(["check", "--dry-run"])
    assert "| `Shop` | `/` | `failing` |" in summary.read_text()


def test_validate(capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["validate"]) == cli.EXIT_OK
    assert "Sites: 1, checks: 1" in capsys.readouterr().out
    Path("helix.yml").write_text("sites: []")
    assert cli.main(["validate"]) == cli.EXIT_CONFIG
    assert "helix.yml needs fixing" in capsys.readouterr().err


def test_a_bug_while_recording_one_site_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tracker: FakeTracker
) -> None:
    Path("helix.yml").write_text(
        "sites: [{name: A, checks: ['https://a.example/']}, {name: B, checks: ['https://b.example/']}]"
    )
    real_open = tracker.open

    def open_issue(title: str, body: str) -> str:
        if title.startswith("A "):
            raise KeyError("number")
        return real_open(title, body)

    monkeypatch.setattr(tracker, "open", open_issue)
    use(monkeypatch, tracker)
    answer(monkeypatch, BAD)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_NOT_DONE
    assert [i["title"][:2] for i in tracker.issues.values()] == ["B "]
    assert "A: the incident could not be recorded" in capsys.readouterr().out
