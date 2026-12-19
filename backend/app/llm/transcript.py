"""A run's conversation, rebuilt from the database, so no provider has to remember it.

It makes a run independent of any one provider: the next model continues where the last one stopped, a run can be resumed after
OpenAI has deleted its stored responses, and the context stays small. Two rules keep it small and cacheable:

- Calls made in earlier states are shortened to what they achieved. Their content is not lost: the instructions of each state
  already carry the accepted requirements and tasks.
- Calls made in the current state are kept as they are (up to a limit per item), so within a state the prompt only grows at its
  end and the provider's prompt cache keeps matching.
"""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import FINAL_INVOCATION_STATUSES, Run, RunState, ToolInvocation

CURRENT_ITEM_CHARS = 12_000
EARLIER_OUTPUT_CHARS = 600
EARLIER_CALLS = 40  # a long repair loop: older calls are dropped, the newest say where the run stands


def build(session: Session, run: Run, initial_message: str) -> tuple[dict[str, Any], ...]:
    """The first message, then every finished call with its result, in order."""
    rows = session.scalars(
        select(ToolInvocation)
        .where(ToolInvocation.run_id == run.id, ToolInvocation.status.in_(FINAL_INVOCATION_STATUSES), ToolInvocation.output_json.is_not(None))
        .order_by(ToolInvocation.seq)
    ).all()
    state = run.resume_state if run.state is RunState.AWAITING_APPROVAL else run.state
    current = state.value if state is not None else None
    items: list[dict[str, Any]] = [{"role": "user", "content": initial_message}]
    earlier = [r for r in rows if r.state_at_call != current]
    skipped = {r.id for r in earlier[:-EARLIER_CALLS]}
    for row in rows:
        if row.id in skipped:
            continue
        old = row.state_at_call != current
        items.append({"type": "function_call", "call_id": row.call_id, "name": row.tool, "arguments": _arguments(row.arguments_json, old)})
        items.append({"type": "function_call_output", "call_id": row.call_id, "output": _output(row.output_json or "{}", old)})
    return tuple(items)


def _arguments(raw: str, old: bool) -> str:
    """Always a JSON object: providers refuse a replayed call whose arguments do not parse."""
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        parsed = None
    if not isinstance(parsed, dict):
        return json.dumps({"note": "the arguments were not valid JSON"})
    if old:
        brief = {k: v for k, v in parsed.items() if isinstance(v, int | float | bool) or (isinstance(v, str) and len(v) <= 200)}
        return json.dumps(brief, sort_keys=True, ensure_ascii=False)
    text = json.dumps(parsed, sort_keys=True, ensure_ascii=False)
    return text if len(text) <= CURRENT_ITEM_CHARS else json.dumps({"note": f"arguments of {len(text)} characters, left out"})


def _output(raw: str, old: bool) -> str:
    limit = EARLIER_OUTPUT_CHARS if old else CURRENT_ITEM_CHARS
    if len(raw) <= limit:
        return raw
    half = limit // 2  # the start says what happened, the end holds the last lines of a test run
    return f"{raw[:half]}\n… {len(raw) - 2 * half} characters left out …\n{raw[-half:]}"


def as_text(items: list[dict[str, Any]]) -> str:
    """The conversation as plain text. Gemini 3 refuses replayed function calls that lack its own signatures, which calls made
    by another provider, or by an earlier backend process, cannot have."""
    parts: list[str] = []
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            parts.append(f"[You called {item['name']} with {item['arguments']}]")
        elif kind == "function_call_output":
            parts.append(f"[Result]\n{item['output']}")
        else:
            parts.append(str(item.get("content", "")))
    return "\n\n".join(parts)
