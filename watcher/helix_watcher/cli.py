"""The `helix` command."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

from helix_watcher import __version__, report
from helix_watcher.check import SiteResult, Status, check_sites
from helix_watcher.config import Config, ConfigError, load_config
from helix_watcher.github import API_URL, GitHubIssues
from helix_watcher.incidents import DryRunTracker, Incident, Tracker, TrackerError, record

EXIT_OK = 0
EXIT_FAILING = 1
EXIT_CONFIG = 2
EXIT_NOT_DONE = 3

_EXIT_CODES = """\
exit codes:
  0  every site works
  1  a site is failing (0 with --exit-zero)
  2  helix.yml, the command line or the GitHub settings are wrong
  3  a site could not be checked because it turned Helix away (0 with --exit-zero), or Helix
     could not do its job: no network, an error of its own, or an incident that could not be
     read or recorded
"""


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        config = load_config(Path(args.config))
    except ConfigError as exc:
        print(f"{args.config} needs fixing:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {report.one_line(problem)}", file=sys.stderr)
        return EXIT_CONFIG
    if args.command == "validate":
        checks = sum(len(site.checks) for site in config.sites)
        print(f"{args.config} is valid. Sites: {len(config.sites)}, checks: {checks}.")
        return EXIT_OK
    try:
        tracker = _tracker(dry_run=args.dry_run)
    except TrackerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_CONFIG
    return _check(config, tracker, exit_zero=args.exit_zero)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="helix", description="Notices when your live sites break and says why."
    )
    parser.add_argument("--version", action="version", version=f"helix {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    file_option = argparse.ArgumentParser(add_help=False)
    file_option.add_argument(
        "--config", default="helix.yml", help="the settings file (default: %(default)s)"
    )
    check = commands.add_parser(
        "check",
        parents=[file_option],
        help="check every site and record incidents as GitHub issues",
        epilog=_EXIT_CODES,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    check.add_argument(
        "--dry-run", action="store_true", help="show what would be posted, and post nothing"
    )
    check.add_argument(
        "--exit-zero",
        action="store_true",
        help="exit with 0 unless Helix itself could not do its job; for scheduled runs",
    )
    commands.add_parser("validate", parents=[file_option], help="only check the settings file")
    return parser


def _tracker(*, dry_run: bool) -> Tracker:
    repository = os.environ.get("GITHUB_REPOSITORY", "")
    token = os.environ.get("GITHUB_TOKEN", "")
    issues = None
    if repository and token:
        issues = GitHubIssues(repository, token, os.environ.get("GITHUB_API_URL") or API_URL)
    if dry_run:
        return DryRunTracker(_show_indented, issues)
    if issues is None:
        raise TrackerError(
            "GITHUB_REPOSITORY and GITHUB_TOKEN must be set to record incidents. "
            "To try Helix without them, add --dry-run."
        )
    return issues


def _check(config: Config, tracker: Tracker, *, exit_zero: bool) -> int:
    helix_failed = False
    incidents: list[Incident] | None = None
    try:
        incidents = tracker.open_incidents()
    except TrackerError as exc:
        # Still worth checking: the table below is then the only place an outage shows up.
        helix_failed = True
        _warn(f"open incidents could not be read, so none will be changed: {exc}")

    results = check_sites(config, {i.memory.site for i in incidents or ()})
    rows = report.table(results)
    print(report.text_table(rows))
    actions = []
    for result in results:
        for check in result.checks:
            if check.status is Status.NOT_CHECKED:
                helix_failed = helix_failed or check.watcher_failed
                _warn(f"{result.site.name}, {check.check.name}: could not check: {check.note}")
        if incidents is None:
            continue
        try:
            action = record(result, incidents, tracker, datetime.now(UTC))
        except Exception as exc:  # one site's trouble must not stop the others
            helix_failed = True
            ours = isinstance(exc, TrackerError)
            reason = exc if ours else f"the watcher itself failed ({type(exc).__name__})"
            _warn(f"{result.site.name}: the incident could not be recorded: {reason}")
        else:
            if action:
                actions.append(f"{result.site.name}: {action}")
    known = {site.name for site in config.sites}
    for incident in incidents or ():
        if incident.memory.site not in known:
            _warn(
                f"issue #{incident.number} is about '{incident.memory.site}', which is not in "
                "helix.yml any more; close it by hand"
            )
    for action in actions:
        print(report.one_line(action))
    _write_summary(report.markdown_table(rows))
    return _exit_code(results, helix_failed=helix_failed, exit_zero=exit_zero)


def _exit_code(results: list[SiteResult], *, helix_failed: bool, exit_zero: bool) -> int:
    if helix_failed:
        return EXIT_NOT_DONE
    if exit_zero:
        return EXIT_OK
    if any(c.status is Status.NOT_CHECKED for r in results for c in r.checks):
        return EXIT_NOT_DONE
    return EXIT_FAILING if any(r.failing for r in results) else EXIT_OK


def _show_indented(text: str) -> None:
    print()
    for line in text.splitlines():
        print(f"    | {report.printable(line)}".rstrip())


def _warn(message: str) -> None:
    """Shown on the run's page too, when this runs inside GitHub Actions."""
    line = report.one_line(message)
    if os.environ.get("GITHUB_ACTIONS") == "true":
        # Actions reads %0A in the text of a command as a line break.
        print("::warning::" + line.replace("%", "%25"))
    else:
        print(f"warning: {line}")


def _write_summary(markdown: str) -> None:
    """Show the table on the workflow run's page."""
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"## Helix\n\n{markdown}\n")
