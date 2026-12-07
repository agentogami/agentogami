"""T04.36: entry/config limits reach the real guarded runtime and scoped spill store.

Precautions: Hermes budget_config.py:resolve_threshold keeps per-tool overrides;
Deep Agents filesystem.py's large-result message preserves head/tail and a handle;
reference artifact_service.py:materialize_from_bytes stores bytes before publishing a row.
Existing dispatch owns all of those mechanisms: these are acceptance proofs only.
"""
from __future__ import annotations

import hashlib
import json
import re
import sys
from types import ModuleType

import httpx
import pytest
from pydantic import BaseModel, ConfigDict, Field
from pydantic_ai.messages import ToolReturnPart
from pydantic_ai.tools import ToolDefinition

from agentogami.contracts import (AgentSpec, ApprovalNever, BlobRef, CapabilityParts,
                               EffectClass, ToolBinding, ToolOutcome, ToolSpec)
from agentogami.kernel.compose import Composer
from agentogami.testing.census import Minted, Redeemed, ToolCensus
from agentogami.testing.fakes.capability import FakeDescriptor
from execute_harness import Call, Rig, StreamCensus, Turn, committed, spec
from test_mcp_execution import NAME, SCHEMA, Server, make_rig
from agentogami.adapters import mcp as adapter
from test_runtime_spill_progress import store_of

pytestmark = pytest.mark.postgres

# Both results fit the independent 50K aggregate allowance. The same payload
# fits 20K but exceeds 2K under either the rough or conservative estimate.
# 2K includes full reference/hash/label framing and both markers; the old
# 1K rough-estimate fixture cannot retain that semantic content under a byte bound.
PAYLOAD = "HEAD-0436\n" + "a line of external data\n" * 400 + "MIDDLE-0436\n" + "z\n" * 800 + "TAIL-0436"
REF = re.compile(r"^Full output saved to: artifact ([0-9a-f]{32})$", re.MULTILINE)


class ResultServer(Server):
    """Keep 04.14's protocol/physical-call census; vary only its successful reply."""

    async def handle_async_request(self, request):
        response = await super().handle_async_request(request)
        method = json.loads(await request.aread())["method"]
        if method in ("tools/call", "tools/list"):
            body = json.loads(response.content)
            if method == "tools/call":
                body["result"]["content"][0]["text"] = PAYLOAD
            else:
                body["result"]["tools"].append({**body["result"]["tools"][0], "name": "wide"})
            return httpx.Response(200, json=body,
                                  headers={"mcp-session-id": response.headers["mcp-session-id"]}, request=request)
        return response


def run_with_store(rig, server, root):
    store = store_of(rig, root)

    async def before(lease):
        server.run_id, server.engine = lease.run_id, rig.probe.engine

    result = rig.execute(artifacts=store, before_execute=before)
    assert result.error is None
    return result, store


def stored_answer(rig, run_id):
    [part] = [part for message in rig.stored(run_id) for part in message.parts
              if isinstance(part, ToolReturnPart)]
    return part.content


def wire_answers(rig):
    return [item for message in rig.census.bodies()[1]["messages"]
            if isinstance(message["content"], list) for item in message["content"]
            if isinstance(item, dict) and item.get("type") == "tool_result"]


def wire_text_bytes(answer):
    content = answer["content"]
    if isinstance(content, str):
        return len(content.encode("utf-8"))
    assert all(item["type"] == "text" for item in content)
    return sum(len(item["text"].encode("utf-8")) for item in content)


