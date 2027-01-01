"""The GitHub client against a small stand-in for GitHub's API on this machine."""

from __future__ import annotations

import http.server
import json
import threading
from collections.abc import Iterator
from typing import Any

import pytest

from helix_watcher.github import GitHubIssues
from helix_watcher.incidents import Memory, TrackerError
from tests.conftest import NOW, Pauses

BODY = f"text\n{Memory('Shop', NOW).to_line()}"


class Api(http.server.HTTPServer):
    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), ApiHandler)
        self.calls: list[tuple[str, str, Any]] = []
        self.tokens: set[str | None] = set()
        #: Prepared answers; when they run out, the call succeeds with an empty object.
        self.answers: list[tuple[int, Any]] = []


class ApiHandler(http.server.BaseHTTPRequestHandler):
    server: Api

    def _answer(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        data = json.loads(self.rfile.read(length)) if length else None
        self.server.calls.append((self.command, self.path, data))
        self.server.tokens.add(self.headers["Authorization"])
        status, answer = self.server.answers.pop(0) if self.server.answers else (200, {})
        self.send_response(status)
        if status in (301, 307):
            self.send_header("Location", "/stolen")
        self.end_headers()
        self.wfile.write(json.dumps(answer).encode())

    do_GET = do_POST = do_PATCH = _answer

    def log_message(self, format: str, *args: object) -> None:
        pass


@pytest.fixture
def api() -> Iterator[Api]:
    server = Api()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def issues(api: Api) -> GitHubIssues:
    url = f"http://127.0.0.1:{api.server_address[1]}"
    return GitHubIssues("someone/watch", "test-token", url, sleep=Pauses())


def test_open_incidents_reads_every_page_and_skips_what_is_not_ours(
    api: Api, issues: GitHubIssues
) -> None:
    full = [{"number": n, "body": BODY} for n in range(1, 101)]
    rest = [
        {"number": 101, "body": BODY},
        {"number": 102, "body": BODY, "pull_request": {}},
        {"number": 103, "body": None},
        {"number": 104, "body": "written by a person"},
    ]
    api.answers = [(200, full), (200, rest)]
    assert [i.number for i in issues.open_incidents()] == list(range(1, 102))
    assert api.calls[1][1].endswith("state=open&labels=helix%3Aincident&per_page=100&page=2")
    assert api.tokens == {"Bearer test-token"}


def test_opening_an_issue_makes_the_label_once(api: Api, issues: GitHubIssues) -> None:
    api.answers = [(422, {}), (201, {"number": 7}), (201, {"number": 8})]
    assert (issues.open("T", "B"), issues.open("T", "B")) == ("#7", "#8")
    assert [path for _, path, _ in api.calls] == [
        "/repos/someone/watch/labels",
        "/repos/someone/watch/issues",
        "/repos/someone/watch/issues",
    ]
    assert api.calls[1][2] == {"title": "T", "body": "B", "labels": ["helix:incident"]}


def test_update_comment_and_close(api: Api, issues: GitHubIssues) -> None:
    issues.update(7, "T", "B")
    issues.comment(7, "C")
    issues.close(7)
    assert api.calls == [
        ("PATCH", "/repos/someone/watch/issues/7", {"title": "T", "body": "B"}),
        ("POST", "/repos/someone/watch/issues/7/comments", {"body": "C"}),
        (
            "PATCH",
            "/repos/someone/watch/issues/7",
            {"state": "closed", "state_reason": "completed"},
        ),
    ]


def test_reads_are_tried_again_but_a_post_never_is(api: Api, issues: GitHubIssues) -> None:
    api.answers = [(502, {}), (502, {}), (200, [])]
    assert issues.open_incidents() == []
    api.calls.clear()
    api.answers = [(502, {})]
    with pytest.raises(TrackerError, match="502"):
        issues.comment(7, "C")
    assert len(api.calls) == 1


@pytest.mark.parametrize(
    ("status", "hint"),
    [(401, "token is not valid"), (403, "issues: write"), (404, "cannot see"), (410, "turned off")],
)
def test_errors_say_what_to_do(api: Api, issues: GitHubIssues, status: int, hint: str) -> None:
    api.answers = [(status, {})]
    with pytest.raises(TrackerError, match=hint) as caught:
        issues.open_incidents()
    assert "test-token" not in str(caught.value)


def test_the_token_does_not_follow_a_redirect(api: Api, issues: GitHubIssues) -> None:
    api.answers = [(301, {})]
    with pytest.raises(TrackerError, match="renamed"):
        issues.open_incidents()
    assert len(api.calls) == 1


def test_an_unreachable_api_is_a_clear_error() -> None:
    issues = GitHubIssues("someone/watch", "t", "http://127.0.0.1:1", sleep=Pauses())
    with pytest.raises(TrackerError, match="could not be reached"):
        issues.open_incidents()


@pytest.mark.parametrize("name", ["", "watch", "a/b/c", "a/b?x=1", "../x"])
def test_a_wrong_repository_name_is_refused(name: str) -> None:
    with pytest.raises(TrackerError, match="owner/name"):
        GitHubIssues(name, "t")


def test_a_managed_company_account_can_use_helix() -> None:
    GitHubIssues("someone_acme/my.status", "t")


def test_an_incident_survives_an_owner_who_edits_its_description(
    api: Api, issues: GitHubIssues
) -> None:
    """Otherwise the next run opens a second issue and nothing ever closes the first."""
    item = {
        "number": 7,
        "title": "Shop is failing: the certificate has expired",
        "body": "I am on it",
        "created_at": "2026-12-31T12:00:00Z",
        "user": {"type": "Bot"},
    }
    by_a_person = {**item, "number": 8, "user": {"type": "User"}}
    unrelated = {**item, "number": 9, "title": "Shop is slow"}
    api.answers = [(200, [item, by_a_person, unrelated])]
    (incident,) = issues.open_incidents()
    assert (incident.number, incident.memory) == (7, Memory("Shop", NOW))
