"""04.88 bounded native need/card actions through real dispatch and storage."""
import importlib
import importlib.util
import json
from dataclasses import replace

import pytest
from sqlalchemy import select

from agentogami.contracts import AgentSpec, Principal
from agentogami.kernel.events.registry import WorkspaceAttribution
from brain.build_destination import BrainBuildDestination
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.kernel.state import tables
from agentogami.testing.brain_notes import fixture_client
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.conformance.composition import migrate
from agentogami.testing.db import run_async
from agentogami.testing.reference.harness import ReferenceKernel


NEED = {"service": "Orders", "ref": "orders", "kind": "postgresql", "scope": "Read order totals",
    "destination": {"host": "db.example.com", "port": 5432, "database": "orders", "schema": "public", "driver": "postgresql"}}


def actions():
    assert importlib.util.find_spec("brain.connection_tools") is not None, "native connection actions are missing"
    return importlib.import_module("brain.connection_tools")


def test_connection_actions_declare_bounded_secret_free_native_arguments():
    module = actions()
    from pydantic import ValidationError
    for name in ("record_connection_need", "test_connection", "introspect_database"):
        model = getattr(module, name).spec.input_model
        args = NEED if name == "record_connection_need" else {"ref": "orders"}
        for key in ("value", "password", "private_key", "actor", "resolver", "verified_read_only_at", "sql", "base_url"):
            with pytest.raises(ValidationError):
                model.model_validate({**args, key: "forbidden-0488"})
    assert module.record_connection_need.spec.effect.value == "write_idempotent"
    assert module.test_connection.spec.effect.value == "read"
    assert module.introspect_database.spec.effect.value == "read"
    for ref in ("../other", "orders?value=x", "orders/other", "orders%2fother", ""):
        with pytest.raises(ValidationError):
            module.test_connection.spec.input_model.model_validate({"ref": ref})
    for destination in ({**NEED["destination"], "password": "forbidden-0488"},
            {**NEED["destination"], "host": "user:pass@db.example.com"}):
        with pytest.raises(ValidationError):
            module.record_connection_need.spec.input_model.model_validate({**NEED, "destination": destination})