def assert_spilled(db, rig, result, store):
    run_id = result.lease.run_id
    shown = stored_answer(rig, run_id)
    assert isinstance(shown, str) and "<persisted-output>" in shown
    assert "HEAD-0436" in shown and "TAIL-0436" in shown and "MIDDLE-0436" not in shown
    [ref] = REF.findall(shown)
    [row] = db.rows("artifacts", "run_id=:r", {"r": run_id})
    assert row["artifact_id"] == ref
    principal = rig.principal()
    assert (row["client_id"], row["tenant_id"], row["owner"]) == (
        rig.client_id, principal.tenant_id, principal.subject_id)
    assert row["tool_call_id"] == "toolu_0_0" and row["data_class"] == "tool_result"
    async def read(engine):
        return await store.open(BlobRef(name=row["name"], sha256=row["sha256"], size=row["size"]))
    saved = db.run(read)
    assert saved == PAYLOAD.encode()
    assert row["sha256"] == hashlib.sha256(saved).hexdigest()
    [event] = [e for e in rig.events(run_id) if e["type"] == "artifact.stored"]
    assert event["payload"]["artifact_id"] == ref
    [audit] = [e["payload"] for e in rig.events(run_id) if e["type"] == "tool.audited"]
    # Durable MCP READs commit their audit before step 8. Native READs queue it
    # until checkpoint, so only their audit can acquire the later artifact ref.
    assert audit["tool_call_id"] == row["tool_call_id"] and audit["outcome"] == "success"
    assert audit["artifact_ref"] == (None if audit["tool"].startswith("mcp__") else ref)
    return ref


def test_mcp_oversize_result_gets_excerpt_and_ref(runtime_db, monkeypatch, tmp_path):
    server = ResultServer()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    raw = rig.agent.model_dump(mode="json")
    raw["mcp"]["fixture"]["allow"]["echo"]["max_result_tokens"] = 2000
    rig.agent = AgentSpec.model_validate(raw)
    references_at_continuation = []

    async def continuation(sent):
        rows = await committed(server.engine,
            "SELECT artifact_id FROM artifacts WHERE run_id=:r", {"r": server.run_id})
        references_at_continuation.append(([row["artifact_id"] for row in rows], sent.body.decode()))
        return Turn(text="done")

    rig.census = StreamCensus([Turn(calls=(Call(NAME, {"key": "one"}),)), continuation])
    result, store = run_with_store(rig, server, tmp_path / "store")
    ref = assert_spilled(runtime_db, rig, result, store)
    [(committed_refs, sent_body)] = references_at_continuation
    assert committed_refs == [ref] and ref in sent_body, "the artifact must commit before its reference reaches the model"
    [wire] = wire_answers(rig)
    assert wire_text_bytes(wire) <= 2000  # includes the actual provider-facing label and frame.
    visible = json.dumps(wire, ensure_ascii=False)
    assert f'<untrusted_tool_result source=\\"{NAME}\\">' in visible
    assert ref in visible and "HEAD-0436" in visible and "TAIL-0436" in visible
    assert "MIDDLE-0436" not in visible
    attempts = [e for e in rig.events(result.lease.run_id) if e["type"] == "operation.attempt"]
    assert len(server.calls) == len(attempts) == rig.counted(result.lease.run_id) == 1
    assert server.acknowledged == [(attempts[0]["attempt_id"],)]
    assert len(rig.observer.of(Minted)) == len(rig.observer.of(Redeemed)) == 1
    assert len(rig.census.requests) == 2


def test_mcp_entry_overrides_max_result_tokens(runtime_db, monkeypatch, tmp_path):
    server = ResultServer()
    rig, _ = make_rig(runtime_db, monkeypatch, server)
    wide = "mcp__fixture__wide"
    raw = rig.agent.model_dump(mode="json")
    entries = raw["mcp"]["fixture"]["allow"]
    entries["echo"]["max_result_tokens"] = 2000
    entries["wide"] = {**entries["echo"], "max_result_tokens": 20000,
        "schema": adapter.tool_definition_pin(ToolDefinition(name=wide, description="echo", parameters_json_schema=SCHEMA))}
    rig.agent = AgentSpec.model_validate(raw)
    rig.allowed_tools = frozenset({NAME, wide})
    rig.census = StreamCensus([Turn(calls=(Call(NAME, {"key": "one"}), Call(wide, {"key": "one"}))), Turn(text="done")])
    result, _ = run_with_store(rig, server, tmp_path / "store")
    run_id = result.lease.run_id
    returns = {part.tool_name: part.content for message in rig.stored(run_id) for part in message.parts
               if isinstance(part, ToolReturnPart)}
    assert "<persisted-output>" in returns[NAME]
    assert "MIDDLE-0436" in json.dumps(returns[wide]) and "<persisted-output>" not in returns[wide]
    [row] = runtime_db.rows("artifacts", "run_id=:r", {"r": run_id})
    assert row["tool_call_id"] == "toolu_0_0"
    surface = next(iter(server.composer._surfaces.values()))
    declarations, _ = server.composer._assembled_tools(surface.ref)
    assert {tool.name: tool.max_result_tokens for tool in declarations if tool.name in (NAME, wide)} == {
        NAME: 2000, wide: 20000}
    assert len(server.calls) == rig.counted(run_id) == 2
    assert sorted(call["params"]["name"] for call in server.calls) == ["echo", "wide"]
    assert len(rig.observer.of(Minted)) == len(rig.observer.of(Redeemed)) == 2
    wire_limits = {"toolu_0_0": 2000, "toolu_0_1": 20000}
    assert {item["tool_use_id"]: wire_text_bytes(item) <= wire_limits[item["tool_use_id"]]
            for item in wire_answers(rig)} == {"toolu_0_0": True, "toolu_0_1": True}
    assert len([e for e in rig.events(run_id) if e["type"] == "operation.attempt"]) == 2


