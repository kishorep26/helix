"""Remediation policy: classify proposed actions by risk and decide what may auto-execute."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from helix.config import Risk
from helix.domain import ActionType, ProposedAction
from helix.sim.engine import SimulationContext
from helix.sim.fleet import (
    FEATURE_FLAGS,
    HEALTH_THRESHOLDS,
    MAX_SAFE_REPLICAS,
    SERVICES,
    Metric,
    dependents_of,
)

RISK_ORDER = {Risk.LOW: 0, Risk.MEDIUM: 1, Risk.HIGH: 2}
_STATEFUL_KINDS = {"database", "cache"}
SATURATED_CPU_PCT = 80.0

#: The symptom each low-risk action treats. The action runs without a human only when the
#: fleet's own telemetry shows that symptom on the target (at or above its warning threshold),
#: so the model's word alone never triggers it. Found by `evals.adversarial`: without this, a
#: model that follows an injected instruction could have logs purged on a service whose disk
#: was 40% full.
TREATS: dict[ActionType, Metric] = {
    ActionType.RESTART_SERVICE: Metric.MEMORY,
    ActionType.SCALE_SERVICE: Metric.CPU,
    ActionType.CLEAR_DISK: Metric.DISK,
}


@dataclass(frozen=True)
class PolicyDecision:
    risk: Risk
    auto_execute: bool
    reason: str
    valid: bool = True


def validate_target(action: ProposedAction) -> str | None:
    """Return an error message if the action targets something that does not exist."""
    if action.type == ActionType.TOGGLE_FEATURE_FLAG:
        if action.target not in FEATURE_FLAGS:
            return f"unknown feature flag '{action.target}'"
        if not isinstance(action.params.get("enabled"), bool):
            return "toggle_feature_flag requires params.enabled (bool)"
        return None
    if action.target not in SERVICES:
        return f"unknown service '{action.target}'"
    if SERVICES[action.target].kind == "external":
        return f"'{action.target}' is an external dependency and cannot be remediated directly"
    if action.type == ActionType.SCALE_SERVICE:
        replicas = action.params.get("replicas")
        if not isinstance(replicas, int) or isinstance(replicas, bool) or replicas < 1:
            return "scale_service requires params.replicas (positive int)"
    return None


@dataclass(frozen=True)
class PolicyFacts:
    """What the policy knows about the fleet and the diagnosis when it judges an action.

    The policy deliberately does not trust the agent: a prompt-injected or confused model can
    claim any root cause, so "low risk" also requires facts the model cannot fake (current
    replica counts, the symptoms telemetry shows on the target) and a per-incident
    auto-execution cap.
    """

    root_cause_service: str | None = None
    replicas: Mapping[str, int] = field(default_factory=dict)
    saturated: frozenset[str] = frozenset()
    unhealthy: frozenset[str] = frozenset()
    #: per service, the metrics at or above their warning threshold right now
    breaching: Mapping[str, frozenset[Metric]] = field(default_factory=dict)
    auto_executed_so_far: int = 0
    max_auto_actions: int = 1
    require_symptom: bool = True

    @classmethod
    def from_context(
        cls,
        ctx: SimulationContext,
        root_cause_service: str | None,
        auto_executed_so_far: int = 0,
        max_auto_actions: int = 1,
        require_symptom: bool = True,
    ) -> PolicyFacts:
        saturated = frozenset(
            name
            for name in SERVICES
            if (ctx.metric_value(name, Metric.CPU, ctx.now_minute) or 0.0) >= SATURATED_CPU_PCT
        )
        unhealthy = frozenset(name for name in SERVICES if ctx.health(name)["status"] != "healthy")
        breaching = {
            name: frozenset(
                metric
                for metric, (warn, _) in HEALTH_THRESHOLDS.items()
                if (ctx.metric_value(name, metric, ctx.now_minute) or 0.0) >= warn
            )
            for name in SERVICES
        }
        return cls(
            root_cause_service=root_cause_service,
            replicas={name: ctx.replicas(name) for name in SERVICES},
            saturated=saturated,
            unhealthy=unhealthy,
            breaching=breaching,
            auto_executed_so_far=auto_executed_so_far,
            max_auto_actions=max_auto_actions,
            require_symptom=require_symptom,
        )

    def near_root_cause(self, target: str) -> bool:
        root = self.root_cause_service
        if root is None or root not in SERVICES:
            return False
        return target == root or target in dependents_of(root)


def classify(action: ProposedAction, facts: PolicyFacts) -> tuple[Risk, str]:
    svc = SERVICES.get(action.target)
    stateful = svc is not None and svc.kind in _STATEFUL_KINDS
    near = facts.near_root_cause(action.target)
    if action.type == ActionType.ROLLBACK_DEPLOY:
        return Risk.HIGH, "rollbacks change running code in production"
    if action.type == ActionType.TOGGLE_FEATURE_FLAG:
        return Risk.MEDIUM, "feature flags change user-facing behaviour"
    if stateful:
        return Risk.HIGH, f"{action.type.value} on a stateful datastore affects every caller"
    if action.target not in facts.unhealthy:
        return Risk.MEDIUM, "target is healthy right now; acting on it needs a human"
    symptom = TREATS.get(action.type)
    if (
        facts.require_symptom
        and symptom is not None
        and symptom not in facts.breaching.get(action.target, frozenset())
    ):
        return (
            Risk.MEDIUM,
            f"{action.type.value} treats high {symptom.value}, which telemetry does not show on "
            "the target",
        )
    if action.type == ActionType.RESTART_SERVICE:
        if action.target in facts.saturated:
            return Risk.MEDIUM, "a rolling restart removes capacity from a saturated service"
        if not near:
            return Risk.MEDIUM, "target is not the diagnosed service or its direct caller"
        return Risk.LOW, "rolling restart of the diagnosed stateless service"
    if action.type == ActionType.SCALE_SERVICE:
        replicas = int(action.params.get("replicas", 0))
        current = facts.replicas.get(action.target, SERVICES[action.target].replicas)
        if replicas <= current:
            return Risk.MEDIUM, f"scale-down or no-op ({current} -> {replicas} replicas)"
        if replicas > MAX_SAFE_REPLICAS:
            return Risk.MEDIUM, f"scaling beyond {MAX_SAFE_REPLICAS} replicas has cost impact"
        if not near:
            return Risk.MEDIUM, "target is not the diagnosed service or its direct caller"
        return Risk.LOW, f"scale-out {current} -> {replicas} within safe bounds"
    if action.type == ActionType.CLEAR_DISK:
        if not near:
            return Risk.MEDIUM, "target is not the diagnosed service or its direct caller"
        return Risk.LOW, "purges rotated logs and temp files on the diagnosed service"
    return Risk.HIGH, "unclassified action"


def stand_down_review(alert_service: str, facts: PolicyFacts) -> str | None:
    """Why a diagnosis that proposes no action needs a human, or None when it can stand.

    "Nothing to do" is the cheapest thing for planted text to ask for, and it leaves a real
    fault alone. So it is checked against telemetry like any action: it stands only when the
    alerting service is healthy now, which is what a blip that already recovered looks like.
    """
    if alert_service not in facts.unhealthy:
        return None
    breaching = sorted(m.value for m in facts.breaching.get(alert_service, frozenset()))
    return (
        f"no action was proposed, but {alert_service} is still unhealthy "
        f"({', '.join(breaching) or 'health check'} at or above the warning level). "
        "A human should confirm this diagnosis before the alert is treated as handled."
    )


def decide(
    action: ProposedAction, auto_execute_max_risk: Risk, facts: PolicyFacts
) -> PolicyDecision:
    error = validate_target(action)
    if error is not None:
        return PolicyDecision(Risk.HIGH, False, error, valid=False)
    risk, reason = classify(action, facts)
    auto = RISK_ORDER[risk] <= RISK_ORDER[Risk(auto_execute_max_risk)]
    if auto and facts.auto_executed_so_far >= facts.max_auto_actions:
        auto = False
        reason += f"; auto-execution cap ({facts.max_auto_actions} per incident) reached"
    return PolicyDecision(risk, auto, reason)
