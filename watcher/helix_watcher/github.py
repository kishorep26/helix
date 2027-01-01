"""Incidents as GitHub issues, through the REST API and the standard library."""

from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from datetime import datetime
from typing import Any

from helix_watcher import __version__
from helix_watcher.config import REPOSITORY
from helix_watcher.incidents import LABEL, Incident, Memory, TrackerError
from helix_watcher.report import TITLE_MIDDLE

API_URL = "https://api.github.com"
TIMEOUT_SECONDS = 20.0
PAGE_SIZE = 100
MAX_PAGES = 10
TRIES = 3


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """urllib would send the token along to wherever a redirect points."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _memory_from_title(item: dict[str, Any]) -> Memory | None:
    """What can be recovered when the owner edited the hidden line away.

    Only for an issue opened by a bot, so that a person's own issue is never overwritten.
    """
    site, found, _ = str(item.get("title")).partition(TITLE_MIDDLE)
    if not found or (item.get("user") or {}).get("type") != "Bot":
        return None
    return Memory(site, datetime.fromisoformat(item["created_at"]))


class GitHubIssues:
    def __init__(
        self,
        repository: str,
        token: str,
        api_url: str = API_URL,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if not REPOSITORY.fullmatch(repository):
            raise TrackerError(f"the repository must look like owner/name (got {repository!r})")
        self._base = f"{api_url.rstrip('/')}/repos/{repository}"
        self._token = token
        self._sleep = sleep
        self._opener = urllib.request.build_opener(_NoRedirect)
        self._label_ready = False

    def open_incidents(self) -> list[Incident]:
        incidents = []
        for page in range(1, MAX_PAGES + 1):
            query = (
                f"?state=open&labels={LABEL.replace(':', '%3A')}&per_page={PAGE_SIZE}&page={page}"
            )
            items = self._call("GET", f"/issues{query}")
            if not isinstance(items, list):
                raise TrackerError("GitHub sent an answer Helix does not understand")
            for item in items:
                memory = Memory.from_text(item.get("body") or "") or _memory_from_title(item)
                if memory is not None and "pull_request" not in item:
                    incidents.append(Incident(int(item["number"]), memory))
            if len(items) < PAGE_SIZE:
                break
        return incidents

    def open(self, title: str, body: str) -> str:
        self._make_label()
        created = self._call("POST", "/issues", {"title": title, "body": body, "labels": [LABEL]})
        return f"#{created['number']}"

    def update(self, number: int, title: str, body: str) -> None:
        self._call("PATCH", f"/issues/{number}", {"title": title, "body": body})

    def comment(self, number: int, text: str) -> None:
        self._call("POST", f"/issues/{number}/comments", {"body": text})

    def close(self, number: int) -> None:
        self._call("PATCH", f"/issues/{number}", {"state": "closed", "state_reason": "completed"})

    def _make_label(self) -> None:
        if self._label_ready:
            return
        label = {"name": LABEL, "color": "b60205", "description": "A site watched by Helix is down"}
        self._call("POST", "/labels", label, accept=(422,))  # 422: it already exists
        self._label_ready = True

    def _call(
        self, method: str, path: str, data: object = None, accept: tuple[int, ...] = ()
    ) -> Any:
        """Call the API. Reads and updates are tried again on trouble at GitHub.

        A POST is not: when its answer is lost it may still have worked, and a second try would
        make a duplicate. The next run picks up whatever is missing.
        """
        tries = 1 if method == "POST" else TRIES
        for number in range(1, tries + 1):
            try:
                return self._send(method, path, data)
            except urllib.error.HTTPError as exc:
                with exc:
                    if exc.code in accept:
                        return None
                    if exc.code < 500 or number == tries:
                        raise TrackerError(self._explain(method, exc)) from None
            except (OSError, http.client.HTTPException, ValueError) as exc:
                if number == tries:
                    reason = type(exc).__name__
                    raise TrackerError(f"GitHub could not be reached ({reason})") from None
            self._sleep(2.0**number)
        raise AssertionError("unreachable")

    def _send(self, method: str, path: str, data: object) -> Any:
        request = urllib.request.Request(
            self._base + path,
            method=method,
            data=None if data is None else json.dumps(data).encode(),
            headers={
                "Authorization": f"Bearer {self._token}",
                "Accept": "application/vnd.github+json",
                "Content-Type": "application/json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": f"helix-watcher/{__version__}",
            },
        )
        with self._opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return json.loads(response.read())

    @staticmethod
    def _explain(method: str, exc: urllib.error.HTTPError) -> str:
        hints = {
            301: "the repository was renamed; use its new name",
            307: "the repository was renamed; use its new name",
            401: "the token is not valid",
            403: "the token may not do this, or GitHub's rate limit was reached; "
            "the workflow needs 'permissions: issues: write'",
            404: "the repository does not exist, or the token cannot see it",
            410: "issues are turned off; turn them on in the repository's settings",
        }
        hint = hints.get(exc.code, "try again later")
        return f"GitHub answered {exc.code} to {method} issues: {hint}"