def test_connection_wording_promises_no_later_build(tmp_path):
    """HE's final review B7 (2026-10-05; pack b14 `system_prompt_arch`): the connections block promises no later build. The legacy
    `record_connection_need` wrote "not yet collected - vault UI pending" into connections.md, and "yet" and a pending UI are what the
    never-list rules out (item 9: never "coming", "soon", "yet" or "in a later version"). Pins the native tools' descriptions, their
    argument descriptions, the draft block and the card the destination writes. Replaces the retired
    tests/test_fr_connection_wording.py, which drove the legacy factory's connections.md line."""
    import re
    from types import SimpleNamespace
    from brain.connection_destination import BrainConnectionDestination
    never = re.compile(r"\b(?:yet|pending|coming|soon|later version)\b", re.IGNORECASE)
    module = actions()
    texts = []
    for name in ("record_connection_need", "test_connection", "introspect_database"):
        binding = getattr(module, name)
        texts.append(binding.fn.__doc__ or "")
        texts.append(json.dumps(binding.spec.input_model.model_json_schema()))
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    destination = BrainConnectionDestination(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
    action = SimpleNamespace(idempotency_key="wording", prepared=SimpleNamespace(
        tool="record_connection_need", tool_version="1", resource_key=destination.resource(), args=dict(NEED),
        preconditions=destination.preconditions(),
        model_dump=lambda mode="json": {"args": dict(NEED)}))
    outcome = destination.execute(action)
    texts += [store.read_file(wid, "connections.md"), str(outcome.model_result)]
    for text in texts:
        assert not never.search(text), never.search(text)
    assert "credential_required" in texts[-1] and "verified_read_only_at" not in "".join(texts)


def rig_for(pg_schema, tmp_path):
    actions()
    from agentogami.hosts.brain_connections import connection_client_deps
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"] = {"modules": ["brain.connection_tools"]}
    raw["policy"]["roles"]["client"].append("credentials.write")
    client = replace(client, spec=AgentSpec.model_validate(raw))
    rig = ReferenceKernel(pg_schema, client=client)
    rig.principal = Principal(client_id=rig.client_id, tenant_id="t1", subject_id="u1", kind="user", scopes={"workspace.notes", "credentials.write"})
    products = ProductServices(tmp_path)
    wid = products.create(rig.principal)
    destination = BrainBuildDestination(products.store(), None, tenant_id="t1", workspace_id=wid,
        principal=rig.principal, budget_ceiling=1.0)
    rig._client_deps = connection_client_deps(destination, None)
    return rig, products, wid


async def start(rig, kernel, wid, script, *, attributed=True, mode="work", replies=None):
    workspace = WorkspaceAttribution(workspace_id=wid, client_id=rig.client_id, tenant_id="t1", subject_id="u1", kind="user") if attributed else None
    # These lower destination-guard cases control explicit/missing attribution.
    # The routed host selector would derive it again from brain:wid and erase
    # the missing-attribution attack. Keep real base admission and dispatch.
    # Base admission skips the routed host's trusted registration (0027), so
    # register the attributed owner's lifecycle root exactly as that host does;
    # the final publication guard is not bypassed and still fails closed.
    if workspace is not None:
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.runtime.workspace_lifecycle import register_workspace
        async with kernel.runtime.default._units(scope_of(rig.principal)) as uow:
            await register_workspace(uow, workspace)
    run_id = await kernel.runtime.default._start_authenticated(rig.principal, f"brain:{wid}", "Record the connection need", "connection-need", mode=mode, _workspace=workspace)
    if replies is None:
        rig._scripts[run_id] = script
    else:
        rig._transports[run_id] = CensusTransport("anthropic", replies)   # the model's own turns, e.g. parallel calls in one
    [lease] = await kernel.runtime.claim("connection-actions", 1)
    await kernel.runtime.execute(lease)
    async with kernel.host.engine.connect() as conn:
        rows = list((await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings())
    return run_id, rows


@pytest.mark.postgres
def test_record_connection_need_native_reopens_durable_draft_and_card(pg_schema, tmp_path):
    actions()
    migrate(pg_schema)
    rig, products, wid = rig_for(pg_schema, tmp_path)
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id, rows = await start(rig, kernel, wid, (("record_connection_need", NEED),))
            assert len(rows) == 1 and rows[0]["status"] == "succeeded", rows
            assert rows[0]["effect"] == "write_idempotent"
            assert rows[0]["args"] == NEED
            assert rows[0]["resource_key"] == f"brain:workspace:{wid}:connections.md"
            reopened = WorkspaceStore(tmp_path)
            draft = reopened.read_file(wid, "connections.md")
            assert "Orders" in draft and "db.example.com" in draft
            events = [e for e in reopened._events(wid) if e["type"] == "brain_note_written"]
            assert len(events) == 1
            result = json.loads(events[0]["payload"]["model_result"])
            assert result["credential_card"] == NEED
            assert result["status"] == "credential_required" and result["untrusted"] is True
            assert "verified_read_only_at" not in draft + json.dumps(result)
            async with kernel.host.engine.connect() as conn:
                history = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == run_id))).scalars().all()
            assert "credential_card" in json.dumps(history)
    run_async(scenario())


