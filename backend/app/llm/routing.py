"""Which tier a request needs: a pure function of what is being asked and how often it has already failed.

Tier 1 is cheap or free, tier 2 is the workhorse, tier 3 reasons best. Work starts at the lowest tier that does it well and
moves up only on evidence: two failures in a row at the tier below. Nothing here reads a prompt or asks a model.
"""

from __future__ import annotations

from app.db.models import RunState

FAILURES_BEFORE_ESCALATION = 2
SMALL_PROJECT_REQUIREMENTS = 6  # at most this many requirements: the plan is routine, not architecture

_STATE_TIER = {
    RunState.ANALYZING: 1,  # listing requirements; the gate checks their form in code
    RunState.PLANNING: 3,  # the architecture: every later step follows from it
    RunState.DEFINING_CRITERIA: 2,
    RunState.IMPLEMENTING: 1,  # only names the next task; the code itself is a separate request
    RunState.VERIFYING: 1,
    RunState.REPAIRING: 2,
    RunState.DOCUMENTING: 1,
}
_LIGHT_CAPABILITIES = frozenset({"documentation"})


def _escalate(tier: int, failures: int) -> int:
    return min(tier + failures // FAILURES_BEFORE_ESCALATION, 3)


def orchestration_tier(state: RunState, *, requirements: int, failures: int, repairs: int) -> int:
    """`failures`: rejected tool calls in a row in this state. `repairs`: failed verifications so far in this run."""
    tier = _STATE_TIER.get(state, 2)
    if state is RunState.PLANNING and 0 < requirements <= SMALL_PROJECT_REQUIREMENTS:
        tier = 2
    if state is RunState.REPAIRING:
        failures = max(failures, repairs)
    return _escalate(tier, failures)


def coding_tier(capability: str, size: str, *, failures: int) -> int:
    """`failures`: this task's failed coding attempts plus the run's failed verifications."""
    tier = 1 if capability in _LIGHT_CAPABILITIES else 2
    return _escalate(tier, failures)
