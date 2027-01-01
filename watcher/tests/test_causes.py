from __future__ import annotations

import json
import socket
from dataclasses import replace

import pytest

from helix_watcher import causes
from helix_watcher.causes import Basis, CauseName, Confidence, bot_challenge, find_cause
from helix_watcher.config import Host
from helix_watcher.probe import ErrorKind, Observation, ProbeError, Step
from tests.conftest import DNS_ERROR, FIXTURES, GOOD, TIMEOUT, no_response, response

#: Each response, the one rule that must explain it, and how sure that rule may be.
EXPECTED = [
    ("vercel_deployment_paused", causes.host_paused, "host_paused", "medium"),
    ("vercel_deployment_disabled", causes.host_paused, "host_paused", "medium"),
    ("supabase_paused", causes.host_paused, "host_paused", "medium"),
    ("supabase_over_quota", causes.quota_exhausted, "quota_exhausted", "medium"),
    ("neon_quota_text", causes.quota_exhausted, "quota_exhausted", "low"),
    ("vercel_function_throttled", causes.quota_exhausted, "quota_exhausted", "medium"),
    ("render_suspended", causes.service_suspended, "service_suspended", "low"),
    ("render_sleeping", causes.service_sleeping, "service_sleeping", "low"),
    ("vercel_page_missing", causes.host_error, "host_error", "high"),
    ("vercel_no_deployment", causes.host_error, "host_error", "high"),
    ("vercel_function_invocation_failed", causes.host_error, "host_error", "medium"),
    ("vercel_function_invocation_timeout", causes.host_error, "host_error", "medium"),
    ("render_no_service", causes.host_error, "host_error", "high"),
    ("sentinel_database_down", causes.database_down, "database_down", "high"),
    ("modelhub_database_down", causes.database_down, "database_down", "high"),
    ("neon_no_compute", causes.database_down, "database_down", "medium"),
    ("docai_storage_down", causes.dependency_down, "dependency_down", "high"),
]
NO_SIGNAL = ["canary_healthy", "sentinel_healthy", "modelhub_healthy", "plain_503"]


@pytest.mark.parametrize(("name", "rule", "cause_name", "confidence"), EXPECTED)
def test_each_response_is_explained_by_exactly_its_rule(
    name: str, rule: causes.Rule, cause_name: str, confidence: str
) -> None:
    seen = response(name)
    assert [r for r in causes.RULES if r(seen, Host.GENERIC)] == [rule]
    cause = find_cause(seen, Host.GENERIC)
    assert (cause.name.value, cause.confidence.value) == (cause_name, confidence)
    assert cause.evidence


def test_a_signal_never_seen_live_is_not_presented_as_certain() -> None:
    for name, _, _, confidence in EXPECTED:
        how = json.loads((FIXTURES / f"{name}.json").read_text())["how"]
        allowed = {"documented": "medium", "reported": "low"}
        assert confidence == allowed.get(how, "high"), name


def test_every_fixture_is_used() -> None:
    assert {p.stem for p in FIXTURES.glob("*.json")} == {e[0] for e in EXPECTED} | set(NO_SIGNAL)


@pytest.mark.parametrize("name", NO_SIGNAL)
def test_responses_without_a_signal_stay_unknown(name: str) -> None:
    cause = find_cause(response(name), Host.VERCEL)
    assert (cause.name, cause.confidence) == (CauseName.UNKNOWN, Confidence.LOW)
    assert cause.evidence == response(name).problems


def test_dns_failure() -> None:
    clear = replace(DNS_ERROR, code=socket.EAI_NONAME)
    assert find_cause(no_response(clear), Host.GENERIC).confidence is Confidence.HIGH
    busy = replace(DNS_ERROR, code=socket.EAI_AGAIN)
    cause = find_cause(no_response(busy), Host.GENERIC)
    assert (cause.name, cause.confidence) == (CauseName.DNS, Confidence.MEDIUM)
    odd = replace(DNS_ERROR, code=None)
    assert find_cause(no_response(odd), Host.GENERIC).confidence is Confidence.MEDIUM


@pytest.mark.parametrize(
    ("code", "words", "confidence"),
    [
        # Codes 10, 18, 19 and 62 were seen on badssl.com's test hosts.
        (10, "expired", "high"),
        (18, "self-signed", "high"),
        (19, "untrusted", "high"),
        (62, "different name", "high"),
        (20, "not accepted", "medium"),
    ],
)
def test_certificate_failures(code: int, words: str, confidence: str) -> None:
    error = ProbeError(ErrorKind.CERTIFICATE, Step.TLS, "certificate refused", code)
    cause = find_cause(no_response(error), Host.GENERIC)
    assert (cause.name, cause.confidence.value) == (CauseName.CERTIFICATE, confidence)
    assert words in cause.summary


def test_timeout_says_where_it_happened() -> None:
    waiting = find_cause(no_response(TIMEOUT), Host.RENDER)
    assert waiting.name is CauseName.TIMEOUT
    assert "accepted the request" in waiting.summary
    assert "asleep" in waiting.next_step
    connecting = find_cause(no_response(replace(TIMEOUT, step=Step.CONNECT)), Host.VERCEL)
    assert "could not be reached" in connecting.summary


def test_a_refused_connection() -> None:
    error = ProbeError(ErrorKind.CONNECTION, Step.CONNECT, "could not connect: refused", 61)
    assert find_cause(no_response(error), Host.GENERIC).name is CauseName.CONNECTION_FAILED


