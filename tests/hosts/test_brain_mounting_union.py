"""Review regressions for the composed packaged brain (05.17/04.88)."""
from contextlib import asynccontextmanager
import json

import httpx
import pytest
import yaml

from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers, _secrets
from wiring_harness import settings_for
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.brain import host_brain_deps
from agentogami.hosts.client import load_client
from agentogami.hosts.product import ProductServices
from agentogami.hosts.task_sandbox import configured_task_sandbox
from agentogami.hosts.wiring import open_kernel
from agentogami.testing.census.models import CensusTransport, Text, ToolCall
from agentogami.testing.db import run_async


DRAFT = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Answer simply", "dials": {"max_cost_usd": 0.5}})


@pytest.mark.parametrize("ceiling,target,requirements,accepted", [
    ("operator", "assist", True, True), ("operator", "act", True, True),
    ("operator", "research", True, False), ("operator", "operator", True, False),
    ("assist", "act", True, False), ("assist", "assist", True, True),
    ("operator", "act", False, False),
])
def test_brain_union_profile_ceiling_keeps_lower_targets_and_refusals(ceiling, target, requirements, accepted):
    from types import SimpleNamespace
    from starlette.exceptions import HTTPException
    from agentogami.contracts import Profile
    from agentogami.hosts.buildspec_validation import _eligible_profile
    from agentogami.kernel.compose.validation import _ActRequirements
    factories = _ActRequirements(**{name: lambda: None for name in _ActRequirements.__dataclass_fields__}) if requirements else None
    kernel = SimpleNamespace(client=SimpleNamespace(spec=SimpleNamespace(profile=Profile(ceiling)),
        deploy=SimpleNamespace(environment="dev")), act_requirements=factories)
    if accepted:
        _eligible_profile(kernel, Profile(target))
    else:
        with pytest.raises(HTTPException) as refusal:
            _eligible_profile(kernel, Profile(target))
        assert refusal.value.status_code == 403


def _configure(schema, tmp, root):
    path = root / "deploy/dev.yaml"
    deploy = yaml.safe_load(path.read_text(encoding="utf-8"))
    deploy["identity"]["tokens"][0]["scopes"] += ["workspace.notes", "credentials.write", "workspace.propose", "workspace.build"]
    path.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    return settings_for(schema, tmp, root), load_client(root, "dev"), ProductServices(tmp / "w")


@asynccontextmanager
async def _serve(settings, client, products, model):
    deps = await host_brain_deps(settings, client, _secrets(), products=products)
    async with httpx.AsyncClient(transport=model) as http, bootstrap(settings, secrets=_secrets()) as host:
        async with open_kernel(host, client, http_client=http, client_deps=deps,
                _task_sandbox=configured_task_sandbox()) as kernel:
            app = create_app(kernel, await authenticator_for(kernel), products=products)
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://union.test") as api:
                yield api, kernel


async def _turn(api, kernel, wid, key):
    result = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
        json={"input": "Review the design", "request_key": key})
    assert result.status_code == 202, result.text
    [lease] = await kernel.runtime.claim("brain-union", 1)
    await kernel.runtime.execute(lease)
    return lease.run_id


def _earlier_note_tools(monkeypatch):
    """RF-22: at p11 the brain offers update_project in place of design_decision, write_adr and update_briefing. These cases test
    the typed-record path those three still use under the p10 rollback (and every release before RF-22), so they serve that
    tool set; the write, fold and recovery code under test is unchanged."""
    from brain import document_tools, kernel as brain_kernel
    for name in ("design_decision", "write_adr", "update_briefing"):
        monkeypatch.setattr(brain_kernel, name, getattr(document_tools, name), raising=False)


def _results(model):
    return [block for message in json.loads(model.requests[-1].body)["messages"]
        for block in message.get("content", []) if isinstance(block, dict) and block.get("type") == "tool_result"]


def _cumulative_plan():
    """caps each entry at a line and a clause, so filling the 16 KiB records takes several calls per turn: pick the
    count and the size so that two turns fit and the first call of a third cannot (the same fold the tool runs). (G5):
    a decision identical to one already on the log changes nothing and is skipped, so every entry here differs by a number."""
    from brain import records
    for calls in range(4, 40):
        for why in range(1, 161):
            def make(n, why=why):
                return {"line": f"{n:03d}" + "d" * 237, "why": "r" * why, "kind": "designer-added"}
            state = records.BrainState()
            try:
                for n in range(2 * calls):
                    state, _ack = records._transition(state, "design_decision", make(n))
            except records.RecordRefused:
                break                      # two turns do not fit with this entry size: fewer calls or a shorter clause
            try:
                records._transition(state, "design_decision", make(2 * calls))
            except records.RecordRefused:
                return calls, make
    raise AssertionError("no cumulative plan found")