class ResultConfig(BaseModel):
    """This fixture owns one validated option; it defines no retrieval schema."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    max_result_tokens: int = Field(gt=0, strict=True)


class NoResultArgs(BaseModel):
    pass


@pytest.mark.parametrize("limit", [2000, 20000])
def test_capability_config_result_limit_reaches_runtime(runtime_db, monkeypatch, tmp_path, limit):
    seen, configurations, declarations = [], [], []

    async def body(action, context):
        seen.append(action.prepared.tool)
        return ToolOutcome.success(receipt=None, model_result=PAYLOAD)

    class Descriptor(FakeDescriptor):
        config_model = ResultConfig

        def build(self, ctx):
            assert isinstance(ctx.config, ResultConfig)
            configurations.append(ctx.config)
            declaration = ToolSpec(name="cap.lookup", version="1", input_model=NoResultArgs,
                effect=EffectClass.READ, approval=ApprovalNever(), scopes=frozenset({"tools.read"}),
                untrusted=True, max_result_tokens=ctx.config.max_result_tokens)
            declarations.append(declaration)
            return CapabilityParts(tools=(ToolBinding(spec=declaration, fn=body),))

    module = ModuleType("result_limits_fixture")
    module.descriptor = Descriptor("result-limits")
    monkeypatch.setitem(sys.modules, module.__name__, module)
    original = Composer.__init__

    def configured(self, **kwargs):
        original(self, **{**kwargs, "catalog": {"result-limits": "result_limits_fixture:descriptor"},
                          "client_root": tmp_path})

    monkeypatch.setattr(Composer, "__init__", configured)
    raw = spec(tools=()).model_dump(mode="json")
    raw["capabilities"] = {"result-limits": {"max_result_tokens": limit}}
    rig = Rig(runtime_db, [Turn(calls=(Call("cap.lookup"),)), Turn(text="done")], tools=(),
              agent=AgentSpec.model_validate(raw), allowed_tools=frozenset({"cap.lookup"}), observer=ToolCensus())
    store = store_of(rig, tmp_path / "store")
    result = rig.execute(artifacts=store)
    assert result.error is None
    assert seen == ["cap.lookup"]
    assert len(configurations) == len(declarations) == 1
    assert configurations[0].max_result_tokens == declarations[0].max_result_tokens == limit
    shown = stored_answer(rig, result.lease.run_id)
    rows = runtime_db.rows("artifacts", "run_id=:r", {"r": result.lease.run_id})
    if limit == 2000:
        assert_spilled(runtime_db, rig, result, store)
    else:
        assert shown == PAYLOAD and rows == []
    assert "untrusted_tool_result" in json.dumps(wire_answers(rig))
    assert all(wire_text_bytes(item) <= limit for item in wire_answers(rig))
    assert rig.counted(result.lease.run_id) == 1
    assert len(rig.observer.of(Minted)) == len(rig.observer.of(Redeemed)) == 1
