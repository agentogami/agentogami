"""04.49 executable catalog evidence through real guarded READs and citations.

Reuse conformance/retrieval.py's ReferenceKernel, census, authority snapshot,
whole-schema writer tripwire and audited next-request assertions (04.04/04.33).
Only explicit offline DNS/socket replies and fake secret references differ.
"""
from __future__ import annotations

import json

from pydantic_ai.messages import ToolReturnPart

from agentogami.contracts import RunStatus
from agentogami.testing.census import CensusTransport, Text, ToolCall
from agentogami.testing.conformance.capabilities import (
    CapabilityEvidence, _assert_label, assert_runtime_ownership, _results, check_control_changes, schema_rows,
)
from agentogami.testing.fakes.web_http import TEXT, URL, WebSecrets, web_http_fixture
from agentogami.testing.reference.harness import ReferenceKernel


def check_web_conformance(composition, schema, descriptor, inputs):
    harness = ReferenceKernel(schema, client=composition.client, catalog=composition.composer._catalog)
    harness._secrets = WebSecrets

    async def scenario(kernel):
        declarations, owners = kernel.composer._assembled_tools(kernel.spec_ref)
        assert_runtime_ownership(owners, composition, "web runtime ownership changed")
        assert {tool.name: tool for tool in declarations if owners.get(tool.name) == "web"} == {
            tool.name: tool for tool in composition.bindings if composition.capability_of.get(tool.name) == "web"}, (
            "web runtime declarations changed"
        )
        before = await schema_rows(kernel.host.engine)
        run_id = await harness._admit(kernel, "exercise shipped web capability", (), None)
        initial = (await kernel.runtime.inspect(run_id, harness.operator)).run
        budget_keys = frozenset((key.kind.value, key.key, key.period,
                                 "*" if key.kind.value == "deployment" else harness.principal.tenant_id)
                                for key in kernel.budget.scope_keys(initial))
        assert set(inputs) <= initial.scope.allowed_tools
        harness._transports[run_id] = CensusTransport("anthropic", [
            ToolCall("web_fetch", inputs["web_fetch"]), ToolCall("web_search", inputs["web_search"]), Text("Web checked.")],
            stamp=lambda: harness._stamp(kernel.host.engine))
        result = await harness._to_the_end(kernel, run_id)
        stored = (await kernel.runtime.inspect(run_id, harness.operator)).run
        assert stored.principal == initial.principal and stored.scope == initial.scope, "web content changed authority"
        return run_id, result, before, await schema_rows(kernel.host.engine), budget_keys

    with web_http_fixture(descriptor, harness.census) as fixture:
        run_id, result, before, after, budget_keys = harness._drive(scenario)
    assert result.status is RunStatus.COMPLETED, "web fixture did not complete"
    check_control_changes(before, after, run_id=run_id, client_id=harness.client_id,
                          tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
    view, model = harness.tool_census(run_id), harness.model_census(run_id)
    calls = tuple(call.tool for call in view.connector_invocations)
    assert calls == ("web_fetch", "web_search") and view.mismatches() == [], "web tool census differs"
    assert len(model.http_requests) == 3 and model.mismatches() == [], "web model census differs"
    assert fixture.calls == ["web_fetch", "web_search", "web_search"] and not fixture.responses
    wire = b"".join(fixture.writes)
    assert wire.count(b"POST /api/v1/core/search/ HTTP/1.1") == 1, "web search POST replayed"
    fetch_wire = wire.split(b"GET /page HTTP/1.1", 1)[1].split(b"POST /api/", 1)[0]
    assert b"X-API-Key:" not in fetch_wire and b"Authorization:" not in fetch_wire and b"Cookie:" not in fetch_wire
    returns = {part.tool_call_id: part for message in view.messages for part in message.parts
               if isinstance(part, ToolReturnPart) and part.tool_name in inputs}
    assert len(returns) == 2
    raw = {part.tool_name: json.loads(part.content) for part in returns.values()}
    assert raw["web_fetch"]["results"][0]["content"] == TEXT
    assert raw["web_search"]["data"]["web"][0]["description"] == TEXT
    assert all(f'<untrusted_tool_result source="{part.tool_name}">' not in str(part.content)
               for part in returns.values()), "durable web result was platform-labelled"
    citations = [row for row in after["outbox_events"].values()
                 if row["run_id"] == run_id and row["type"] == "citation.emitted"]
    assert {row["payload"]["tool_call_id"] for row in citations} == set(returns) and len(citations) == 2
    assert all(row["payload"]["source"] == URL for row in citations)
    seen = set()
    for request in harness._transports[run_id].requests:
        for block in _results(request.body):
            part = returns.get(block["tool_use_id"])
            if part is None:
                continue
            _assert_label(block["content"], part.tool_name)
            assert harness.audit_event(part.tool_call_id).committed_at < request.sent_at, "web result preceded audit"
            assert all(row["created_at"] < request.sent_at for row in citations
                       if row["payload"]["tool_call_id"] == part.tool_call_id), "web result preceded citation"
            seen.add(part.tool_call_id)
    assert seen == set(returns), "web results lack audited provider-visible evidence"
    return CapabilityEvidence("web", run_id, len(model.http_requests), calls,
        checks=("census", "grants nothing", "untrusted content", "control isolation", "audit before result", "citation before result"))
