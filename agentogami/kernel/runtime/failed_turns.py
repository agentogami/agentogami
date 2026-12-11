"""The person's words of the turns that did not finish, carried into the next turn's first request.

A turn that ends `failed` or `limit_reached` stays out of the session's history (`Runtime._history`: completed runs only, the
manager's decision 2 of 02.32), because its stored messages may end in tool calls nobody answered, which the SDK refuses and
design section 8.6 never repairs by inventing a result. Before the person's message of such a turn went with them: a
client who wrote "make the tone formal and add a refund rule", met a provider error and then wrote "please continue" was
answered by a model that never saw the request.

`carried_turns` reads, for a run's first request, the root runs of the same person in the same session that came after the
last completed one, before this run, and ended `failed` or `limit_reached`, newest first. `Runtime._drive` puts one user part
per turn, oldest first, before the person's new message in the run's first request, where the checkpoint stores it with the
request. What is carried is the run's `input` (the person's own words) under ONE fixed platform line (`carried_text`): that
the turn did not finish, a fixed reason per failure class (`_REASONS`, read from the run row's status and limit reason, never
an error's or the model's text), a fixed caution when the turn (its root run or a delegated child of it) had already carried
out a write, and a note when the words were cut. Nothing else of the failed turn comes back: no tool call, no tool result, no
model text, no attachment.

Bounded: at most `MAX_CARRIED_TURNS` turns, and at most `MAX_CARRIED_CHARS` characters of carried text in all, the platform
lines included (the turn that crosses it is cut, older ones are left out).

Carried once: a failed turn whose words a later failed turn of the same window already sent is not carried again. Every
run's first request is stored before it is sent, so the newest failed turn that stored a request carried the older ones (or
left them out); only it and the turns after it are candidates. This is the second net against a loop on words the provider
refuses whose refusal the gateway could not name.

Left out:
- a turn the provider refused for its content: the SDK's `ContentFilterError` (a `refusal` or `content_filter` stop, with or
  without text) and the gateway's `Fatal(policy)` (a safety or policy block over HTTP or in the stream), which
  `run.failed` names by the fixed reason `provider_policy`. The same words would be refused again, and nothing may re-send
  flagged content (the owner's rule: the model account was suspended once for repeated flagged requests);
- a turn with a write whose outcome is unknown, in its root run or a delegated child (`admitted` or `unknown`): its words
  would invite the model to do it again;
- a run a host drove itself (`host_body` in its admission: the Quality tab's run), and a workspace run that is not a person's
  own (origin other than `authenticated_human`: the autopilot's wake, a task's starter): its input is the platform's text;
- a cancelled run (the person stopped it, or a newer message superseded it) that did not write, and every run that is not a
  root run.

A cancelled root run (the person stopped it, or a newer message took its place) that did write is carried as one fixed
platform line (`stopped_text`) and nothing else of it: the tools (name and count, from the recorded `operations` rows, never
from model text) whose writes finished, and those whose writes may have, listed apart. The starts of helpers (`delegate`,
`deep_search`: writes by declaration that change nothing by themselves) are not listed, a helper's own writes are, and a turn
whose only writes are such starts carries nothing. No argument, result or word of the turn comes back, so a stopped turn's
words are still not replayed; the line only lets the next turn check before it sends the same email again. It counts in the
bounds above and is carried once by the same mark. A cancelled run that wrote nothing (or only started helpers) is no mark:
the failed turns before it are carried as if it were not there, since its stored request is not in the history.

The prompt cache: the history (completed runs) is what it was, so the provider's cached prefix of earlier turns is read as
before; the carried parts sit after it, in this run's first request, with the new message. Being stored there, they are the
same bytes on every later request and turn.

Pattern from hermes-agent@0a374d16 tui_gateway/session_auto_continue.py:_restore_agent_history_after_turn_error (a failed
turn's transcript stays in the next prompt's history), with changes: only the person's input comes back, under a fixed
platform line, and never the failed turn's calls or results (design section 8.6: "Never invent tool results").
"""
from __future__ import annotations

