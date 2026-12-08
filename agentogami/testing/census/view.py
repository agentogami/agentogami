"""The tool census of one run (work item 02.76; design §12.5 "Census", §13.2 A2 L1365, I3; spec 02 dispatch-policy
§6 A2): what dispatch told a `ToolCensus` in process, joined with what the run stored, matched one to one by ID.

`tool_census(units, scope, run_id, census)` reads the run in one read-only unit of its scope: its segments' SDK run
IDs (`run_segments.sdk_run_id`), its read audits (the `tool.audited` events of `outbox_events`, 02.71) and its
messages. The `ToolCensusView` it returns gives:

- `connector_invocations`: each run of a tool's callable (`Ran`, the connector boundary), with the token a guard
  redeemed for its call, or `None` when no guard did;
- `records`: each token dispatch minted for the run, with the record of its call: for a READ, its audit event
  (the call's ID, tool and digest, which the token is bound to). Writes and their operations join with spec 03;
- `decision(tool)`: dispatch's decision on the run's calls of a tool;
- `mismatches()`: in words, `ToolCensus.check` on the run's events and stored messages, then each invocation that
  ran on the token of another call, each minted token with no record, each audit with no token, and each minted
  token no connector invocation ran on (unless its call was refused, which `check` names). Equal totals are not
  enough (design §12.5).

Dispatch's events carry the SDK run's ID (`RunContext.run_id`), one per segment; a tool's run carries the kernel
run's when the tool gave its `AuthorizedAction` (`ToolCensus.ran`), whose call key is the kernel run's
(`PreparedAction.call_key`). The view maps the run's SDK run IDs to its kernel run ID, its stored messages' too.
A run with no run ID (`ToolCensus.ran` without a context: an MCP server's tool) cannot be placed in a run; every
run's view keeps it, so it is matched by tool name or named, never dropped.

Benchmark: none counts tool calls against dispatch tokens (spec 02 row 02.76, Copy from "none"); design A2 on the
02.70 recorder.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from types import MappingProxyType
from typing import Literal

from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelMessage
from sqlalchemy import Table, select, text

from agentogami.contracts import EventType, ReadAudit, Scope, UnitOfWorkFactory
from agentogami.kernel.state import tables
from agentogami.testing.census.tools import Denied, Minted, Ran, Redeemed, Refused, RefusedResponse, ToolCensus, _claim

Decision = Literal["allow", "deny", "ask"]
_OF_A_RUN = (Minted, Denied, Redeemed, Refused, RefusedResponse, Ran)


@dataclass(frozen=True)
class Invocation:
    """A run of a tool's callable, and the token a guard redeemed for its call (`None`: none did)."""

    tool: str
    token: str | None
    tool_call_id: str | None


@dataclass(frozen=True)
class AuditRecord:
    """A read's audit, as the run stored it: a `tool.audited` event, its ID and its `ReadAudit`."""

    event_id: str
    audit: ReadAudit


@dataclass(frozen=True)
class ToolCensusView:
    """The tool census of run `run_id` (module docstring). Build it with `tool_census`, or `build` from records."""

    run_id: str
    events: tuple[object, ...]
    audits: tuple[AuditRecord, ...]
    messages: tuple[ModelMessage, ...] = ()
    connector_invocations: tuple[Invocation, ...] = field(init=False)
    records: Mapping[str, AuditRecord] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "connector_invocations", tuple(_invocations(self.events)))
        object.__setattr__(self, "records", MappingProxyType(_records(self.events, self.audits)))

    @classmethod
    def build(
        cls,
        run_id: str,
        *,
        sdk_run_ids: Iterable[str],
        events: Iterable[object],
        audits: Iterable[AuditRecord],
        messages: Sequence[ModelMessage] = (),
    ) -> ToolCensusView:
        """The view of run `run_id` from a census's `events` (every run's), with the run's SDK run IDs, its audits
        and its stored messages. Each event of the run, by either ID, gets `run_id`; another run's is left out."""
        ids = {run_id, *sdk_run_ids}
        own = tuple(_own(event, run_id, ids) for event in events)
        return cls(
            run_id,
            tuple(event for event in own if event is not None),
            tuple(audits),
            tuple(replace(message, run_id=run_id) for message in messages),
        )

    def decision(self, tool: str) -> Decision:
        """Dispatch's decision on the run's calls of `tool`: `allow` when it minted their token, `deny` when it
        denied them. Stage 2 never asks: an approval it cannot ask for is a denial (`APPROVAL_NOT_ADMITTED`, spec 02
        §10), so `ask` comes with spec 03. Raises `ValueError` when no call of `tool` reached dispatch, or when its
        calls had different decisions."""
        seen = {"allow" for event in self.events if isinstance(event, Minted) and event.tool_name == tool}
        seen |= {"deny" for event in self.events if isinstance(event, Denied) and event.tool_name == tool}
        if len(seen) != 1:
            raise ValueError(f"run {self.run_id}: the calls of {tool} had the decisions {sorted(seen)}")
        return "allow" if "allow" in seen else "deny"

    def mismatches(self) -> list[str]:
        """Every mismatch of the run, in words (module docstring); `[]` is clean."""
        census = ToolCensus()
        census.events = list(self.events)
        found = census.check(self.messages)
        for invocation in self.connector_invocations:
            if invocation.token is None:
                continue  # `check` names it: no dispatch token redeemed for it
            record = self.records.get(invocation.token)
            if record is None:
                found.append(
                    f"{invocation.tool} (call {invocation.tool_call_id}) ran on token {invocation.token}, which has no"
                    " dispatch record"
                )
            elif invocation.tool_call_id not in (None, record.audit.tool_call_id):
                found.append(
                    f"{invocation.tool} (call {invocation.tool_call_id}) ran on the token of call "
                    f"{record.audit.tool_call_id}, whose record is audit {record.event_id}"
                )
        found += [
            f"dispatch minted token {event.token} for {event.tool_name} (call {event.tool_call_id}), and no audit records the call"
            for event in self.events
            if isinstance(event, Minted) and event.token not in self.records
        ]
        
        # each token has its run. A refused call's token is left to `check`, which names the refusal.
        ran = {invocation.token for invocation in self.connector_invocations}
        refused = {(event.run_id, event.tool_call_id) for event in self.events if isinstance(event, Refused)}
        found += [
            f"dispatch minted token {event.token} for {event.tool_name} (call {event.tool_call_id}), and no connector"
            " invocation ran on it"
            for event in self.events
            if isinstance(event, Minted) and event.token not in ran and (event.run_id, event.tool_call_id) not in refused
        ]
        recorded = {id(record) for record in self.records.values()}
        found += [
            f"audit {record.event_id} of {record.audit.tool} (call {record.audit.tool_call_id}) matches no token dispatch minted"
            for record in self.audits
            if id(record) not in recorded
        ]
        return found