def test_vercels_error_page_counts_without_the_header() -> None:
    paused = response("vercel_deployment_paused")
    headers = {k: v for k, v in paused.headers.items() if k != "x-vercel-error"}
    assert find_cause(replace(paused, headers=headers), Host.VERCEL).name is CauseName.HOST_PAUSED


def test_an_unlisted_vercel_code_is_named_without_a_guess() -> None:
    seen = response("vercel_page_missing")
    odd = replace(seen, headers={**seen.headers, "x-vercel-error": "ROUTER_CANNOT_MATCH"})
    cause = find_cause(odd, Host.VERCEL)
    assert (cause.name, cause.basis) == (CauseName.HOST_ERROR, Basis.DOCUMENTED)
    assert "ROUTER_CANNOT_MATCH" in cause.evidence[0]


def app_says(body: str, status: int = 500, extra: dict[str, str] | None = None) -> Observation:
    return replace(
        GOOD,
        status=status,
        headers={"server": "Vercel", "content-type": "application/json", **(extra or {})},
        body=body,
        mismatches=("status differs",),
    )


@pytest.mark.parametrize(
    "seen",
    [
        # An app that talks about an error code is not the host reporting one.
        app_says("we fixed DEPLOYMENT_PAUSED", extra={"content-type": "text/plain"}),
        app_says("DEPLOYMENT_PAUSED", extra={"content-type": "text/html"}),
        app_says('{"error": "DEPLOYMENT_PAUSED"}'),
        # Supabase's codes mean nothing coming from someone else.
        app_says("exceeded_quota", 402),
        app_says("", 540),
        # Health responses in which nothing is said to be down.
        app_says('{"database": true, "status": "error"}'),
        app_says('{"error": false, "debug": false}'),
        app_says('{"database": null}'),
        app_says('{"database": "db.internal"}'),
        app_says('{"checks": {"database": {"status": "ok", "error": false}}}'),
        app_says('["database", false]'),
        app_says("[" * 60_000),
    ],
)
def test_look_alikes_stay_unknown(seen: Observation) -> None:
    assert find_cause(seen, Host.VERCEL).name is CauseName.UNKNOWN


@pytest.mark.parametrize(
    "body",
    [
        '{"db": "down"}',
        '{"checks": {"postgres": {"status": "Unhealthy"}}}',
        '{"services": {"database": {"ok": false}}}',
    ],
)
def test_other_ways_to_say_the_database_is_down(body: str) -> None:
    assert find_cause(app_says(body), Host.GENERIC).name is CauseName.DATABASE_DOWN


def test_what_the_host_says_comes_before_what_the_app_says() -> None:
    seen = replace(response("vercel_deployment_paused"), body='{"database": false}')
    assert find_cause(seen, Host.VERCEL).name is CauseName.HOST_PAUSED


def test_a_firewall_challenge_is_recognised() -> None:
    assert bot_challenge(app_says("", 403, {"cf-mitigated": "challenge"}))
    assert not bot_challenge(app_says("", 403))


NEON_WORDS = ["Couldn't connect to compute node", "exceeded the compute time quota"]


@pytest.mark.parametrize("words", NEON_WORDS)
@pytest.mark.parametrize("status", [200, 404])
def test_a_page_about_an_outage_is_not_an_outage(words: str, status: int) -> None:
    """For example a blog post on the topic, when only expect_text or the address is wrong."""
    seen = app_says(f"<p>How I fixed: {words}</p>", status, {"content-type": "text/html"})
    assert find_cause(seen, Host.VERCEL).name is CauseName.UNKNOWN


@pytest.mark.parametrize(
    "body",
    [
        '{"error": "bad input", "details": {"retryable": false}}',
        '{"error": "boom", "details": {"status": "error"}}',
        '{"services": {"status": "error"}}',
        '{"error": "boom", "cache": false}',
        '{"error": "boom", "search": false}',
    ],
)
def test_an_ordinary_error_message_does_not_name_a_part(body: str) -> None:
    assert find_cause(app_says(body), Host.GENERIC).name is CauseName.UNKNOWN


@pytest.mark.parametrize(
    "body",
    [
        '{"details": {"mail": {"status": "DOWN"}}}',
        '{"details": {"redis": false}}',
        '{"cache": "down"}',
        '{"checks": {"cache": false}}',
    ],
)
def test_a_part_that_is_named_as_down_still_counts(body: str) -> None:
    assert find_cause(app_says(body), Host.GENERIC).name is CauseName.DEPENDENCY_DOWN


def test_a_failed_handshake_is_not_called_a_refused_connection() -> None:
    """Seen on tls-v1-0.badssl.com:1010. The server is up; its TLS setup is the problem."""
    message = "no secure connection: SSLV3_ALERT_HANDSHAKE_FAILURE"
    cause = find_cause(no_response(ProbeError(ErrorKind.TLS, Step.TLS, message)), Host.GENERIC)
    assert cause.name is CauseName.CONNECTION_FAILED
    assert "secure connection" in cause.summary
    assert "certificate" in cause.next_step


@pytest.mark.parametrize(
    "seen",
    [
        app_says("", 403, {"x-vercel-mitigated": "deny"}),
        app_says("error code: 1020", 403, {"server": "cloudflare"}),
        app_says("<h1>Sorry, you have been blocked</h1>", 403, {"server": "cloudflare"}),
    ],
)
def test_a_firewall_that_blocks_outright_is_recognised(seen: Observation) -> None:
    assert bot_challenge(seen)


def test_an_app_that_talks_about_blocking_is_not_a_firewall() -> None:
    assert not bot_challenge(app_says("Sorry, you have been blocked", 403))
    assert not bot_challenge(app_says("error code: 522", 522, {"server": "cloudflare"}))
