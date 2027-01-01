from __future__ import annotations

import errno
import threading
from dataclasses import replace

import pytest

from helix_watcher.causes import CauseName
from helix_watcher.check import (
    RETRY_PAUSES,
    CheckResult,
    SiteResult,
    Status,
    check_sites,
    run_check,
)
from helix_watcher.config import MAX_CHECKS, Check, Config, Host, Site
from helix_watcher.probe import ErrorKind, Observation, ProbeError, Step
from helix_watcher.report import issue_body
from tests.conftest import GOOD, NOW, TIMEOUT, Pauses, Script, network, no_response, response

BAD = response("plain_503")
NO_ANSWER = no_response(TIMEOUT)
CHECK = Check("home", "https://a.example/", 30)


def run(
    *answers: Observation, works: bool = True, had_incident: bool = False
) -> tuple[CheckResult, Pauses]:
    pauses = Pauses()
    result = run_check(
        CHECK,
        Host.RENDER,
        network(works),
        had_incident=had_incident,
        ask=Script({"home": list(answers)}),
        sleep=pauses,
    )
    return result, pauses


def test_one_good_answer_is_enough() -> None:
    result, pauses = run(GOOD)
    assert (result.status, len(result.tries), pauses.taken) == (Status.OK, 1, [])


def test_a_failure_counts_only_when_it_repeats() -> None:
    result, pauses = run(BAD)
    assert result.status is Status.FAILING
    assert (len(result.tries), result.failed_tries) == (3, 3)
    assert pauses.taken == list(RETRY_PAUSES[Host.RENDER])
    assert result.cause is not None
    assert result.cause.name is CauseName.UNKNOWN


@pytest.mark.parametrize("answers", [(BAD, GOOD), (NO_ANSWER, BAD, GOOD)])
def test_a_hiccup_is_not_an_outage(answers: tuple[Observation, ...]) -> None:
    result, _ = run(*answers)
    assert result.status is Status.OK
    assert "failed at first" in (result.note or "")


def test_no_answer_with_a_working_network_is_an_outage() -> None:
    result, _ = run(NO_ANSWER)
    assert result.status is Status.FAILING


def test_no_answer_without_a_network_is_not_an_outage() -> None:
    result, _ = run(NO_ANSWER, works=False)
    assert result.status is Status.NOT_CHECKED
    assert "own network" in (result.note or "")


def test_an_error_answer_proves_the_network_worked() -> None:
    result, _ = run(BAD, works=False)
    assert result.status is Status.FAILING


def test_a_response_cut_off_by_network_trouble_is_not_an_outage() -> None:
    result, _ = run(replace(BAD, error=TIMEOUT), works=False)
    assert result.status is Status.NOT_CHECKED


def test_one_proven_failure_among_network_trouble_is_not_enough() -> None:
    result, _ = run(BAD, NO_ANSWER, works=False)
    assert result.status is Status.NOT_CHECKED


def test_a_firewall_challenge_is_not_an_outage() -> None:
    challenge = replace(BAD, headers={"cf-mitigated": "challenge"})
    result, pauses = run(challenge)
    assert result.status is Status.NOT_CHECKED
    assert pauses.taken == []
    assert "firewall" in (result.note or "")


def test_a_page_that_cannot_be_read_is_neither_an_outage_nor_a_repair() -> None:
    unsure = replace(GOOD, unsure="the page is compressed with br")
    for had_incident in (False, True):
        result, pauses = run(unsure, had_incident=had_incident)
        assert result.status is Status.NOT_CHECKED
        assert result.note == unsure.unsure
        assert not result.watcher_failed
        assert pauses.taken == []


def test_a_repair_needs_two_good_answers_in_a_row() -> None:
    assert len(run(GOOD, had_incident=True)[0].tries) == 2
    assert run(BAD, GOOD, GOOD, had_incident=True)[0].status is Status.OK
    flapping, _ = run(GOOD, BAD, GOOD, had_incident=True)
    assert flapping.status is Status.FAILING
    result = SiteResult(site("A", "home"), (flapping,))
    assert "Note: passes on some tries" in issue_body(result, NOW, NOW)


def test_a_repair_is_not_judged_without_a_network() -> None:
    result, _ = run(GOOD, NO_ANSWER, GOOD, had_incident=True, works=False)
    assert result.status is Status.NOT_CHECKED


def site(name: str, *checks: str) -> Site:
    return Site(name, Host.GENERIC, tuple(Check(c, "https://a.example/", 30) for c in checks))


def test_one_sites_trouble_does_not_touch_the_others() -> None:
    config = Config((site("Broken", "crash"), site("Down", "bad", "good"), site("Up", "good")))
    answers = Script({"bad": [BAD], "good": [GOOD]})

    def ask(check: Check) -> Observation:
        if check.name == "crash":
            raise RuntimeError("bug in the watcher")
        return answers(check)

    results = check_sites(config, ask=ask, control=network(True), sleep=Pauses())
    assert [(r.site.name, r.status) for r in results] == [
        ("Broken", Status.NOT_CHECKED),
        ("Down", Status.FAILING),
        ("Up", Status.OK),
    ]
    assert "RuntimeError" in (results[0].checks[0].note or "")
    assert [c.check.name for c in results[1].failing] == ["bad"]


def test_only_sites_with_an_incident_are_asked_twice() -> None:
    ask = Script({"one": [GOOD], "two": [GOOD]})
    config = Config((site("A", "one"), site("B", "two")))
    check_sites(config, {"B"}, ask=ask, control=network(True), sleep=Pauses())
    assert sorted(ask.asked) == ["one", "two", "two"]


def test_a_named_cause_leads_over_an_unknown_one() -> None:
    config = Config((site("A", "unknown", "paused"),))
    ask = Script({"unknown": [BAD], "paused": [response("vercel_deployment_paused")]})
    (result,) = check_sites(config, ask=ask, control=network(True), sleep=Pauses())
    assert result.main_cause is not None
    assert result.main_cause.name is CauseName.HOST_PAUSED


def test_a_rate_limit_is_not_an_outage() -> None:
    """Runners share their addresses, so a limit that the watcher hits says little of visitors."""
    limited = replace(BAD, status=429, headers={})
    result, _ = run(limited)
    assert result.status is Status.NOT_CHECKED
    assert "429" in (result.note or "")
    # With proof of a real failure in between, it is one.
    assert run(BAD, limited, BAD)[0].status is Status.FAILING
    # A host that says why it answers 429 is still believed.
    sleeping = {"x-render-routing": "hibernate-rate-limited"}
    assert run(replace(limited, headers=sleeping))[0].status is Status.FAILING


def test_an_address_the_runner_has_no_route_to_is_not_an_outage() -> None:
    """A site with only an IPv6 address works for visitors but not from GitHub's runners."""
    error = ProbeError(ErrorKind.CONNECTION, Step.CONNECT, "no route", errno.ENETUNREACH)
    result, _ = run(no_response(error))
    assert result.status is Status.NOT_CHECKED
    assert "IPv6" in (result.note or "")


def test_every_check_runs_at_once() -> None:
    """A second round of slow checks would outlast the 20 minutes in the example workflow."""
    together = threading.Barrier(MAX_CHECKS, timeout=10)

    def ask(check: Check) -> Observation:
        together.wait()
        return GOOD

    config = Config((site("A", *(str(n) for n in range(MAX_CHECKS))),))
    (result,) = check_sites(config, ask=ask, control=network(True), sleep=Pauses())
    assert result.status is Status.OK