@pytest.mark.postgres
def test_brain_union_cumulative_acceptance_remains_readable_after_reload(brain_api_db, brain_client, tmp_path, monkeypatch):
    _earlier_note_tools(monkeypatch)
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    calls, make = _cumulative_plan()
    models = [CensusTransport("anthropic", [*[ToolCall("design_decision", make(n)) for n in span], Text("Recorded")])
              for span in (range(calls), range(calls, 2 * calls), range(2 * calls, 2 * calls + 1))]   # the third turn is one refused write
    reload = CensusTransport("anthropic", [ToolCall("check_spec", {"draft": DRAFT}), Text("Checked")])

    async def scenario():
        wid, accepted = None, None
        for i, model in enumerate([*models, reload]):
            async with _serve(settings, client, products, model) as (api, kernel):
                if wid is None:
                    wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
                    assert (await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                        json={"selected_mode": "work"})).status_code == 200
                await _turn(api, kernel, wid, f"cumulative-{i}")
                store = products.store()
                if i == 1:
                    accepted = (store.read_file(wid, "decision-log.md"), list(store._events(wid)),
                        store._brain_note_journal(wid, "decision-log.md").read_bytes())
                if i == 2:
                    assert "materialized state limit" in json.dumps(_results(model)), "over-cap third append was accepted"
                    assert store.read_file(wid, "decision-log.md") == accepted[0]
                    assert [e for e in store._events(wid) if e["type"] == "brain_note_written"] == [
                        e for e in accepted[1] if e["type"] == "brain_note_written"]
                    assert store._brain_note_journal(wid, "decision-log.md").read_bytes() == accepted[2]
                if i == 3:
                    outputs = json.dumps(_results(model))
                    assert "notes need to be recorded" not in outputs and not any(part.get("is_error") for part in _results(model)), outputs
                    assert '\\"ok\\": true' in outputs, outputs      # A passing check is two words
    run_async(scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("mode", ["chat", "work"])
def test_brain_union_native_read_binding_does_not_require_work(brain_api_db, brain_client, tmp_path, mode):
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    model = CensusTransport("anthropic", [ToolCall("check_spec", {"draft": DRAFT}),
        ToolCall("record_connection_need", {"ref": "chat-http", "service": "Order API", "kind": "http", "scope": "Read orders"}),
        ToolCall("record_needs", {"statements": "Keep my notes private"}), Text("Checked")])

    async def scenario():
        async with _serve(settings, client, products, model) as (api, kernel):
            wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
            assert (await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                json={"selected_mode": mode})).status_code == 200
            rid = await _turn(api, kernel, wid, "read-binding")
            checked, *writes = _results(model)
            assert '\\"ok\\": true' in json.dumps(checked) and not checked.get("is_error"), checked   # G7: compact
            exists = products.store()._proposal_path(wid, "needs/user-needs.md").exists()
            assert exists == (mode == "work"), writes
            assert products.store()._proposal_path(wid, "connections.md").exists() == (mode == "work"), "Chat committed a connection draft"
            if mode == "chat":
                from sqlalchemy import select
                from agentogami.kernel.state import tables
                from pydantic_ai.messages import ModelMessagesTypeAdapter, ModelRequest, ToolReturnPart
                async with kernel.host.engine.connect() as connection:
                    payloads = (await connection.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == rid))).scalars().all()
                    writes = (await connection.execute(select(tables.operations).where(tables.operations.c.run_id == rid))).all()
                assert not writes
                history = ModelMessagesTypeAdapter.validate_json(json.dumps(payloads))
                denied = [part for message in history if isinstance(message, ModelRequest) for part in message.parts
                    if isinstance(part, ToolReturnPart) and part.tool_name in {"record_needs", "record_connection_need"}]
                assert len(denied) == 2 and all("could not be authorized" in str(part.content) for part in denied), denied
            else:
                assert len(writes) == 2 and "recorded S1" in json.dumps(writes), writes
    run_async(scenario())


@pytest.mark.postgres
def test_brain_union_partial_typed_receipt_refuses_new_write_then_recovers(brain_api_db, brain_client, tmp_path, monkeypatch):
    _earlier_note_tools(monkeypatch)
    from sqlalchemy import select, update
    from agentogami.kernel.state import tables
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    scripts = [ToolCall("design_decision", {"line": "Keep storage narrow", "why": "Bound exposure", "kind": "auto"}),
        ToolCall("update_briefing", {"text": "Accepted after recovery"}), ToolCall("update_briefing", {"text": "Accepted after recovery"})]

    async def scenario():
        wid, first_op = None, None
        for i, call in enumerate(scripts):
            model = CensusTransport("anthropic", [call, Text("Finished")])
            async with _serve(settings, client, products, model) as (api, kernel):
                if wid is None:
                    wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
                rid = await _turn(api, kernel, wid, f"partial-{i}")
                async with kernel.host.engine.begin() as connection:
                    if i == 0:
                        first_op = (await connection.execute(select(tables.operations.c.op_id).where(tables.operations.c.run_id == rid))).scalar_one()
                        await connection.execute(update(tables.operations).where(tables.operations.c.op_id == first_op).values(status="unknown"))
                    if i == 1:
                        assert not products.store()._proposal_path(wid, "progress-briefing.md").exists(), "partial typed fold accepted a new write"
                        assert "reconciliation" in json.dumps(_results(model))
                        await connection.execute(update(tables.operations).where(tables.operations.c.op_id == first_op).values(status="succeeded"))
                    if i == 2:
                        assert products.store().read_file(wid, "progress-briefing.md").strip() == "Accepted after recovery"
        events = [e for e in products.store()._events(wid) if e["type"] == "brain_note_written"]
        assert len(events) == 2
    run_async(scenario())


