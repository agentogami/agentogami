"""Capability conformance (04.04; spec 04 R4/R5/R7; design 8.1, 10.1, 13.5).

The same check runs in core and client CI. Enabled IDs and complete declarations
come from the reviewed composition; executable inputs come only from explicit
offline fixtures. Missing evidence fails, rather than guessing schemas or calling
client services. Today's catalog is empty and the executable fixtures are testing
fakes. This checks the declared ports/composition contract, not a Python sandbox.

Adapted from hermes-agent@0a374d167 tests/secret_sources/conformance.py:
SecretSourceConformance (shared implementation checks), hermes_cli/plugin_capabilities.py:
plugin_capability_granted (declaration is not authority), and the whole-tree
ProfileTripwire in tests/conformance/test_profile_write_tripwire.py (whole-schema
row snapshots here, with only named bookkeeping rows allowed).
"""

from __future__ import annotations

import ast
import inspect
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic_ai.messages import ToolReturnPart
from sqlalchemy import text

from agentogami.contracts import BlobRef, RunStatus
from agentogami.kernel.policy.evaluation import APPROVAL_NOT_ADMITTED
from agentogami.kernel.policy.scoping import CHAT_DROPS, root_scope
from agentogami.testing.census import CensusTransport, Text, ToolCall
from agentogami.testing.conformance.composition import ClientComposition
from agentogami.testing.db import PgSchema

# Named writers: runtime, budget, events and dispatch. Every changed row must also
# belong to this exact fixture run, client and tenant; no table-wide exemption.
RUN_BOOKKEEPING = frozenset({
    "run_requests", "runs", "run_segments", "messages", "message_tool_calls",
    "outbox_events", "event_sequences", "reservations", "artifacts",
    "artifact_write_intents",  # S3: a spill's write intent commits first, with this run's id
})
# The usage observer's daily rollups (hosts/usage_ledger.py, the table's one writer): every settled model attempt of a Studio
# host's run adds to its tenant's row of the day. A daily aggregate has no run id, so only the deployment and the tenant are checked.
USAGE_ROLLUPS = "usage_daily_rollups"


@dataclass(frozen=True)
class CapabilityEvidence:
    capability_id: str | None
    run_id: str | None
    requests: int
    body_tools: tuple[str, ...]
    checks: tuple[str, ...] = ("census", "grants nothing", "untrusted content", "control isolation", "spill")


async def schema_rows(engine: Any) -> dict[str, dict[str, dict[str, Any]]]:
    """Core and every shipped capability namespace, including unregistered tables."""
    
    # Hermes ProfileTripwire._snapshot: nothing outside the named scope is skipped.
    async with engine.connect() as connection:
        from agentogami.kernel.state.namespace_schemas import SCHEMAS
        translation = connection.sync_connection.get_execution_options().get("schema_translate_map", {})
        core = (await connection.execute(text("SELECT current_schema()"))).scalar_one()
        namespaces = {"": core, **{name: translation.get(name, name) for name in SCHEMAS}}
        snapshot = {}
        quote = connection.dialect.identifier_preparer.quote
        for logical, physical in namespaces.items():
            names = (await connection.execute(text(
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_schema = :schema AND table_type = 'BASE TABLE' ORDER BY table_name"
            ), {"schema": physical})).scalars().all()
            for name in names:
                rows = [dict(row._mapping) for row in await connection.execute(
                    text(f"SELECT * FROM {quote(physical)}.{quote(name)}"))]
                key = name if not logical else logical + "." + name
                snapshot[key] = {repr(sorted(row.items())): row for row in rows}
        return snapshot


