"""Run state changes with their audit events. Shared by the loop, the gates and the API."""

from __future__ import annotations

from typing import Any

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.core.events import EventRecorder
from app.db import repositories
from app.db.models import (
    TERMINAL_RUN_STATES,
    Approval,
    ApprovalStatus,
    InvocationStatus,
    Run,
    RunState,
    ToolInvocation,
    utcnow,
)
from app.orchestrator.state_machine import transition

# Limits a person may raise. The work done so far is kept, so the run can be reopened instead of being paid for twice.
REOPENABLE_OUTCOMES = frozenset({"budget_limit", "token_limit", "turn_limit", "tool_call_limit", "wall_clock_limit"})
_OPEN_INVOCATIONS = (InvocationStatus.QUEUED, InvocationStatus.AWAITING_APPROVAL, InvocationStatus.APPROVED)


def change_state(
    session: Session, run: Run, target: RunState, events: EventRecorder, *, reason: str | None = None
) -> None:
    previous = transition(run, target)
    payload: dict[str, Any] = {"from": previous, "to": target}
    if reason:
        payload["reason"] = reason
    events.record(session, project_id=run.project_id, run_id=run.id, type="run.state_changed", payload=payload)


def end_run(
    session: Session,
    run: Run,
    target: RunState,
    events: EventRecorder,
    *,
    outcome: str,
    detail: str | None = None,
    reason: str | None = None,
) -> None:
    """Move a run to FAILED, CANCELLED or STOPPED_BY_POLICY and close everything still open."""
    previous = run.state
    _close_open_work(session, run)
    transition(run, target)
    run.outcome = outcome
    run.status_detail = detail
    run.pause_reason = None
    run.ended_at = utcnow()
    run.stopped_from = previous.value if target is RunState.STOPPED_BY_POLICY and outcome in REOPENABLE_OUTCOMES else None
    payload: dict[str, Any] = {"previous_state": previous}
    if reason:
        payload["reason"] = reason
    if detail:
        payload["detail"] = detail
    event_type = {RunState.FAILED: "run.failed", RunState.CANCELLED: "run.cancelled"}.get(target, "run.stopped")
    events.record(session, project_id=run.project_id, run_id=run.id, type=event_type, payload=payload)


def complete_run(session: Session, run: Run, events: EventRecorder, *, detail: str) -> None:
    """The one way to COMPLETED: the delivery has happened."""
    change_state(session, run, RunState.COMPLETED, events, reason="delivered")
    run.outcome = "completed"
    run.status_detail = detail
    run.pause_reason = None
    run.ended_at = utcnow()
    events.record(session, project_id=run.project_id, run_id=run.id, type="run.completed", payload={"detail": detail})


def cancel_run(session: Session, run: Run, events: EventRecorder) -> None:
    previous = run.state
    _close_open_work(session, run)
    repositories.cancel_run(run)
    events.record(
        session, project_id=run.project_id, run_id=run.id, type="run.cancelled", payload={"previous_state": previous}
    )


def pause_run(session: Session, run: Run, events: EventRecorder, *, reason: str, detail: str) -> None:
    """A non-terminal run stops progressing until someone starts it again."""
    run.pause_reason = reason
    run.status_detail = detail
    events.record(
        session,
        project_id=run.project_id,
        run_id=run.id,
        type="run.paused",
        payload={"state": run.state, "reason": reason, "detail": detail},
    )


def reopen_run(session: Session, run: Run, events: EventRecorder) -> None:
    """Put a run that a limit stopped back into the state it was in. The caller has checked that the limit now leaves room."""
    assert run.stopped_from is not None
    previous = RunState(run.stopped_from)
    run.state = previous  # the one way out of a terminal state, and only for a run that a limit stopped
    run.resume_state = run.ended_at = run.outcome = run.report_json = run.stopped_from = None
    # The stop skipped any call still queued, so the provider's stored conversation would wait for a result that never comes.
    # Without it, the next request carries the conversation from the database.
    run.last_response_id, run.context_tokens = None, 0
    pause_run(session, run, events, reason="limit_raised", detail="A limit stopped this run. It was reopened and continues where it stopped.")
    events.record(session, project_id=run.project_id, run_id=run.id, type="run.reopened", payload={"state": previous})


def mark_interrupted(session: Session, events: EventRecorder) -> list[str]:
    """At startup: a run that was being worked on when an earlier backend ended is paused, so that it is shown as resumable
    instead of running for ever. Runs waiting for a person, or already paused, are left as they are."""
    rows = session.scalars(
        select(Run).where(Run.state.not_in((*TERMINAL_RUN_STATES, RunState.CREATED, RunState.AWAITING_APPROVAL)), Run.pause_reason.is_(None))
    ).all()
    for run in rows:
        pause_run(session, run, events, reason="backend_restarted", detail="The backend stopped while this run was working. Everything up to its last finished step is saved; resume it to continue.")
    return [run.id for run in rows]


def _close_open_work(session: Session, run: Run) -> None:
    session.execute(
        update(ToolInvocation)
        .where(ToolInvocation.run_id == run.id, ToolInvocation.status.in_(_OPEN_INVOCATIONS))
        .values(status=InvocationStatus.SKIPPED, finished_at=utcnow())
    )
    session.execute(
        update(Approval)
        .where(Approval.run_id == run.id, Approval.status == ApprovalStatus.PENDING)
        .values(status=ApprovalStatus.CANCELLED, decided_at=utcnow())
    )