@pytest.mark.postgres
def test_connection_needs_in_one_message_all_land_and_the_run_needs_no_reconciliation(pg_schema, tmp_path):
    """P83 (golden shop G6 run 2): the brain opens the shop's key card, its secret card and a database card in ONE step. They run
    in parallel, so the later ones found connections.md changed since they were prepared: that escaped as an unknown outcome
    (needs_reconciliation, a 409 resolve_first only an operator cleared). Each retries in place against the current note."""
    actions()
    migrate(pg_schema)
    rig, products, wid = rig_for(pg_schema, tmp_path)
    shop = {"service": "Shop consumer key", "ref": "woo-key", "kind": "http", "scope": "Read the shop's orders"}
    secret = {**shop, "service": "Shop consumer secret", "ref": "woo-secret"}
    # One model turn with three parallel calls: dispatch prepares them together (each reads connections.md's hash) and then runs
    # them one at a time under the run lock, so the later two find the note changed by the first.
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            run_id, rows = await start(rig, kernel, wid, (), replies=[
                ToolCall("record_connection_need", shop, also=(("record_connection_need", secret), ("record_connection_need", NEED))),
                Text("Done.")])
            assert [row["status"] for row in rows] == ["succeeded"] * 3, [(r["status"], r["reason"]) for r in rows]
            async with kernel.host.engine.connect() as conn:
                status = (await conn.execute(select(tables.runs.c.status).where(tables.runs.c.run_id == run_id))).scalar_one()
            assert str(getattr(status, "value", status)) != "needs_reconciliation"
            draft = WorkspaceStore(tmp_path).read_file(wid, "connections.md")
            assert all(f'"ref": "{ref}"' in draft for ref in ("woo-key", "woo-secret", "orders"))
            events = [e for e in WorkspaceStore(tmp_path)._events(wid) if e["type"] == "brain_note_written"]
            assert len(events) == 3
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("refusal", ["unattributed", "chat", "owner_changed"])
def test_connection_need_refuses_untrusted_or_changed_workspace_binding(pg_schema, tmp_path, refusal):
    actions()
    migrate(pg_schema)
    rig, products, wid = rig_for(pg_schema, tmp_path)
    if refusal == "owner_changed":
        status = products.store().status(wid)
        # Change via the store's normal status writer, after trusted construction.
        products.store()._write_status(wid, {**status, "principal": {**status["principal"], "subject_id": "other"}})
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            _, rows = await start(rig, kernel, wid, (("record_connection_need", NEED),),
                attributed=refusal != "unattributed", mode="chat" if refusal == "chat" else "work")
            assert not any(row["status"] == "succeeded" for row in rows)
            assert not (products.store()._find(wid) / ".brain-notes").exists()
    run_async(scenario())


@pytest.mark.postgres
def test_connection_need_registered_lost_reply_reopens_with_one_durable_effect(pg_schema):
    from agentogami.testing.conformance.composition import assembled
    from agentogami.testing.lost_response import lost_response, registered_fixtures, checked_evidence
    actions()
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"] = {"modules": ["brain.connection_tools"]}
    client = replace(client, spec=AgentSpec.model_validate(raw))
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name == "record_connection_need")
        proof = lost_response(composition, pg_schema, fixture)
        assert checked_evidence(proof) and proof.effects == 1
        assert proof.calls == ("send", "send") and len(set(proof.attempt_ids)) == 2
        assert proof.status == "succeeded" and proof.result_status == "completed"


def test_connection_need_durable_store_rejects_unlisted_note_paths(tmp_path):
    from brain.ext.workspace import WorkspaceError
    store = WorkspaceStore(tmp_path)
    wid = store.create("t1")
    for path in ("credentials.md", "other.md", "../connections.md", "design/connections.md"):
        with pytest.raises(WorkspaceError, match="unknown brain note"):
            store.write_brain_note(wid, path, "0488", binding=["record_connection_need", "1", f"brain:workspace:{wid}:{path}"],
                args=NEED, preconditions={"note_hash": None}, prepare=lambda old: ("forbidden", "forbidden"))


@pytest.mark.postgres
def test_connection_need_accumulated_draft_cap_has_no_uncertain_effect(pg_schema, tmp_path, monkeypatch):
    actions()
    migrate(pg_schema)
    rig, products, wid = rig_for(pg_schema, tmp_path)
    store = products.store()
    store.write_file(wid, "connections.md", "Existing request\n" * 10, "brain")
    from brain.ext import workspace
    monkeypatch.setattr(workspace, "_MAX_FILE", 256)
    before = store.read_file(wid, "connections.md")
    async def scenario():
        async with rig._kernel(pg_schema) as kernel:
            _, rows = await start(rig, kernel, wid, (("record_connection_need", NEED),))
            assert [row["status"] for row in rows] == ["failed"], [row["status"] for row in rows]
            assert store.read_file(wid, "connections.md") == before
            assert not [e for e in store._events(wid) if e["type"] == "brain_note_written"]
    run_async(scenario())