from collections.abc import Sequence

from pydantic_ai.messages import ModelRequest, UserPromptPart
from sqlalchemy import and_, exists, func, select, tuple_

from agentogami.contracts import LimitReason, Run, RunStatus
from agentogami.kernel.events.carried import CARRIED_OPENING, carried_text, carried_words, is_carried, stopped_text
from agentogami.kernel.events.helper_tools import HELPER_START_TOOLS
from agentogami.kernel.events.registry import PROVIDER_POLICY
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["CARRIED_OPENING", "MAX_CARRIED_CHARS", "MAX_CARRIED_TURNS", "carried_text", "carried_turns", "carried_words",
           "insert_carried", "is_carried"]

MAX_CARRIED_TURNS = 3
"""PROPOSED (docs/REFERENCE-PARAMETERS.md): the failed turns one turn carries, the newest."""

MAX_CARRIED_CHARS = 8_000
"""PROPOSED (docs/REFERENCE-PARAMETERS.md): the characters one turn carries in all, the platform lines included (about
2,000 tokens). A turn that failed on the context limit never carries a message that fills the window again."""

CONTENT_FILTER = "ContentFilterError"   # pydantic_ai's class name, as `run.failed` records it (hosts/run_refusal.py)

_REASONS = {
    LimitReason.BUDGET: "it reached its spending limit",
    LimitReason.MODEL_REQUESTS: "it reached its step limit",
    LimitReason.TOOL_CALLS: "it reached its step limit",
    LimitReason.ACTIVE_TIME: "it ran out of time",
    LimitReason.DEADLINE: "it ran out of time",
    LimitReason.DEPTH: "it reached its delegation limit",
    LimitReason.CONTEXT: "the conversation was too long for the model",
    LimitReason.DENIALS: "too many of its actions were refused",
    LimitReason.NO_PROGRESS: "it stopped making progress",
}
_FAILED = "an error stopped it before it finished"