def _own(event: object, run_id: str, ids: set[str]) -> object | None:
    """`event` with `run_id` when it is the run's by either ID, None when it is another run's; an event that is not
    of a run (a model probe's request), and a callable's run with no run ID, as they are."""
    if not isinstance(event, _OF_A_RUN):
        return event
    if isinstance(event, Ran) and event.run_id is None:
        return event
    return replace(event, run_id=run_id) if event.run_id in ids else None


def _invocations(events: Sequence[object]) -> list[Invocation]:
    """Each `Ran`, with the token of the redemption it belongs to (`tools._claim`: the same call, or the same tool
    for a run with no context), in order."""
    unclaimed: list[Redeemed] = []
    invocations: list[Invocation] = []
    for event in events:
        if isinstance(event, Redeemed):
            unclaimed.append(event)
        elif isinstance(event, Ran):
            guard = _claim(unclaimed, event)
            invocations.append(Invocation(event.tool_name, guard.token if guard is not None else None, event.tool_call_id))
    return invocations


def _records(events: Sequence[object], audits: Sequence[AuditRecord]) -> dict[str, AuditRecord]:
    """Each minted token, with the audit of its own call (its ID, tool and digest), each audit taken once."""
    free = list(audits)
    records: dict[str, AuditRecord] = {}
    for event in events:
        if not isinstance(event, Minted):
            continue
        for index, record in enumerate(free):
            audit = record.audit
            if (audit.tool_call_id, audit.tool, audit.digest) == (event.tool_call_id, event.tool_name, event.digest):
                records[event.token] = free.pop(index)
                break
    return records


async def tool_census(units: UnitOfWorkFactory, scope: Scope, run_id: str, census: ToolCensus) -> ToolCensusView:
    """The tool census of run `run_id` (module docstring): what `census` recorded, joined with what the run stored,
    read in one read-only unit of `scope`, the run's own client and tenant."""
    segments, events, messages = tables.run_segments, tables.outbox_events, tables.messages
    async with units(scope) as uow:
        session = uow.session  # type: ignore[attr-defined]
        await session.execute(text("SET TRANSACTION READ ONLY"))
        sdk_run_ids = (await session.execute(
            select(segments.c.sdk_run_id).where(*_mine(segments, scope, run_id), segments.c.sdk_run_id.is_not(None))
        )).scalars().all()
        audits = (await session.execute(
            select(events.c.event_id, events.c.payload)
            .where(*_mine(events, scope, run_id), events.c.type == EventType.TOOL_AUDITED.value)
            .order_by(events.c.seq)
        )).all()
        payloads = (await session.execute(
            select(messages.c.payload).where(*_mine(messages, scope, run_id)).order_by(messages.c.idx)
        )).scalars().all()
    return ToolCensusView.build(
        run_id,
        sdk_run_ids=sdk_run_ids,
        events=census.events,
        audits=[AuditRecord(event_id, ReadAudit.model_validate(payload)) for event_id, payload in audits],
        messages=ModelMessagesTypeAdapter.validate_python(list(payloads)),
    )


def _mine(table: Table, scope: Scope, run_id: str) -> list[object]:
    """The rows of run `run_id` in `scope`: its client's, and its tenant's unless `scope` is a system one."""
    where = [table.c.client_id == scope.client_id, table.c.run_id == run_id]
    if scope.tenant_id is not None:
        where.append(table.c.tenant_id == scope.tenant_id)
    return where
