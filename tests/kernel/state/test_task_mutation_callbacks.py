"""04.43: native callback destination receipts, independent of kernel settlement."""
from types import SimpleNamespace

import pytest

from agentogami.capabilities.tasks.mutations import make_tools
from agentogami.contracts import AuthorizedAction, EffectClass, OutcomeKind
from agentogami.kernel.dispatch.prepare import prepare_write
from agentogami.kernel.state import namespaces as ns
from test_capability_namespaces import call, deps_for
from test_task_schema import insert_task, running, store_for, task_values

pytestmark = pytest.mark.postgres


def test_task_todo_destination_replays_old_receipt_after_a_later_mutation(state_db):
    owner = running(state_db)
    async def go(engine):
        store = store_for(engine, owner)
        binding = next(item for item in make_tools(store, idempotency_window_s=600.0) if item.spec.name == "todo_write")
        deps = deps_for(owner)
        async def proposal(content, key):
            async with store.transaction() as tx:
                row = await tx.get("todos", "receipt-history")
            context = SimpleNamespace(deps=None, _task_facts={"task_id": "receipt-history",
                "todos": {"todos": row["items"], "revision": row["revision"]}})
            prepared = await prepare_write(deps.identity, binding.spec, tool_call_id=key, context=context,
                args={"task": "receipt-history", "todos": [{"id": "a", "content": content, "status": "pending"}]})
            return AuthorizedAction(prepared=prepared, approval_id=None, reservation_id=None,
                idempotency_key=key, generation=1)
        with call(ns, deps):
            async with store.transaction() as tx:
                await insert_task(tx, task_values("receipt-history"))
            original = await proposal("first", "first-key")
            first = await binding.fn(original, SimpleNamespace(deps=None))
            # The destination has committed; the caller loses this first result.
            assert first.kind is OutcomeKind.SUCCESS and first.receipt["revision"] == 1
            later = await binding.fn(await proposal("later", "later-key"), SimpleNamespace(deps=None))
            assert later.receipt["revision"] == 2
            replay = await binding.fn(original, SimpleNamespace(deps=None))
            assert replay == first, "a prior key returns its own result, not a later snapshot or reapplied patch"
            async with store.transaction() as tx:
                current = await tx.get("todos", "receipt-history")
                assert current["revision"] == 2 and current["items"][0]["content"] == "later"
                assert len(await tx.list("mutation_receipts", equal={}, limit=10)) == 2
            tampered = original.prepared.model_dump(mode="json")["preconditions"]
            tampered["result"]["todos"][0]["content"] = "tampered"
            forged = original.model_copy(update={"prepared": original.prepared.model_copy(update={"preconditions": tampered})})
            assert (await binding.fn(forged, SimpleNamespace(deps=None))).kind is OutcomeKind.NO_EFFECT_FAILURE
        with call(ns, deps, effect=EffectClass.READ):
            # The private write-entry fence does not turn ordinary reads into a
            # write or require a write admission; the generic port still reads.
            object.__setattr__(store, "_fence_reads", True)
            async with store.transaction() as tx:
                assert (await tx.get("todos", "receipt-history"))["revision"] == 2
    state_db.run(go)