@pytest.mark.postgres
def test_brain_union_notes_connections_lessons_and_search_survive_composition(brain_api_db, brain_client, tmp_path, monkeypatch):
    _earlier_note_tools(monkeypatch)
    settings, client, products = _configure(brain_api_db, tmp_path, brain_client)
    need = {"ref": "orders-http", "service": "Orders API", "kind": "http", "scope": "Read orders", "destination": None}
    lesson = "- Bind a narrow destination — Keep each connection scoped"
    model = CensusTransport("anthropic", [ToolCall("record_needs", {"statements": "Keep orders private"}),
        ToolCall("update_lessons", {"text": lesson}), ToolCall("record_connection_need", need),
        ToolCall("search_sessions", {"query": "orders", "limit": 1}),
        ToolCall("check_spec", {"draft": DRAFT}), Text("Ready")])
    reopened = CensusTransport("anthropic", [ToolCall("check_spec", {"draft": DRAFT}),
        ToolCall("update_briefing", {"text": "Notes and connections survived"}), Text("Checked again")])

    async def scenario():
        wid = None
        for i, transport in enumerate((model, reopened)):
            async with _serve(settings, client, products, transport) as (api, kernel):
                if wid is None:
                    wid = (await api.post("/api/workspaces", headers=_headers(), json={})).json()["workspace_id"]
                    assert (await api.put(f"/api/workspaces/{wid}/sessions/brain:{wid}/mode", headers=_headers(),
                        json={"selected_mode": "work"})).status_code == 200
                await _turn(api, kernel, wid, f"continuity-{i}")
                outputs = json.dumps(_results(transport))
                assert '\\"ok\\": true' in outputs and "notes need to be recorded" not in outputs, outputs
                assert "WorkspaceError" not in outputs, outputs
                if i == 0:
                    assert "lessons replaced" in outputs and "results" in outputs, outputs
                history = (await api.get(f"/api/workspaces/{wid}/brain/transcript", headers=_headers())).json()
                cards = [part for message in history["messages"] for part in message["parts"] if part["kind"] == "credential_request"]
                assert len(cards) == 1 and cards[0]["need"] == {k: v for k, v in need.items() if v is not None}
                assert products.store().read_file(wid, "lessons-learned.md") == lesson
        assert products.store().read_file(wid, "progress-briefing.md").strip() == "Notes and connections survived"
    run_async(scenario())


@pytest.mark.parametrize("kind,explicit", [("http", False), ("http", True), ("postgresql", False), ("postgresql", True)])
def test_brain_union_card_pairs_use_connection_schema_defaults(kind, explicit):
    from pydantic_ai.messages import ModelResponse, ModelRequest, ToolCallPart, ToolReturnPart
    from brain.connection_destination import ConnectionNeed
    from agentogami.hosts.workspace_transcripts import _wire_transcript
    args = {"ref": "orders", "service": "Orders", "kind": kind, "scope": "Read schema"}
    if kind == "postgresql":
        args["destination"] = {"host": "db.example.com", "port": 5432, "database": "orders", "schema": "public", "driver": kind}
        if explicit:
            args["destination"]["ssh"] = None
    elif explicit:
        args["destination"] = None
    need = ConnectionNeed.model_validate(args).model_dump(exclude_none=True, by_alias=True)
    output = json.dumps({"status": "credential_required", "untrusted": True, "credential_card": need})
    rows = [("run", 0, ModelResponse(parts=[ToolCallPart("record_connection_need", args, "call")])),
        ("run", 1, ModelRequest(parts=[ToolReturnPart("record_connection_need", output, "call")]))]
    evidence = {("run", "call"): {"need": need, "output": output}}
    cards = [part for message in _wire_transcript(rows, evidence) for part in message["parts"] if part["kind"] == "credential_request"]
    assert len(cards) == 1 and cards[0]["need"] == need, "valid null/default call lost its verified card"
    forged = {**evidence[("run", "call")], "need": {**need, "ref": "foreign"}}
    assert not any(part["kind"] == "credential_request" for message in _wire_transcript(rows, {("run", "call"): forged}) for part in message["parts"])
    assert not any(part["kind"] == "credential_request" for message in _wire_transcript(rows[1:], evidence) for part in message["parts"])