async def carried_turns(uow, run: Run) -> list[str]:
    """The carried parts for `run`'s first request, oldest first (see the module docstring). Reads only, in `uow`'s scope."""
    runs, events, ops, messages = tables.runs, tables.outbox_events, tables.operations, tables.messages
    principal = run.principal
    mine = (*in_scope(runs, uow.scope), runs.c.session_id == run.session_id, runs.c.parent_run_id.is_(None),
            runs.c.root_run_id == runs.c.run_id, runs.c.principal["subject_id"].astext == principal.subject_id,
            runs.c.principal["kind"].astext == principal.kind.value,
            tuple_(runs.c.created_at, runs.c.run_id) < tuple_(run.created_at, run.run_id))
    done = (await uow.session.execute(select(runs.c.created_at, runs.c.run_id).where(
        *mine, runs.c.status == RunStatus.COMPLETED.value,
    ).order_by(runs.c.created_at.desc(), runs.c.run_id.desc()).limit(1))).first()
    admitted, ended = events.alias("admitted"), events.alias("ended")
    sent = exists().where(messages.c.run_id == runs.c.run_id, messages.c.client_id == runs.c.client_id,
                          messages.c.tenant_id == runs.c.tenant_id)
    rows = (await uow.session.execute(
        select(runs.c.run_id, runs.c.status, runs.c.limit_reason, runs.c.workspace_id,
               func.left(runs.c.input, MAX_CARRIED_CHARS).label("words"),
               (func.length(runs.c.input) > MAX_CARRIED_CHARS).label("cut"), sent.label("sent"),
               admitted.c.payload["origin"].astext.label("origin"),
               admitted.c.payload.has_key("host_body").label("host_body"),
               ended.c.payload["error"].astext.label("error"), ended.c.payload["reason"].astext.label("reason"))
        .outerjoin(admitted, and_(admitted.c.run_id == runs.c.run_id, admitted.c.client_id == runs.c.client_id,
                                  admitted.c.tenant_id == runs.c.tenant_id, admitted.c.type == "run.admitted"))
        .outerjoin(ended, and_(ended.c.run_id == runs.c.run_id, ended.c.client_id == runs.c.client_id,
                               ended.c.tenant_id == runs.c.tenant_id, ended.c.type == "run.failed"))
        .where(*mine, runs.c.status.in_((RunStatus.FAILED.value, RunStatus.LIMIT_REACHED.value, RunStatus.CANCELLED.value)),
               *(() if done is None else (tuple_(runs.c.created_at, runs.c.run_id) > tuple_(done.created_at, done.run_id),)))
        .order_by(runs.c.created_at.desc(), runs.c.run_id.desc())
    )).all()
    if not rows:
        return []
    tree = ops.join(runs, and_(runs.c.run_id == ops.c.run_id, runs.c.client_id == ops.c.client_id,
                               runs.c.tenant_id == ops.c.tenant_id))
    writes = (await uow.session.execute(
        select(runs.c.root_run_id, ops.c.tool, ops.c.status, func.count()).select_from(tree).where(
            *in_scope(ops, uow.scope), runs.c.root_run_id.in_([row.run_id for row in rows]), ops.c.effect != "read",
            ops.c.status.in_(("succeeded", "resolved", "admitted", "unknown")),
        ).group_by(runs.c.root_run_id, ops.c.tool, ops.c.status))).all()
    wrote: dict[str, dict[str, int]] = {}   # root run -> tool -> writes that finished
    uncertain: dict[str, dict[str, int]] = {}   # root run -> tool -> writes that may have
    for root, tool, status, count in writes:
        by_tool = (wrote if status in ("succeeded", "resolved") else uncertain).setdefault(root, {})
        by_tool[tool] = by_tool.get(tool, 0) + count
    def stopped_writes(run_id: str) -> tuple[dict[str, int], dict[str, int]]:
        """What the notice of a stopped turn names: its writes without the starts of helpers (`HELPER_START_TOOLS`), which change
        nothing by themselves; a helper's own writes stay, through the root run."""
        return tuple({tool: n for tool, n in by_run.get(run_id, {}).items() if tool not in HELPER_START_TOOLS}
                     for by_run in (wrote, uncertain))
    candidates = []
    for row in rows:
        if row.status == RunStatus.CANCELLED.value and not any(stopped_writes(row.run_id)):
            continue   # a stopped turn that wrote nothing is left out and is no mark
        if _carried(row):
            candidates.append(row)
        if row.sent:
            break   # carried once: this turn's stored first request carried the older ones already
    kept: list[str] = []
    left = MAX_CARRIED_CHARS
    for row in candidates:
        if len(kept) == MAX_CARRIED_TURNS:
            break
        if row.status == RunStatus.CANCELLED.value:
            text = stopped_text(*stopped_writes(row.run_id))
            if len(text) > left:
                break
        else:
            if row.run_id in uncertain:
                continue
            reason, wrote_here = _reason(row), row.run_id in wrote
            text = carried_text(row.words, reason, writes=wrote_here, cut=bool(row.cut))
            if len(text) > left:
                room = left - len(carried_text("", reason, writes=wrote_here, cut=True))
                if room <= 0:
                    break
                text = carried_text(row.words[:room], reason, writes=wrote_here, cut=True)
        kept.append(text)
        left -= len(text)
    return list(reversed(kept))


def _carried(row) -> bool:
    if row.host_body or row.error == CONTENT_FILTER or row.reason == PROVIDER_POLICY:
        return False
    return row.workspace_id is None or row.origin == "authenticated_human"


def _reason(row) -> str:
    if row.status == RunStatus.LIMIT_REACHED.value and row.limit_reason is not None:
        return _REASONS.get(LimitReason(row.limit_reason), _FAILED)
    return _FAILED


def insert_carried(request: ModelRequest, carried: Sequence[str]) -> None:
    """Put the carried parts into the run's first request, in place, before its first user part (the person's message), so
    the person's new words stay the last user part."""
    at = next((index for index, part in enumerate(request.parts) if isinstance(part, UserPromptPart)), len(request.parts))
    request.parts[at:at] = [UserPromptPart(content=text) for text in carried]
