"""04.63 run-tree census (design9.4/10.4/12.5; S1/S2).

Read-only evidence, never activation, policy, a new allowance or a model cost
claim. The caller supplies this tree's complete transport and real callable-
boundary observer; an unrecorded send or another tree's event is a mismatch.
Invoke after the worker quiesces: pending effects remain visible, not certified.
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Mapping

from pydantic_ai import ModelMessagesTypeAdapter
from sqlalchemy import select

from agentogami.contracts import EventType, ReadAudit, ReservationPurpose
from agentogami.kernel.budget import MODEL_PURPOSES
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import ReservationRepository
from .models import CensusAttempt, CensusRequest, ModelCensus
from .tools import Denied, Minted, Ran, Redeemed, Refused, RefusedResponse, ToolCensus, _claim


@dataclass(frozen=True)
class ChildOperationAttempt:
    """Observed native boundary, joined to its committed attempt and real token."""
    run_id: str
    tool_call_id: str
    tool_name: str
    op_id: str
    attempt_id: str
    purpose: str
    generation: int
    token: str


@dataclass(frozen=True)
class ChildCensus:
    root_run_id: str
    run_ids: tuple[str, ...]
    model: ModelCensus
    tool_mismatches: tuple[str, ...]
    tree_mismatches: tuple[str, ...]
    budget_mismatches: tuple[str, ...]
    invocations: Mapping[str, int]
    root_spend: int
    root_held: int
    child_spend: Mapping[str, int]
    child_held: Mapping[str, int]
    attempts_by_run: Mapping[str, frozenset[str]]
    allocations: Mapping[str, tuple]

    def mismatches(self):
        return [*self.model.mismatches(), *self.tool_mismatches,
                *self.tree_mismatches, *self.budget_mismatches]


def _mine(table, scope):
    where = [table.c.client_id == scope.client_id]
    if scope.tenant_id is not None:
        where.append(table.c.tenant_id == scope.tenant_id)
    return where


async def child_census(units, scope, root_run_id, transport, observer):
    """Join all sends, body invocations and durable records, one-to-one by ID.

    Reuses02.50/02.70 model/token matching and02.76 SDK-run normalization. The
    additional operation join is needed for the kernel WRITE_RECONCILABLE
    delegate: treating a write as a free-read audit would manufacture evidence.
    """
    async with units(scope) as uow:
        root = await uow.runs.get(root_run_id)
        if root.parent_run_id is not None or root.root_run_id != root_run_id:
            raise ValueError("child census requires the actual root run")
        ids = (await uow.session.execute(select(tables.runs.c.run_id).where(
            *_mine(tables.runs, scope), tables.runs.c.root_run_id == root_run_id))).scalars().all()
        runs = {run_id: await uow.runs.get(run_id) for run_id in ids}
        sdk_rows = (await uow.session.execute(select(tables.run_segments.c.run_id,
            tables.run_segments.c.sdk_run_id).where(*_mine(tables.run_segments, scope),
                tables.run_segments.c.run_id.in_(ids), tables.run_segments.c.sdk_run_id.is_not(None)))).all()
        audits = (await uow.session.execute(select(tables.outbox_events.c.run_id,
            tables.outbox_events.c.event_id, tables.outbox_events.c.payload).where(
                *_mine(tables.outbox_events, scope), tables.outbox_events.c.run_id.in_(ids),
                tables.outbox_events.c.type == EventType.TOOL_AUDITED.value))).all()
        operations = (await uow.session.execute(select(tables.operations).where(
            *_mine(tables.operations, scope), tables.operations.c.run_id.in_(ids)))).mappings().all()
        operation_attempts = (await uow.session.execute(select(tables.outbox_events).where(
            *_mine(tables.outbox_events, scope), tables.outbox_events.c.run_id.in_(ids),
            tables.outbox_events.c.type == "operation.attempt")
            .order_by(tables.outbox_events.c.seq))).mappings().all()
        messages = (await uow.session.execute(select(tables.messages.c.run_id, tables.messages.c.payload)
            .where(*_mine(tables.messages, scope), tables.messages.c.run_id.in_(ids))
            .order_by(tables.messages.c.run_id, tables.messages.c.idx))).all()
        ledger = (await uow.session.execute(select(tables.budget_scopes).where(
            *_mine(tables.budget_scopes, scope), tables.budget_scopes.c.key.in_(ids),
            tables.budget_scopes.c.kind.in_(("root_run", "child_run"))))).mappings().all()
        reservations = {}
        repository = ReservationRepository(uow.session, uow.scope)
        for run_id in ids:
            reservations[run_id] = await repository.list_for_run(run_id)

    tree_errors = []
    for run_id, run in runs.items():
        parent = runs.get(run.parent_run_id)
        if run.principal != root.principal:
            tree_errors.append(f"run {run_id} differs from its root principal")
        if run_id != root_run_id and (parent is None or run.scope.depth != parent.scope.depth+1):
            tree_errors.append(f"run {run_id} has no matching parent/depth in its tree")
        seen, current = set(), run
        while current.parent_run_id is not None:
            if current.run_id in seen or current.parent_run_id not in runs:
                tree_errors.append(f"run {run_id} has invalid ancestry")
                break
            seen.add(current.run_id)
            current = runs[current.parent_run_id]
        if current.parent_run_id is None and current.run_id != root_run_id:
            tree_errors.append(f"run {run_id} does not reach its recorded root")
    ordered = tuple(sorted(ids, key=lambda run_id: (runs[run_id].scope.depth, run_id)))
    own_ids = {run_id: run_id for run_id in ids}
    for run_id, sdk_id in sdk_rows:
        if sdk_id in own_ids and own_ids[sdk_id] != run_id:
            tree_errors.append(f"SDK run {sdk_id} belongs to two kernel runs")
        own_ids[sdk_id] = run_id
    attempts, attempts_by_run = [], {}
    for run_id in ordered:
        rows = [row for row in reservations[run_id] if row.purpose in MODEL_PURPOSES]
        attempts_by_run[run_id] = frozenset(row.attempt_id for row in rows)
        attempts.extend(CensusAttempt(row.attempt_id, row.purpose, row.model, row.bound, row.held, row.actual)
                        for row in rows)
    model = ModelCensus([CensusRequest(sent, transport.labels.get(index))
                         for index, sent in enumerate(transport.requests)], attempts)
    tool = ToolCensus()
    tool_errors = []
    for event in observer.events:
        if not isinstance(event, (Minted, Denied, Redeemed, Refused, RefusedResponse, Ran, ChildOperationAttempt)):
            continue
        if event.run_id not in own_ids:
            tool_errors.append(f"tool event {type(event).__name__} for {event.run_id} is outside the captured tree")
            continue
        tool.record(replace(event, run_id=own_ids[event.run_id]))
    decoded = [replace(ModelMessagesTypeAdapter.validate_python([payload])[0], run_id=run_id)
               for run_id, payload in messages]
    tool_errors.extend(tool.check(decoded))
    records = {}
    for run_id, event_id, payload in audits:
        audit = ReadAudit.model_validate(payload)
        records.setdefault((run_id, audit.tool_call_id), []).append((audit.tool, audit.digest, event_id))
    for operation in operations:
        records.setdefault((operation["run_id"], operation["tool_call_id"]), []).append(
            (operation["tool"], operation["digest"], operation["op_id"]))
    minted = tool.of(Minted)
    lookup_tokens, traced_calls = [], set()
    boundaries = tool.of(ChildOperationAttempt)
    for operation in operations:
        key = (operation["run_id"], operation["tool_call_id"])
        steps = [row for row in operation_attempts if row["op_id"] == operation["op_id"]]
        observed = [event for event in boundaries if event.op_id == operation["op_id"]]
        if not observed and len(steps) <= 1:
            continue  # Existing single-call fixture evidence remains valid.
        traced_calls.add(key)
        hooks = [event for event in minted if (event.run_id, event.tool_call_id) == key]
        purposes = [row["payload"].get("purpose", "tool") for row in steps]
        valid = (operation["tool"] in {"delegate", "deep_search"}
            and purposes in (["tool"], ["tool", "lookup"])
            and len(steps) == len(hooks) == len(observed)
            and len({row["attempt_id"] for row in steps}) == len(steps)
            and len({event.token for event in hooks}) == len(hooks))
        for step, hook, boundary in zip(steps, hooks, observed):
            purpose = step["payload"].get("purpose", "tool")
            expected = ChildOperationAttempt(*key, operation["tool"], operation["op_id"],
                step["attempt_id"], purpose, step["payload"]["generation"], hook.token)
            passed = [event for event in tool.of(Redeemed) if event.token == hook.token]
            valid &= (boundary == expected and hook.tool_name == operation["tool"]
                and hook.digest == operation["digest"]
                and step["run_id"] == operation["run_id"]
                and step["payload"]["tool"] == operation["tool"]
                and operation["generation"] <= step["payload"]["generation"] <= runs[operation["run_id"]].generation
                and steps[0]["payload"]["generation"] == operation["generation"]
                and passed == [Redeemed(*key, operation["tool"], hook.token)]
                and tool.events.index(hook) < tool.events.index(boundary))
            if passed:
                valid &= tool.events.index(hook) < tool.events.index(passed[0]) < tool.events.index(boundary)
        if not valid:
            tool_errors.append(f"operation attempt trace {operation['op_id']} differs from committed attempts/tokens")
        else:
            lookup_tokens.extend(event.token for event in observed if event.purpose == "lookup")
    known_operations = {row["op_id"] for row in operations}
    known_operation_runs = {(row["run_id"], row["op_id"]) for row in operations}
    for step in operation_attempts:
        if (step["run_id"], step["op_id"]) not in known_operation_runs:
            tool_errors.append(f"operation attempt trace {step['attempt_id']} has no matching operation in its run")
    if any(event.op_id not in known_operations for event in boundaries):
        tool_errors.append("operation attempt trace has a foreign operation")
    for event in minted:
        found = records.get((event.run_id, event.tool_call_id), [])
        if len(found) != 1 or found[0][:2] != (event.tool_name, event.digest):
            tool_errors.append(f"token {event.token} has no unique matching audit/operation record")
    for key, found in records.items():
        matching = [event for event in minted if (event.run_id, event.tool_call_id) == key]
        if len(found) != 1 or (key not in traced_calls and len(matching) != 1):
            tool_errors.append(f"audit/operation {key} has no unique matching token")
    pending, invoked = [], []
    for event in tool.events:
        if isinstance(event, Redeemed):
            pending.append(event)
        elif isinstance(event, Ran):
            guard = _claim(pending, event)
            if guard is not None:
                invoked.append(guard.token)
    refused = {(event.run_id, event.tool_call_id) for event in tool.of(Refused)}
    for event in minted:
        if invoked.count(event.token) + lookup_tokens.count(event.token) != 1 and (event.run_id, event.tool_call_id) not in refused:
            tool_errors.append(f"token {event.token} has no unique callable invocation")

    by_key = {row["key"]: row for row in ledger}
    budget_errors = []
    for run_id in ordered:
        descendants = {run_id}
        while True:
            more = {child for child, run in runs.items() if run.parent_run_id in descendants}
            if more <= descendants:
                break
            descendants.update(more)
        # Adapted from hermes-agent@0a374d167 tools/delegate_tool_results.py:
        # _rollup_children_cost(L377-390), with changes: integer actuals from
        # the gateway/tool ledger, never child-reported floats or summary text.
        actual = sum(row.actual.amount for child in descendants for row in reservations[child]
                     if row.purpose is not ReservationPurpose.CHILD and row.actual is not None)
        # W5 F3: an embedding is a `main` reservation (role `embedding`) that is paid for but is not a model request,
        # so the ledger's `model_requests` never counted it.
        count = sum(1 for child in descendants for row in reservations[child]
                    if row.purpose in MODEL_PURPOSES and row.role != "embedding")
        saved = by_key.get(run_id)
        if saved is None or saved["settled"] != actual:
            budget_errors.append(f"run {run_id} ledger spend differs from actual recorded attempts")
        if saved is None or saved["model_requests"] != count:
            budget_errors.append(f"run {run_id} ledger model count differs from actual recorded attempts")
    allocations = {}
    for child in ordered:
        parent = runs[child].parent_run_id
        if parent is None:
            continue
        found = [row for row in reservations[parent] if row.purpose is ReservationPurpose.CHILD
                 and row.attempt_id == "child-allocation:"+child]
        if len(found) != 1:
            budget_errors.append(f"child {child} has no unique allocation receipt")
        else:
            receipt = found[0]
            allocations[child] = (receipt.status.value, receipt.held.amount,
                                  None if receipt.actual is None else receipt.actual.amount)
            if receipt.actual is not None and receipt.actual.amount != 0:
                budget_errors.append(f"child {child} capacity was charged as usage")
    root_budget = by_key.get(root_run_id, {})
    return ChildCensus(root_run_id, ordered, model, tuple(tool_errors), tuple(tree_errors), tuple(budget_errors),
        MappingProxyType(dict(Counter(event.tool_name for event in tool.of(Ran)))),
        root_budget.get("settled", 0), root_budget.get("held", 0),
        MappingProxyType({run_id: by_key.get(run_id, {}).get("settled", 0) for run_id in ordered[1:]}),
        MappingProxyType({run_id: by_key.get(run_id, {}).get("held", 0) for run_id in ordered[1:]}),
        MappingProxyType(attempts_by_run), MappingProxyType(allocations))
