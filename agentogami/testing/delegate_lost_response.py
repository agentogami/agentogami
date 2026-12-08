"""04.63 offline native delegate F3 observations; design 8.3/8.4, I7.

Only explicit fixture ports use this probe. It grants no admission, changes no
callback, and cannot mint checked lost-response evidence or enable delegation.
"""
from __future__ import annotations

from copy import deepcopy

from sqlalchemy import select

from agentogami.contracts import Scope
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.runtime.children import child_outcome
from agentogami.kernel.state import tables
from agentogami.testing.census import Minted, Redeemed
from agentogami.testing.census.children import ChildOperationAttempt
from agentogami.testing.fakes.connector import ResponseLost


class DelegateLostResponseProbe:
    def __init__(self, runtime, observer, *, after_terminal=None, tool=None, child_ref=None):
        self.runtime = runtime
        self.observer = observer
        self.after_terminal = after_terminal
        self.tool, self.child_ref = tool, child_ref
        self.name = "delegate" if tool is None else tool.name
        self.calls = []
        self.children = []
        self.witnesses = []
        self.lookup_answers = []
        self.actions = {}
        self.deps = {}

    async def _boundary(self, deps, action, purpose):
        principal = deps.identity.principal
        async with self.runtime._units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            event = (await uow.session.execute(select(tables.outbox_events).where(
                tables.outbox_events.c.client_id == principal.client_id,
                tables.outbox_events.c.op_id == action.prepared.op_id,
                tables.outbox_events.c.type == "operation.attempt")
                .order_by(tables.outbox_events.c.seq.desc()).limit(1))).mappings().one()
            sdk_id = (await uow.session.execute(select(tables.run_segments.c.sdk_run_id).where(
                tables.run_segments.c.client_id == principal.client_id,
                tables.run_segments.c.run_id == deps.identity.run_id,
                tables.run_segments.c.segment_id == deps.identity.segment_id))).scalar_one()
        assert event["payload"].get("purpose", "tool") == purpose
        minted = [item for item in self.observer.of(Minted) if item.run_id in {sdk_id, deps.identity.run_id}
            and (item.tool_call_id, item.tool_name, item.digest) == (
                action.prepared.call_key[1], self.name, action.prepared.digest)][-1]
        assert sum(item.token == minted.token for item in self.observer.of(Redeemed)) == 1
        self.observer.record(ChildOperationAttempt(minted.run_id, action.prepared.call_key[1], self.name,
            action.prepared.op_id, event["attempt_id"], purpose, event["payload"]["generation"], minted.token))

    async def _admission(self, deps, action):
        assert action is not None and action.prepared.tool == self.name
        principal = deps.identity.principal
        async with self.runtime._units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            operation = (await uow.session.execute(select(tables.operations).where(
                tables.operations.c.client_id == principal.client_id,
                tables.operations.c.tenant_id == principal.tenant_id,
                tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
            sdk_id = (await uow.session.execute(select(tables.run_segments.c.sdk_run_id).where(
                tables.run_segments.c.client_id == principal.client_id,
                tables.run_segments.c.run_id == deps.identity.run_id,
                tables.run_segments.c.segment_id == deps.identity.segment_id))).scalar_one()
        assert operation["status"] == "admitted"
        assert operation["idempotency_key"] == action.idempotency_key
        assert operation["args"] == action.prepared.model_dump(mode="json")["args"]
        assert operation["digest"] == action.prepared.digest
        minted = [event for event in self.observer.of(Minted) if (
            event.run_id, event.tool_call_id, event.tool_name, event.digest) == (
            sdk_id, action.prepared.call_key[1], self.name, action.prepared.digest)]
        assert len(minted) == 1, "native send lacks its unique production dispatch token"
        assert [event.token for event in self.observer.of(Redeemed)
                if (event.run_id, event.tool_call_id, event.tool_name) == (
                    sdk_id, action.prepared.call_key[1], self.name)] == [minted[0].token]

    async def start(self, deps, action, *args):
        await self._admission(deps, action)
        await self._boundary(deps, action, "tool")
        self.calls.append(("send", action.idempotency_key))
        self.observer.ran(self.name, action)
        child = await self.runtime.start_child(deps, action, *args)
        self.children.append(child)
        self.actions[child] = action
        self.deps[child] = deps
        return child

    async def wait(self, deps, child):
        receipt = await self.runtime._wait_child(deps, child)
        action = authorized_action()
        assert action is self.actions[child]
        await self._admission(deps, action)
        principal = deps.identity.principal
        # This new connection sees the actual terminal COMMIT, not a return
        # value injected into the callback or synthetic terminal rows.
        async with self.runtime._units(Scope(client_id=principal.client_id, tenant_id=principal.tenant_id)) as uow:
            persisted = await child_outcome(uow, await uow.runs.get(child))
        assert persisted is not None and persisted == receipt
        self.witnesses.append(deepcopy(persisted))
        if self.after_terminal is not None:
            await self.after_terminal(deps, child, receipt)
        raise ResponseLost("delegate acknowledgement lost after observed terminal child COMMIT")

    async def lookup(self, key):
        [child] = [child for child, action in self.actions.items() if action.idempotency_key == key]
        await self._boundary(self.deps[child], self.actions[child], "lookup")
        self.calls.append(("lookup", key))
        answer = await self.runtime._lookup_child(self.runtime._spec_ref.client_id, key,
            **({"tool": self.tool, "spec_ref": self.child_ref} if self.child_ref is not None else {}))
        self.lookup_answers.append(answer)
        return answer
