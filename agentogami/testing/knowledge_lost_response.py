"""04.85 async-native F3 proof on an explicitly supplied migrated schema.

Reuse the task checker's exact checked contributions and constructor-port
rebinding. Only the acknowledgement after durable ingestion is lost. This does
not migrate a schema, certify deployment wiring, or supply a production catalog.
"""
import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select

from agentogami.contracts import Limits, Principal, RunScope, RunStatus, TenantScope
from agentogami.testing.db import run_async
from agentogami.testing.fixture_harness import fixture_setup


def knowledge_lost_response(composition, schema, fixture, *, cancel=False):
    from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
    from agentogami.capabilities.knowledge.store import KnowledgeChunk, sources, chunk_rows
    from agentogami.kernel.gateway.embeddings import EmbeddingVector
    from agentogami.kernel.budget import Budget
    from agentogami.kernel.compose import Composer
    from agentogami.kernel.compose.profiles import load_profile
    from agentogami.kernel.dispatch.attachments import AttachmentService
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.dispatch.pending_actions import PendingActions
    from agentogami.kernel.dispatch.registry import ToolRegistry
    from agentogami.kernel.events.deltas import DeltaChannel
    from agentogami.kernel.events.outbox import emit
    from agentogami.kernel.policy.authority import CurrentIdentity
    from agentogami.kernel.policy.root import RootScopeBinding
    from agentogami.kernel.runtime import Runtime
    from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
    from agentogami.kernel.state.repositories import artifact_names
    from agentogami.testing.census import Minted, Redeemed, ToolCensus
    from agentogami.testing.census.models import CensusTransport, ToolCall, Text
    from agentogami.testing.fakes.connector import ResponseLost
    from agentogami.testing.lost_response import (_checked_contributions, registered_fixtures,
        ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts)

    assert any(item is fixture for item in registered_fixtures(composition))
    principal = Principal(client_id=composition.spec_ref.client_id, tenant_id="t1", subject_id="u1",
        kind="user", scopes=fixture.spec.scopes)
    class Authority:
        async def current(self, client_id, tenant_id, subject_id):
            return CurrentIdentity(principal, frozenset()) if (client_id, tenant_id, subject_id) == (
                principal.client_id, principal.tenant_id, principal.subject_id) else None

    class Pages:
        def __init__(self):
            self.requests = []
        async def fetch_raw(self, url, *, before_request=None):
            if before_request:
                before_request(url)
            self.requests.append(url)
            return dict(url=url, status=200, content_type="text/plain",
                body=b"User-agent: *\nDisallow:" if url.endswith("/robots.txt") else b"Knowledge source words")

    async def scenario():
        engine = schema.engine()
        try:
            units, observer, authority, pages = SqlUnitOfWorkFactory(engine), ToolCensus(), Authority(), Pages()
            runtime, args, sends, invocations, witnesses, trace = None, {}, [], [], [], []
            # An embedder that names no size (bge-m3) takes the size the service creates new indexes with.
            new_index = fixture.service.new_index
            dimensions = fixture.embedder._dimensions or (new_index[1] if new_index else 768)
            async def fence(uow, value):
                return await runtime.fence(uow, value)
            budget = Budget(emit=emit, fence=fence)
            async def turn(request):
                return ToolCall(fixture.spec.name, dict(args))
            census = CensusTransport("anthropic", [turn, turn, Text("The index remains blocked.")])
            async def answer(request):
                if not request.url.path.endswith("/embeddings"):
                    return await census.handle_async_request(request)
                sends.append(request.headers["x-agentogami-attempt-id"])
                payload = json.loads(request.content)
                assert len(payload["input"]) == 1
                if fixture.embedder._dimensions_supported:
                    assert payload["dimensions"] == dimensions == 1536
                else:
                    assert "dimensions" not in payload
                return httpx.Response(200, json={"object": "list", "model": fixture.embedder._provider.model_name,
                    "data": [{"object": "embedding", "index": 0, "embedding": [0.1] * dimensions}],
                    "usage": {"prompt_tokens": 7, "total_tokens": 7}})
            async with httpx.AsyncClient(transport=httpx.MockTransport(answer)) as client:
                original = composition.composer
                spec = composition.client.spec
                # The run's real limits, as the host derives them (wiring's ceiling): the catalogue composition's
                # own ceiling is the zero scope (it admits no run).
                numbers = load_profile(spec.profile).run_limits(spec)
                run_limits = Limits(model_requests=numbers.model_requests, tool_calls=numbers.tool_calls,
                    active_time_s=float(numbers.active_time_s), policy_denials=numbers.max_policy_denials,
                    spend=spec.budget.per_run_micro)
                declared = []
                async def ceiling(of):
                    return RunScope(allowed_tools=frozenset(tool.name for tool in declared), limits=run_limits,
                        depth=0, deadline=datetime.now(timezone.utc) + timedelta(seconds=numbers.deadline_s))
                made = Composer(client_id=principal.client_id, deploy=composition.client.deploy, units=units,
                    budget=budget, secrets=original._secrets, ceiling=ceiling, http_client=client,
                    fence=fence, authority=authority, catalog=original._catalog,
                    client_root=composition.client.root, observer=observer, act_requirements=original._act_requirements, execution=original._execution,
                    _task_execution_binding=original._task_execution_binding,
                    capability_tables=original._capability_tables,
                    # The composition's other trusted host handles, so a client holding more than knowledge
                    # (the packaged brain) assembles as it did; only the ingest tool is run here.
                    **{name: getattr(original, name) for name in (
                        "_knowledge", "_retrieval", "_quality", "_triggers", "_verification", "_tasks",
                        "_task_artifacts", "_pr", "_skills", "_memory", "_sql_tools", "_kept_queries", "_woocommerce")})
                reference = await made.register(composition.client.spec)
                await made.assemble(reference)
                declarations, capability_of = made._assembled_tools(reference)
                declared.extend(declarations)
                fixtures, callbacks = made._assembled_fixtures(reference)
                assert any(item is fixture for item in fixtures) and callbacks[fixture.spec.name] == fixture.callback
                ports = dict(units=units, spec_ref=reference, core_release=made.core_release,
                    root_scope=RootScopeBinding(composition.client.spec.policy, declarations,
                        run_limits, float(numbers.deadline_s), capability_of=capability_of),
                    reject_pending=PendingActions(), currency=fixture.service.currency, emit=emit, assembler=made,
                    agent_check=made.check, budget=budget, deltas=DeltaChannel(), polling_tools=made.polling_tools,
                    run_end=made.end_run, approval_binding=made.approval_binding,
                    _close_refused=PendingActions().close_refused, _render_attachments=made._render_attachments)
                runtime = Runtime(**ports)
                with TemporaryDirectory(prefix="f0485-knowledge-") as temporary:
                    artifacts = FilesystemArtifactStore(Path(temporary), client_id=principal.client_id,
                        referenced=artifact_names(units, principal.client_id))
                    with fixture_setup(fixture, engine=engine, units=units, fence=fence, authority=authority,
                            budget=budget, http_client=client, fetcher=pages, artifacts=artifacts, registry=ToolRegistry()):
                        service, index = fixture.service, "knowledge-proof-" + uuid4().hex
                        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
                        await service.store.create_index(index, scope=scope,
                            model_id=fixture.embedder._provider.model_name, dimensions=dimensions)
                        session = "knowledge-fixture-" + uuid4().hex
                        run_id = await runtime._start_authenticated(principal, session, "Ingest my selected source", uuid4().hex)
                        removal = fixture.spec.name == "remove_source"

                        async def seeded(name):
                            # P70: a source the client then chooses to remove, written straight into the store (no embedding).
                            source_id = hashlib.sha256(("proof-" + name).encode()).hexdigest()
                            await service.store.replace_source(index, source_id, scope=scope, kind="document",
                                source=name, content_sha256="1" * 64, workspace_id=None, chunks=[KnowledgeChunk(
                                    "proof-chunk-" + name, "Knowledge source words", EmbeddingVector(
                                        fixture.embedder._provider.model_name, dimensions, (1.0,) + (0.0,) * (dimensions - 1)))])
                            return source_id
                        if removal:
                            source_id = await seeded("manual.txt")
                            selection = await service.select_removal(principal, run_id, index, "manual.txt")
                            args.update(index=index, selection=selection, source_id=source_id)
                        elif fixture.spec.name == "ingest_pages":
                            urls = ["https://public.example/chosen"]
                            selection = await service.select_pages(principal, run_id, index, urls)
                            args.update(index=index, selection=selection, urls=urls)
                        else:
                            attachment = await AttachmentService(units=units, store=artifacts).ingest(
                                principal, session, b"Knowledge source words", "manual.txt")
                            selection = await service.select_document(principal, run_id, index, attachment.artifact_ref)
                            args.update(index=index, selection=selection, artifact_id=attachment.artifact_ref)
                        original_ingest = getattr(service, fixture.spec.name)
                        async def losing(*positional, **kwargs):
                            action = authorized_action()
                            assert action is not None and action.prepared.tool == fixture.spec.name
                            async with engine.connect() as conn:
                                operation = (await conn.execute(select(tables.operations).where(
                                    tables.operations.c.op_id == action.prepared.op_id))).mappings().one()
                            minted = [item for item in observer.of(Minted) if item.tool_name == fixture.spec.name]
                            redeemed = [item for item in observer.of(Redeemed) if item.tool_name == fixture.spec.name]
                            assert len(minted) == len(redeemed) == 1 and minted[0].token == redeemed[0].token
                            assert operation["status"] == "admitted" and operation["args"] == dict(args)
                            assert operation["digest"] == action.prepared.digest == minted[0].digest
                            assert operation["idempotency_key"] == action.idempotency_key
                            assert action.prepared.call_key == (run_id, operation["tool_call_id"])
                            assert operation["resource_key"] == "knowledge:index:" + index
                            invocations.append(action.prepared.op_id)
                            result = await original_ingest(*positional, **kwargs)
                            trace.append(("returned", result))
                            async with engine.connect() as conn:
                                saved = (await conn.execute(select(sources).where(sources.c.index_name == index))).mappings().all()
                                chunks = (await conn.execute(select(chunk_rows).where(chunk_rows.c.index_name == index))).mappings().all()
                                attempts = (await conn.execute(select(tables.reservations).where(
                                    tables.reservations.c.run_id == run_id, tables.reservations.c.role == "embedding"))).mappings().all()
                            job = await service.store.job(selection, scope=scope, owner_subject_id="u1", run_id=run_id)
                            trace.append(("publication", len(saved), len(chunks), len(attempts), len(sends)))
                            assert result["state"] == job["state"] == "complete"
                            if removal:
                                # the source and its chunk are gone, and nothing was embedded or paid
                                assert len(saved) == len(chunks) == len(attempts) == len(sends) == 0
                                assert job["attempt_ids"] == [] and job["tokens"] == job["chunks"] == job["pages_read"] == 0
                                assert result["removed"]["chunks"] == 1
                            else:
                                assert len(saved) == len(chunks) == len(attempts) == len(sends) == 1
                                assert job["attempt_ids"] == sends == [attempts[0]["attempt_id"]]
                                assert attempts[0]["status"] == "settled" and job["cost"]["amount"] == attempts[0]["actual"]
                                assert job["tokens"] == 7 and job["chunks"] == job["pages_read"] == 1
                            witnesses.append(job)
                            if cancel:
                                await Runtime(**ports).cancel(run_id, principal)
                            raise ResponseLost("knowledge acknowledgement lost after durable publication")
                        async def execute(target):
                            # Match the existing task checker: real admission,
                            # lease and execution, with no renewal-loop race.
                            [lease] = await runtime.claim("knowledge-lost-response-fixture", 1)
                            assert lease.run_id == target
                            await asyncio.wait_for(runtime.execute(lease), 15)
                            return await runtime.result(target, principal)
                        with patch.object(service, fixture.spec.name, losing):
                            result = await execute(run_id)
                            assert result.status is RunStatus.NEEDS_RECONCILIATION, (result, trace)
                            async with engine.connect() as conn:
                                operation = (await conn.execute(select(tables.operations).where(tables.operations.c.run_id == run_id))).mappings().one()
                                events = (await conn.execute(select(tables.outbox_events).where(tables.outbox_events.c.run_id == run_id,
                                    tables.outbox_events.c.type == "operation.attempt"))).mappings().all()
                            assert operation["status"] == "unknown" and operation["op_id"] in result.unresolved_operations
                            assert len(events) == 1 and len(invocations) == len(witnesses) == 1 and len(sends) == (0 if removal else 1), trace
                            before_reads = list(pages.requests)
                            blocked = await runtime._start_authenticated(principal, "blocked-" + session,
                                "Same index is still blocked", uuid4().hex)
                            # New selection is genuine authority for the second run, not replay permission.
                            if removal:
                                # the first removal really happened; the second run asks to remove another source
                                args.update(source_id=await seeded("second.txt"),
                                    selection=await service.select_removal(principal, blocked, index, "second.txt"))
                            elif fixture.spec.name == "ingest_pages":
                                args["selection"] = await service.select_pages(principal, blocked, index, urls)
                            else:
                                attached = await AttachmentService(units=units, store=artifacts).ingest(
                                    principal, "blocked-" + session, b"Knowledge source words", "manual.txt")
                                args.update(artifact_id=attached.artifact_ref,
                                    selection=await service.select_document(principal, blocked, index, attached.artifact_ref))
                            await execute(blocked)
                            async with engine.connect() as conn:
                                blocked_events = (await conn.execute(select(tables.outbox_events).where(
                                    tables.outbox_events.c.run_id == blocked, tables.outbox_events.c.type == "operation.attempt"))).all()
                                messages = (await conn.execute(select(tables.messages.c.payload).where(tables.messages.c.run_id == blocked))).scalars().all()
                                stored = (await conn.execute(select(tables.runs).where(tables.runs.c.run_id == run_id))).mappings().one()
                            assert not blocked_events and "resource is blocked pending reconciliation" in str(messages)
                            assert len(invocations) == len(witnesses) == 1 and len(sends) == (0 if removal else 1) and pages.requests == before_reads
                            assert stored["cancel_requested"] is cancel
                        proof = ToolLostResponseEvidence("WRITE_UNSAFE", "unknown", ("send",), 1,
                            (events[0]["attempt_id"],), run_id, result.status.value, cancel, composition, fixture)
                        return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof)))
        finally:
            await engine.dispose()
    with _checked_contributions(composition):
        return run_async(scenario())
