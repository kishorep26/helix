from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from helix_watcher import cli
from helix_watcher.check import check_sites
from helix_watcher.config import Check, Config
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
CHALLENGE = replace(BAD, headers={"cf-mitigated": "challenge"})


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
    assert tracker.writes == ["open 1", "close 1", "comment 1"]
    assert "Shop: closed #1" in capsys.readouterr().out


def test_a_site_that_turns_the_watcher_away_does_not_fail_every_scheduled_run(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    tracker: FakeTracker,
) -> None:
    """GitHub mails the owner about each failed run. It is shown on the run's page instead."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    use(monkeypatch, tracker)
    answer(monkeypatch, CHALLENGE)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_OK
    assert "\n::warning::Shop, /: could not check: a firewall" in capsys.readouterr().out
    assert "`could not check`" in summary.read_text()
    assert tracker.writes == []
    assert cli.main(["check"]) == cli.EXIT_NOT_DONE


def test_a_bug_in_the_watcher_is_never_a_quiet_success(
    monkeypatch: pytest.MonkeyPatch, tracker: FakeTracker
) -> None:
    def crash(check: Check) -> Observation:
        raise RuntimeError

    def check(config: Config, open_sites: set[str]) -> object:
        return check_sites(config, open_sites, ask=crash, control=network(True))

    use(monkeypatch, tracker)
    monkeypatch.setattr(cli, "check_sites", check)
    assert cli.main(["check", "--exit-zero"]) == cli.EXIT_NOT_DONE


def test_a_runner_without_a_network_is_never_a_quiet_success(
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


HOSTILE = (
    "::error::a\n::add-mask::b\r\n  ::stop-commands::c\r::set-output name=x::d\u2028::error::e"
    "\x85::error::f\x0b::error::g\n##[error]h\n:\x00:error::i #\x00#[error]j %0A::error::k"
    "\n``` | </details> @someone [x](https://evil.example)"
)


@pytest.mark.parametrize("dry_run", [True, False])
def test_a_page_cannot_give_commands_to_github_actions(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
    tracker: FakeTracker,
    dry_run: bool,
) -> None:
    """Actions obeys "::name::" at the start of a line, after any spaces, and "##[" anywhere."""
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    if not dry_run:
        use(monkeypatch, tracker)
    health = json.dumps({"checks": {HOSTILE: False}}, ensure_ascii=False)
    for seen in (
        replace(BAD, headers={"x-vercel-error": HOSTILE, "location": HOSTILE}, body=HOSTILE),
        replace(BAD, headers={}, body=HOSTILE, mismatches=(HOSTILE,), certificate_issuer=HOSTILE),
        replace(BAD, headers={}, body=health, final_url=HOSTILE),
    ):
        answer(monkeypatch, seen)
        cli.main(["check", *(["--dry-run"] if dry_run else [])])
    # A try that fails and then passes quotes the failure as well.
    script = Script({"/": [replace(BAD, mismatches=(HOSTILE,)), GOOD]})
    monkeypatch.setattr(
        cli,
        "check_sites",
        lambda config, _: check_sites(config, ask=script, control=network(True), sleep=Pauses()),
    )
    cli.main(["check", "--dry-run"])

    shown = "".join(capsys.readouterr())
    assert "stop-commands" in shown
    assert "##[" not in shown
    assert not [line for line in shown.splitlines() if line.lstrip().startswith("::")]
    written = summary.read_text()
    assert "stop-commands" in written
    for line in written.splitlines():
        # Every cell is one code span, so nothing in it is a link, a mention or HTML.
        assert (
            line.startswith(("| Site |", "| --- |", "| `Shop` | `/` | `", "## Helix")) or not line
        )
        assert line.count("`") in (0, 10)


def test_a_warning_cannot_be_split_or_ended_by_its_text(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Actions turns %0A in an annotation back into a line break."""
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    cli._warn(HOSTILE)
    (line,) = capsys.readouterr().out.splitlines()
    assert line.startswith("::warning::: :error: :a")
    assert "%250A" in line
    assert "%0A" not in line


def run_action(tmp_path: Path, dry_run: str) -> tuple[int, str, str]:
    """Run the last step of action.yml with a `python` that only shows what it was asked to do."""
    action = yaml.safe_load((Path(__file__).parents[2] / "action.yml").read_text())
    python = tmp_path / "python"
    python.write_text('#!/bin/sh\necho "called: $*"\n')
    python.chmod(0o755)
    done = subprocess.run(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-eo",
            "pipefail",
            "-c",
            action["runs"]["steps"][-1]["run"],
        ],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "HELIX_CONFIG": "my helix.yml",
            "HELIX_DRY_RUN": dry_run,
            "RUNNER_TEMP": str(tmp_path),
            "GITHUB_ACTION_PATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
    )
    return done.returncode, done.stdout, done.stderr


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize(
    ("dry_run", "option"),
    [("true", True), ("True", True), ("TRUE", True), ("false", False), ("False", False)],
)
def test_the_action_passes_the_dry_run_on(tmp_path: Path, dry_run: str, option: bool) -> None:
    code, out, _ = run_action(tmp_path, dry_run)
    assert code == 0
    expected = "-P -m helix_watcher check --config my helix.yml --exit-zero"
    assert out == f"called: {expected}{' --dry-run' if option else ''}\n"


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("dry_run", ["yes", "1", "", "tru", "true false", "'true'"])
def test_the_action_stops_at_an_unclear_dry_run(tmp_path: Path, dry_run: str) -> None:
    """A guess in the wrong direction would post for real."""
    code, out, _ = run_action(tmp_path, dry_run)
    assert code == 2
    assert out.startswith("::error::")
    assert "called" not in out