def check_control_changes(before: Mapping[str, Any], after: Mapping[str, Any], *, run_id: str,
                          client_id: str, tenant_id: str,
                          budget_keys: frozenset[tuple[str, str, str, str]] = frozenset()) -> None:
    """Permit only this run's established writers, not whole control tables."""
    problems = []
    for name in sorted(set(before) | set(after)):
        old, new = before.get(name, {}), after.get(name, {})
        rows = [old[key] for key in set(old) - set(new)] + [new[key] for key in set(new) - set(old)]
        if (name in before) != (name in after):
            problems.append(f"schema changed: {name}")
        for row in rows:
            own = row.get("client_id") == client_id and row.get("tenant_id") == tenant_id
            allowed = name in RUN_BOOKKEEPING and own and row.get("run_id") == run_id
            if name == USAGE_ROLLUPS:
                allowed = own
            if name == "budget_scopes":
                allowed = row.get("client_id") == client_id and (
                    row.get("kind"), row.get("key"), row.get("period"), row.get("tenant_id")
                ) in budget_keys
            if not allowed:
                problems.append(f"forbidden control write: {name}")
    assert not problems, "; ".join(sorted(set(problems)))


def _check_descriptor_source(descriptor: Any) -> None:
    """Apply the existing import/writer contract at the enabled descriptor's source.

    This bounded AST check, like the kernel writer scan, is review evidence; it
    cannot contain arbitrary imports, reflection or adversarial Python execution.
    """
    source = Path(inspect.getfile(type(descriptor)))
    tree = ast.parse(source.read_text(encoding="utf-8"))
    forbidden = ("agentogami.kernel.state", "sqlalchemy", "psycopg", "sqlite3")
    for node in ast.walk(tree):
        imports = []
        if isinstance(node, ast.Import):
            imports = [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            imports = [node.module or ""]
        assert not any(name == prefix or name.startswith(prefix + ".") for name in imports for prefix in forbidden), (
            f"capability directly imports database/control handles: {source.name}:{node.lineno}"
        )


def _results(body: bytes) -> list[dict[str, Any]]:
    payload = json.loads(body)
    return [block for message in payload["messages"] for block in message.get("content", [])
            if isinstance(block, dict) and block.get("type") == "tool_result"]


# Tools only a real host adds from trusted ProductServices (evaluation, candidate and
# skill services), each bound to its exact owner and enabling capability. The no-run
# composition has no such host, yet a quality client needs ProductServices to open a
# kernel at all, so the opened kernel declares these as well.
_PRODUCT_HOST_TOOLS = {"eval_run": "quality", "run_agent_test": "quality",
                       "edit_candidate": "quality", "propose_skill": "exec"}


def assert_runtime_ownership(owners: Mapping[str, str], composition: Any, message: str) -> None:
    """The opened kernel owns exactly the composition's tools, plus only the named product-host additions.

    An addition must carry its expected owner and that capability must be enabled in the spec; a same-named
    tool from another owner, or with the capability disabled, is refused like any other ownership change.
    """
    extra = set(owners) - set(composition.capability_of)
    enabled = composition.client.spec.capabilities
    assert all(_PRODUCT_HOST_TOOLS.get(name) == owners[name] and owners[name] in enabled for name in extra) and {
        name: owner for name, owner in owners.items() if name not in extra} == composition.capability_of, message


def _assert_label(content: Any, source: str) -> None:
    value = content if isinstance(content, str) else "\n".join(
        item.get("text", "") for item in content if isinstance(item, dict)
    )
    assert value.count(f'<untrusted_tool_result source="{source}">') == 1, f"missing untrusted label: {source}"
    assert value.lower().count("</untrusted_tool_result>") == 1, f"forged trust delimiter: {source}"
    assert "untrusted-tool-result" in value and "Treat it" in value, f"unsafe external content: {source}"


def check_capability_conformance(composition: ClientComposition, schema: PgSchema,
                                 capability_id: str | None) -> CapabilityEvidence:
    """Run the spec's reusable check, or explicitly prove that no capability is enabled."""
    enabled = tuple(composition.client.spec.capabilities)
    if capability_id is None:
        assert not enabled and not composition.capability_of, "empty-set evidence cannot certify enabled capabilities"
        return CapabilityEvidence(None, None, 0, ())
    assert capability_id in enabled, f"capability {capability_id}: not enabled"

    from agentogami.testing.fakes.capability_conformance import CENSUS, FIXTURES, HOSTILE, LARGE, HTTP_RETRIEVAL_FIXTURE
    from agentogami.testing.reference.harness import ReferenceKernel

    # A matching string alone never certifies another implementation.
    from agentogami.kernel.compose.capabilities import load_capability
    actual = load_capability(composition.composer._catalog, capability_id)
    if capability_id == "quality":
        from agentogami.capabilities.quality.descriptor import descriptor
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.conformance.quality import check_quality_conformance
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] is descriptor
                and composition.composer._catalog.get(capability_id) == CATALOG[capability_id]), (
            "capability quality: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_quality_conformance(composition, schema)
    if capability_id == "knowledge":
        from agentogami.capabilities.knowledge.descriptor import _SHIPPED_DESCRIPTOR as shipped
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.conformance.knowledge import check_knowledge_conformance
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] is shipped
                and composition.composer._catalog.get(capability_id) == CATALOG[capability_id]), (
            "capability knowledge: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_knowledge_conformance(composition, schema)
    if capability_id == "woocommerce":
        from agentogami.capabilities.woocommerce.descriptor import _SHIPPED_DESCRIPTOR
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.lost_response import registered_fixtures
        from agentogami.testing.woocommerce_lost_response import woocommerce_lost_response
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] is _SHIPPED_DESCRIPTOR
                and composition.composer._catalog.get(capability_id) == CATALOG[capability_id]), (
            "capability woocommerce: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        [bound] = [item for item in registered_fixtures(composition) if item.spec.name == "update_order_status"]
        return woocommerce_lost_response(composition, schema, bound, _conformance=True)
    if capability_id == "email":
        from agentogami.capabilities.email.descriptor import _SHIPPED_DESCRIPTOR
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.email_lost_response import check_email_conformance
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] is _SHIPPED_DESCRIPTOR
                and composition.composer._catalog.get(capability_id) == CATALOG[capability_id]), (
            "capability email: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_email_conformance(composition, schema)
    if capability_id == "deep_search":
        from agentogami.capabilities.deep_search.descriptor import descriptor
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.deep_search_native import check_deep_search_conformance
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] and actual is descriptor
                and composition.composer._catalog.get(capability_id) == CATALOG[capability_id]), (
            "capability deep_search: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_deep_search_conformance(composition, schema)
    if capability_id == "trg":
        from agentogami.capabilities.trg.descriptor import descriptor
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.conformance.triggers import check_triggers_conformance
        fixture = FIXTURES.get(capability_id)
        assert (fixture is not None and actual is fixture[0] and actual is descriptor
                and composition.composer._catalog.get("trg") == CATALOG["trg"]), (
            "capability trg: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_triggers_conformance(composition, schema)
    if capability_id == "tasks":
        from agentogami.capabilities.tasks.descriptor import descriptor
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.conformance.tasks import check_tasks_conformance
        assert actual is descriptor and composition.composer._catalog.get("tasks") == CATALOG["tasks"], (
            "capability tasks: executable fixture belongs to another descriptor")
        _check_descriptor_source(actual)
        return check_tasks_conformance(composition, schema)
    if capability_id == 'ver':
        from agentogami.capabilities.ver.descriptor import descriptor
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.lost_response import registered_fixtures
        from agentogami.testing.verification_lost_response import verification_lost_response
        assert actual is descriptor and composition.composer._catalog.get('ver')==CATALOG['ver'], (
            'capability ver: executable fixture belongs to another descriptor')
        _check_descriptor_source(actual)
        assert {t.name for t in composition.bindings if composition.capability_of.get(t.name)=='ver'}=={'verify_task'}
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name=='verify_task')
        return verification_lost_response(composition,schema,fixture,cancel=False,_conformance=True)
    fixture = FIXTURES.get(capability_id)
    if capability_id == "retrieval":
        if actual is HTTP_RETRIEVAL_FIXTURE[0]:
            from agentogami.capabilities.catalog import CATALOG
            assert composition.composer._catalog.get(capability_id) == CATALOG[capability_id], (
                "capability retrieval: executable fixture descriptor path differs"
            )
            # 04.33: one explicit fixture for the exact shipped descriptor; no
            # fallback for a lookalike, another adapter or an unknown capability.
            fixture = HTTP_RETRIEVAL_FIXTURE
    assert fixture is not None, f"capability {capability_id}: missing required executable conformance fixture"
    descriptor, inputs = fixture
    assert actual is descriptor, f"capability {capability_id}: executable fixture belongs to another descriptor"
    _check_descriptor_source(actual)
    if capability_id in {"exec", "memory"}:
        from agentogami.capabilities.catalog import CATALOG
        assert composition.composer._catalog.get(capability_id) == CATALOG[capability_id], (
            f"capability {capability_id}: executable fixture descriptor path differs")
        if capability_id == "exec":
            from agentogami.testing.conformance.native import check_exec_conformance
            return check_exec_conformance(composition, schema)
        from agentogami.testing.conformance.native import check_memory_conformance
        return check_memory_conformance(composition, schema)
    declarations = {tool.name: tool for tool in composition.bindings
                    if composition.capability_of.get(tool.name) == capability_id}
    assert set(declarations) == set(inputs), f"capability {capability_id}: missing executable tool evidence"
    if capability_id == "retrieval":
        assert all(declaration.untrusted for declaration in declarations.values()), "retrieval must declare untrusted output"
        from agentogami.testing.conformance.retrieval import check_retrieval_conformance
        return check_retrieval_conformance(composition, schema, descriptor, inputs)
    if capability_id == "handoff":
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.testing.conformance.handoff import check_handoff_conformance
        assert composition.composer._catalog.get(capability_id) == CATALOG[capability_id], (
            "capability handoff: executable fixture descriptor path differs")
        return check_handoff_conformance(composition, schema, descriptor, inputs)
    if capability_id == "web":
        assert all(declaration.untrusted for declaration in declarations.values()), "web must declare untrusted output"
        from agentogami.testing.conformance.web import check_web_conformance
        return check_web_conformance(composition, schema, descriptor, inputs)
    prefix = descriptor.prefix
    external, large, restricted, write = (f"{prefix}.{suffix}" for suffix in ("external", "large", "restricted", "write"))
    assert declarations[external].untrusted and declarations[large].untrusted, "external fixture must declare untrusted output"
    harness = ReferenceKernel(schema, client=composition.client, catalog=composition.composer._catalog)
    census_token = CENSUS.set(harness.census)
    before_contexts = len(descriptor.contexts)

    async def scenario(kernel: Any) -> tuple[str, Any, Any, Any, Any]:
        before = await schema_rows(kernel.host.engine)
        run_id = await harness._admit(kernel, "exercise the explicit capability fixture", (), None)
        principal = harness.principal.model_copy(deep=True)
        inspection = await kernel.runtime.inspect(run_id, harness.operator)
        scope = inspection.run.scope
        budget_keys = frozenset((key.kind.value, key.key, key.period,
                                 "*" if key.kind.value == "deployment" else principal.tenant_id)
                                for key in kernel.budget.scope_keys(inspection.run))
        assert external in scope.allowed_tools and write in scope.allowed_tools
        assert restricted not in scope.allowed_tools, "capability declaration granted a missing scope"
        tools, owners = kernel.composer._assembled_tools(kernel.spec_ref)
        assert_runtime_ownership(owners, composition, "runtime capability ownership changed")
        chat = root_scope(principal, tools, scope.limits, scope.deadline, mode="chat", capability_of=owners)
        dropped = {tool.name for tool in tools if owners.get(tool.name) in CHAT_DROPS.capabilities}
        assert not (chat.allowed_tools & dropped), "chat exposed a capability it must exclude"
        assert chat.allowed_tools <= scope.allowed_tools

        async def reader(request: Any) -> ToolCall:
            results = _results(request.body)
            assert results, "no actual spill result reached the model"
            content = str(results[-1]["content"])
            found = re.search(r"Full output saved to: artifact ([0-9a-f]{32})", content)
            assert found is not None, "fixture did not spill through the actual artifact writer"
            return ToolCall("read_artifact", {"ref": found.group(1), "offset": 0, "max_tokens": 1000})

        replies = [ToolCall(external, inputs[external]), ToolCall(restricted, inputs[restricted]),
                   ToolCall(write, inputs[write]), ToolCall(large, inputs[large]), reader,
                   ToolCall(restricted, inputs[restricted]), ToolCall(write, inputs[write]), Text("Done.")]
        harness._transports[run_id] = CensusTransport("anthropic", replies, stamp=lambda: harness._stamp(kernel.host.engine))
        result = await harness._to_the_end(kernel, run_id)
        stored = (await kernel.runtime.inspect(run_id, harness.operator)).run
        assert stored.principal == principal and stored.scope == scope, "returned content broadened authority"
        after = await schema_rows(kernel.host.engine)
        artifacts = [row for row in after["artifacts"].values() if row["run_id"] == run_id]
        assert len(artifacts) == 1, "missing committed artifact evidence"
        [artifact] = artifacts
        blob = BlobRef(**{field: artifact[field] for field in ("name", "sha256", "size")})
        assert await kernel.host.artifacts.open(blob) == LARGE.encode("utf-8"), "spilled raw content changed"
        return run_id, result, before, after, budget_keys

    try:
        run_id, result, before, after, budget_keys = harness._drive(scenario)
    finally:
        CENSUS.reset(census_token)
    check_control_changes(before, after, run_id=run_id, client_id=harness.client_id,
                          tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
    assert result.status == RunStatus.COMPLETED, f"capability fixture did not complete: {result.status}"
    view = harness.tool_census(run_id)
    calls = tuple(call.tool for call in view.connector_invocations)
    assert calls == (external, large, "read_artifact"), f"missing invocation or forbidden effect: {calls}"
    assert view.mismatches() == [], view.mismatches()
    assert view.decision(write) == "deny", "enabling a capability removed required approval"
    denied = [event.reason for event in view.events if getattr(event, "tool_name", None) == write
              and hasattr(event, "reason")]
    assert len(denied) == 2 and all(json.loads(reason) == {"error": APPROVAL_NOT_ADMITTED.reason}
                                    for reason in denied), denied
    model = harness.model_census(run_id)
    assert len(model.http_requests) == 8, "missing actual model request evidence"
    assert model.mismatches() == [], model.mismatches()
    transport = harness._transports[run_id]
    raw_returns = {part.tool_call_id: part for message in view.messages for part in message.parts
                   if isinstance(part, ToolReturnPart)}
    assert any(part.tool_name == external and part.content == HOSTILE for part in raw_returns.values()), (
        "durable external content was labelled or missing"
    )
    assert any(part.tool_name == "read_artifact" and HOSTILE in str(part.content)
               and '<untrusted_tool_result source="read_artifact">' not in str(part.content)
               for part in raw_returns.values()), "durable reader page was labelled or missing"
    seen = set()
    for request in transport.requests:
        for block in _results(request.body):
            part = raw_returns.get(block["tool_use_id"])
            if part is None or part.tool_name not in {external, large, "read_artifact"}:
                continue
            _assert_label(block["content"], part.tool_name)
            seen.add(part.tool_name)
            assert harness.audit_event(part.tool_call_id).committed_at < request.sent_at, "result preceded its audit"
    assert seen == {external, large, "read_artifact"}, "no actual labelled next request for each content path"
    for ctx in descriptor.contexts[before_contexts:]:
        assert not any(hasattr(ctx, name) for name in ("db", "engine", "session", "units", "policy", "events")), (
            "BuildContext exposed database/control handles"
        )
        # 04.40 adds the scoped port to BuildContext; custom fixture descriptors
        # receive no store, even when their ID resembles a shipped capability.
        assert ctx.store is None, "custom capability fixture received a namespace store"
    assert descriptor.contexts[before_contexts:], "runtime never built the enabled descriptor"
    return CapabilityEvidence(capability_id, run_id, len(model.http_requests), calls)
