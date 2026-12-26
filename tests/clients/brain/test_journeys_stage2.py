"""T02.04: actual brain draft, hard-kill/resume and busy-session journeys.

Hermes@0a374d167 tests/e2e/core/chaos/test_gateway_turn_liveness.py
asserts real process faults, exactly one answer and preserved same-session
history. Reuse agentogami's existing reference worker and faults harness.
Precautions: deterministic committed frontier, verified hard-kill code,
live/expired scans, original declared READ behavior, cross-process census,
unchanged workspace/client trees and one result/answer per durable call.
J1/J3 reuse the real ASGI host and 02.03's whole-tree/table tripwires.
No Studio queue or Stop UI is claimed here (spec 05).
"""
from __future__ import annotations

import asyncio
import dataclasses
import functools
import gc
import html
import json
import tempfile
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import pytest
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart, ToolReturnPart
from sqlalchemy import text

from clients.brain.test_asgi_brain import (
    brain_api_db, brain_client, _execute, _headers, _secret_values, _serving, _start,
    fetch, settings_for,
)
from clients.brain.test_check_spec import RUN_TABLES, VALID, _changed_rows, _tables, _tree, _tree_changes
from clients.brain.snapshot import _snapshot, _workspace_snapshot
from wiring_harness import app_name, eventually, new_id, open_connections
from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import Scope, ToolBinding
from agentogami.kernel.state.request_keys import request_key_digest
from brain import kernel as brain_kernel
from brain.records import brain_state
from brain.ext.research import ResearchStore
from agentogami.hosts import wiring
from agentogami.hosts.client import load_client
from agentogami.kernel.budget.scopes import principal_key
from agentogami.kernel.dispatch import authorized_action
from agentogami.kernel.gateway import ATTEMPT_HEADER
from agentogami.testing.census import ToolCensus, tool_census
from agentogami.testing.census.models import CensusRequest, CensusTransport, ModelCensus, SentRequest, Text, ToolCall, model_census
from agentogami.testing.conformance.runs import check_kill_and_resume
from agentogami.testing.db import run_async
from agentogami.testing.reference import harness as reference

READ_CALL = ("research_read", {"ref": "topic:budgets"})
SCRIPT = (("record_needs", {"statements": "Parents need accurate prices"}), READ_CALL)


@pytest.fixture(autouse=True)
def _historical_stage2_read_fixture(monkeypatch):
    from clients.brain.test_asgi_brain import _stage2_read_composition
    _stage2_read_composition(monkeypatch)

# Test-side wrapper only: the unchanged real reference worker runs the actual
# client folder. Its declared READ handler parks before its original body.
CHILD = r'''
import os, sys, time
from pathlib import Path
_started = time.monotonic()
_seen_phases = set()
def _phase(name):
    if name not in ("startup", "imports_complete", "host_ready_claim", "read_enter") or name in _seen_phases:
        return
    _seen_phases.add(name)
    line = f"REFERENCE restart phase={name} elapsed={time.monotonic() - _started:.6f} pid={os.getpid()}"
    try:
        with Path(os.environ["AGENTOGAMI_REFERENCE_BARRIER"] + ".startup").open("a", encoding="ascii") as stream:
            stream.write(line + "\n")
    except OSError:
        pass  # diagnostics never replace the child's original lifecycle
    try:
        print(line, file=sys.stderr, flush=True)
    except OSError:
        pass
_phase("startup")
import dataclasses, functools, json, os
import asyncio
from pathlib import Path
from brain import kernel as brain
from agentogami.testing import brain_history_tools as history
for name in (*sorted(history.RECORD_NAMES), "check_spec"):
    setattr(brain, name, getattr(history, name))  # the same bindings `history.install` patches in
for name in ("record_connection_need", "test_connection", "introspect_database"):
    setattr(brain, name, None)
from agentogami.kernel.gateway import ATTEMPT_HEADER
from agentogami.testing.faults import park
from agentogami.testing.reference.desk import _journal
from agentogami.testing.reference.harness import BARRIER_VAR, ReferenceRouter

original = brain.research_read
body = original.fn
@functools.wraps(body)
async def parked(action, ctx):
    _phase("read_enter")
    await asyncio.to_thread(park, Path(os.environ[BARRIER_VAR]))
    return await body(action, ctx)
brain.research_read = original.model_copy(update={"fn": parked})

send = ReferenceRouter.handle_async_request
@functools.wraps(send)
async def observed(self, request):
    _journal(Path(os.environ["AGENTOGAMI_BRAIN_TEST_REQUESTS"]), {
        "method": request.method, "url": str(request.url),
        "attempt_ids": request.headers.get_list(ATTEMPT_HEADER),
        "body": json.loads(await request.aread()),
    })
    return await send(self, request)
ReferenceRouter.handle_async_request = observed

from contextlib import asynccontextmanager
from agentogami.testing.reference import worker_host
_factory = worker_host.kernel_factory
def marked_factory(*args, **kwargs):
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    kwargs.setdefault("_task_sandbox", configured_task_sandbox())
    factory = _factory(*args, **kwargs)
    @asynccontextmanager
    async def observed(host):
        async with factory(host) as kernel:
            claim = kernel.runtime.claim
            async def observed_claim(*args, **kwargs):
                _phase("host_ready_claim")
                return await claim(*args, **kwargs)
            kernel.runtime.claim = observed_claim
            yield kernel
    return observed
worker_host.kernel_factory = marked_factory
_phase("imports_complete")
worker_host.main()
'''


class BrainJourney(reference.ReferenceKernel):
    """Adapt existing host configuration; retain its worker/scan/resume lifecycle."""

    def __init__(self, schema, client, workspaces):
        super().__init__(schema, client=load_client(client, "dev"))
        self.client_root = client
        self.workspaces = workspaces
        self.principal = self.principal.model_copy(update={"scopes": frozenset({"tools.read"})})
        self.requests_file = self._dir / "child-requests.jsonl"
        self.last_id = None
        self.killed_frontier = None
        self.scan_passes = None

    def _settings(self, store):
        return dataclasses.replace(super()._settings(store), client_root=self.client_root)

    def _secrets(self):
        return EnvSecretResolver(_secret_values())

    @asynccontextmanager
    async def _kernel(self, store):
        # Delegated restart tests do not inherit this module's autouse fixture.
        # Keep the explicit historical READ bindings and the operator backend
        # on every actual parent host open, as _serving already does.
        from clients.brain.test_asgi_brain import _stage2_read_composition
        from agentogami.hosts.task_sandbox import configured_task_sandbox
        with pytest.MonkeyPatch.context() as patch:
            _stage2_read_composition(patch)
            patch.setattr(reference, "open_kernel", functools.partial(reference.open_kernel,
                _task_sandbox=configured_task_sandbox()))
            async with super()._kernel(store) as kernel:
                yield kernel

    def _worker_environ(self, barrier):
        return {**super()._worker_environ(barrier), **_secret_values(),
                "WORKSPACES_DIR": str(self.workspaces),
                "AGENTOGAMI_BRAIN_TEST_REQUESTS": str(self.requests_file),
                # The killed worker imports the brain from the client copy the tripwire snapshots; its bytecode cache is
                # the interpreter's write, not the run's (`snapshot.py` switches it off in this process).
                "PYTHONDONTWRITEBYTECODE": "1"}

    def start(self, input, *, script=None, request_key=None):
        run = super().start(input, script=script, request_key=request_key)
        self.last_id = run.run_id
        return run

    def kill_worker(self, *, at=reference.KILL_POINT):
        with mock.patch.object(reference, "WORKER_SCRIPT", CHILD):
            code = super().kill_worker(at=at)
        self.killed_frontier = self.frontier(self.last_id)
        return code

    def scan(self):
        self.scan_passes = super().scan()
        self.interrupted = self.inspect(self.last_id).inspection.run
        return self.scan_passes

    def rows(self, sql, **params):
        async def read(engine):
            async with engine.connect() as conn:
                return [dict(row._mapping) for row in await conn.execute(text(sql), params)]
        return self._on_store(read)

    def combined_census(self, run_id):
        """The killed child's two real fake-provider observations plus the parent.

        The reference parent census alone sees only its one resumed request.
        Persist only attempt headers: provider credential headers are omitted.
        """
        parent = self.model_census(run_id)
        observed = [json.loads(line) for line in self.requests_file.read_text(encoding="utf-8").splitlines()]
        child = [CensusRequest(SentRequest(
            method=row["method"], url=row["url"],
            headers=tuple((ATTEMPT_HEADER.lower(), value) for value in row["attempt_ids"]),
            body=json.dumps(row["body"]).encode("utf-8"))) for row in observed]
        return ModelCensus([*child, *parent.http_requests], parent.attempts)


def assert_hard_kill_resume(pg_schema, brain_client, tmp_path):
    """The actual brain, after one accepted note and before its research READ."""
    workspaces = tmp_path / "workspaces"
    pack = Path(__file__).resolve().parents[2] / "fixtures" / "research" / "pack-b14-budgets.js"
    ResearchStore(workspaces / ".platform").copy_in(pack, "610e405cf3707e32")
    before = (_snapshot(brain_client), _workspace_snapshot(workspaces))
    brain = BrainJourney(pg_schema, brain_client, workspaces)
    check_kill_and_resume(brain, "Parents ask about exact fees", script=SCRIPT, read_call=READ_CALL)
    run_id = brain.last_id
    assert brain.killed_frontier.response_persisted and brain.killed_frontier.tool_calls_counted == 2
    assert brain.scan_passes.live.recovered == ()
    assert len(brain.scan_passes.expired.recovered) == 1
    assert brain.interrupted.status == "interrupted" and brain.interrupted.generation == 2
    assert brain.inspect(run_id).status == "completed"
    assert brain.frontier(run_id).tool_calls_counted == 2

    census = brain.combined_census(run_id)
    assert len(census.http_requests) == len(census.attempts) == 3, census.summary()
    assert census.mismatches() == [], census.summary()
    assert len({request.attempt_id for request in census.http_requests}) == 3
    assert all(attempt.actual is not None and attempt.actual.amount == 1000
               and attempt.held.amount == 0 for attempt in census.attempts)
    [budget] = brain.rows("SELECT settled, held, model_requests, tool_calls FROM budget_scopes "
                          "WHERE client_id=:c AND kind='root_run' AND key=:r", c=brain.client_id, r=run_id)
    assert budget == {"settled": 3000, "held": 0, "model_requests": 3, "tool_calls": 2}
    # The person has one budget row per UTC day, and the restart steps the harness clock past the dead process's lease: a run made just before
    # midnight settles on two days. What is proven is that all of it is this one person's, settled once, with nothing held.
    [principal] = brain.rows("SELECT tenant_id, key, SUM(settled) AS settled, SUM(held) AS held FROM budget_scopes "
                             "WHERE client_id=:c AND kind='principal' GROUP BY tenant_id, key", c=brain.client_id)
    assert principal == {"tenant_id": "t1", "key": '["t1","u1"]', "settled": 3000, "held": 0}
    settlements = brain.rows("SELECT attempt_id FROM outbox_events WHERE run_id=:r AND type='attempt.settled'", r=run_id)
    assert len(settlements) == 3
    assert {row["attempt_id"] for row in settlements} == {attempt.attempt_id for attempt in census.attempts}
    assert "Parents ask about exact fees" in census.http_requests[-1].sent.body.decode()
    from brain import tool_text
    if tool_text.PROMPT not in tool_text.P12_SURFACE:   # p12 sends the needs from the workspace's records, which this bare session id has none of
        assert "[S1] Parents need accurate prices" in census.http_requests[-1].sent.body.decode()
    assert len(census.http_requests[-1].tool_results) == 2

    rows = brain.rows("SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=run_id)
    messages = ModelMessagesTypeAdapter.validate_json(json.dumps([row["payload"] for row in rows]))
    calls = [part for message in messages for part in message.parts if isinstance(part, ToolCallPart)]
    results = [part for message in messages for part in message.parts if isinstance(part, ToolReturnPart)]
    assert [part.tool_name for part in calls] == ["record_needs", "research_read"]
    assert len({part.tool_call_id for part in calls}) == 2
    assert [part.tool_call_id for part in results] == [part.tool_call_id for part in calls]
    audit = brain.audit_event(calls[-1].tool_call_id)
    assert audit.committed_at < census.http_requests[-1].sent_at
    assert brain_state(messages).needs == "- [S1] Parents need accurate prices"
    answers = [part.content for message in messages if isinstance(message, ModelResponse)
               for part in message.parts if isinstance(part, TextPart)]
    assert answers == [reference.FINAL_ANSWER]
    completed = brain.rows("SELECT type FROM outbox_events WHERE run_id=:r AND type='run.completed'", r=run_id)
    assert completed == [{"type": "run.completed"}]
    segments = brain.rows("SELECT generation, end_reason FROM run_segments WHERE run_id=:r ORDER BY generation", r=run_id)
    assert segments == [{"generation": 1, "end_reason": "interrupted"},
                        {"generation": 3, "end_reason": "completed"}]  # recovery fences 1->2; claim takes 3
    assert before == (_snapshot(brain_client), _workspace_snapshot(workspaces))
    assert not list(workspaces.rglob("brain.jsonl"))
    print("\n".join(brain.crash_log))
    print(census.summary())


@pytest.mark.postgres
@pytest.mark.slow
def test_j2_kill_mid_answer_resumes(pg_schema, brain_client, tmp_path):
    assert_hard_kill_resume(pg_schema, brain_client, tmp_path)


@pytest.mark.postgres
@pytest.mark.usefixtures("brain_volatile_at_p11")
def test_j1_draft_read_only(brain_api_db, brain_client, tmp_path, monkeypatch):
    """Need -> four accepted conversation notes -> real READ -> checked draft.

    Reopen the host to prove the notes are replayed from canonical call/result
    pairs. Snapshot after setup, including registered spec/policy rows; only
    explicitly scoped runtime bookkeeping may change, never workflow state.
    """
    workspaces = tmp_path / "workspaces"
    pack = Path(__file__).resolve().parents[2] / "fixtures" / "research" / "pack-b14-budgets.js"
    ResearchStore(workspaces / ".platform").copy_in(pack, "610e405cf3707e32")
    document = workspaces / "t1" / "ws_draft" / "briefing.md"
    document.parent.mkdir(parents=True)
    document.write_text("Owner's existing workspace document\n", encoding="utf-8")
    temp_root = tmp_path / "isolated-temp"
    temp_root.mkdir()
    monkeypatch.setenv("TMP", str(temp_root))
    monkeypatch.setenv("TEMP", str(temp_root))
    monkeypatch.setattr(tempfile, "tempdir", None)
    app = app_name()
    settings = settings_for(brain_api_db, tmp_path, brain_client, app=app)
    monkeypatch.setenv("AGENTOGAMI_CLIENT_ID", settings.client_id)
    clock = reference.HarnessClock(datetime(2026, 10, 13, 12, tzinfo=timezone.utc))
    observer = ToolCensus()
    monkeypatch.setattr(wiring, "Composer", functools.partial(wiring.Composer, observer=observer))
    # Observe the real connector boundary without replacing any declaration,
    # parser, context or body. The full ACT composition retains its exact native
    # writes; this draft journey invokes only the nine original READ tools.
    writes, reads = [], []
    nine = {"research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
            "record_needs", "design_decision", "write_adr", "update_briefing"}
    for name, original in tuple(vars(brain_kernel).items()):
        if not isinstance(original, ToolBinding):
            continue
        if original.spec.name not in nine:
            writes.append((original.spec.name, original.spec.effect.value, original.spec.approval.kind))
            continue
        assert original.spec.effect.value == "read"
        reads.append(original.spec.name)

        def observed(binding):
            body = binding.fn

            @functools.wraps(body)
            async def call(action, ctx):
                observer.ran(binding.spec.name, authorized_action())
                return await body(action, ctx)
            return binding.model_copy(update={"fn": call})

        monkeypatch.setattr(brain_kernel, name, observed(original))
    # Governed bindings (lessons, session search) joined propose_spec/build_agent as native writes
    # and reads; the nine original READ tools and their order are unchanged.
    from clients.brain.host_states import with_p13_tools, without_p12_tools
    assert without_p12_tools(writes, key=lambda item: item[0]) == [("update_lessons", "write_idempotent", "never"),
                      ("update_knowledge_map", "write_idempotent", "never"),
                      ("update_project", "write_idempotent", "never"),   # RF-22
                      ("try_named_query", "read", "never"), ("try_connector_read", "read", "never"),   # RF-18
                      ("propose_spec", "write_idempotent", "never"),
                      ("propose_agent_ops", "write_idempotent", "never"),
                      ("get_page_selection", "read", "never"), ("suggest_pages", "read", "never"),
                      ("propose_connector", "write_idempotent", "never"),
                      ("propose_domain_tool", "write_idempotent", "never"),
                      ("brain.build_agent", "write_reconcilable", "always"),
                      ("search_sessions", "read", "never"),
                      ("improvement_step", "read", "never"),
                      ("ask_critic", "read", "never"),
                      ("record_weekly_check", "write_idempotent", "never"),
                      ("get_sample_world", "read", "never"),
                      ("propose_named_query", "write_idempotent", "never"),
                      # BF.2 (brain-first-studio §3.2): the home reads
                      ("list_my_agents", "read", "never"), ("read_inbox_summary", "read", "never"),
                      ("read_agent_quality", "read", "never"),
                      ("offer_actions", "read", "never")] + with_p13_tools([("update_checklist", "read", "never"), ("find_connection", "read", "never")])   
    # RF-22: at p11 the kernel no longer offers design_decision, write_adr and update_briefing; the fold installer adds this
    # journey's fold bindings under those names after the module's own, so they come last, in its (sorted) order.
    assert reads == ["research_read", "check_spec", "research_search", "research_compare", "research_what_is_built",
                     "record_needs", "design_decision", "update_briefing", "write_adr"]
    need = "Answer our tea shop's customer emails accurately"
    decision = "Use a simple email assistant"
    adr = "Keep the first design simple"
    briefing = "Draft an email assistant; the owner has approved no build."
    draft = dict(VALID, system_prompt="Answer the tea shop's customer emails accurately; ask when a fact is missing.",
                 research={"snapshot_id": "610e405cf3707e32", "recommendations": ["budgets.R1"]})
    script = [
        ToolCall("record_needs", {"statements": need}),
        ToolCall("design_decision", {"line": decision, "why": "Matches the client's email need",
                                     "kind": "you-said", "traces_to": "S1"}),
        ToolCall("write_adr", {"title": adr, "ladder_path": "prompt -> existing engine",
                              "decision": decision, "alternatives_rejected": "Extra tools are unnecessary",
                              "traces_to": "S1"}),
        ToolCall("update_briefing", {"body": briefing}),
        ToolCall("research_read", {"ref": "rec:budgets.R1"}),
        ToolCall("check_spec", {"draft": json.dumps(draft)}),
    ]

    async def checked_answer(sent):
        # Return the actual report received through dispatch, alongside the
        # draft, so scripted prose cannot stand in for a real check result.
        blocks = [block for message in json.loads(sent.body)["messages"]
                  for block in message.get("content", []) if isinstance(block, dict)
                  and block.get("type") == "tool_result"]
        content = blocks[-1]["content"]
        if isinstance(content, list):
            content = "".join(block.get("text", "") for block in content)
        report = json.loads(content)
        assert report["ok"] is True, report
        return Text(json.dumps({"draft": draft, "check": report}))

    active_host, committed_reads = [], []

    async def observed_at_provider():
        # Separate read connection: this sees only committed audits at the
        # actual provider boundary, before its fake response is returned.
        rows = await fetch(active_host[0], "SELECT payload FROM outbox_events WHERE client_id=:c AND type='tool.audited'",
                           c=settings.client_id)
        committed_reads.append({row["payload"]["tool_call_id"] for row in rows})
        [stamp] = await fetch(active_host[0], "SELECT clock_timestamp() AS now")
        return stamp["now"]

    first_model = CensusTransport("anthropic", [*script, checked_answer], stamp=observed_at_provider)
    replay_model = CensusTransport("anthropic", [Text("The saved draft and notes are ready for review.")])
    roots = (brain_client, workspaces, settings.artifacts_dir, Path(tempfile.gettempdir()))
    scope = Scope(client_id=settings.client_id, tenant_id="t1")
    session = "brain:ws_draft"

    async def scenario():
        async with _serving(settings, brain_client, first_model, clock=clock) as (api, kernel, host):
            active_host.append(host)
            assert kernel.spec.profile == "operator"  # 05.20: the packaged brain is the operator profile
            await eventually(lambda: _client_exported(host, settings.client_id), "setup events to be relayed")
            # An earlier test's garbage removes its temporary folder when the collector reaches it: do that now, not between the two looks
            gc.collect()
            before = [_tree(root) for root in roots], await _tables(host)
            admitted = await _start(api, session, need)
            assert admitted.status_code == 202
            first = admitted.json()["run_id"]
            await _execute(kernel, first)
            result = (await api.get(f"/api/runs/{first}", headers=_headers())).json()
            assert result["status"] == "completed"
            answer = json.loads(result["output"])
            assert answer["draft"] == draft and answer["check"]["ok"] is True
            assert answer["check"]["refusals"] == []
            assert answer["check"]["validation"]["refusals"] == []
            assert answer["check"]["composition"]["profile"] == "assist"
            tools = await tool_census(host.units, scope, first, observer)
            model = await model_census(host.units, scope, first, first_model)
            _assert_model_accounting(model, 7)
            assert [invocation.tool for invocation in tools.connector_invocations] == [call.name for call in script]
            assert len(tools.audits) == len(tools.records) == 6
            assert tools.mismatches() == []
            assert all(tools.decision(call.name) == "allow" for call in script)
            calls = [part for message in tools.messages for part in message.parts if isinstance(part, ToolCallPart)]
            returns = [part for message in tools.messages for part in message.parts if isinstance(part, ToolReturnPart)]
            assert len({call.tool_call_id for call in calls}) == 6
            assert [(part.tool_name, part.tool_call_id) for part in returns] == [
                (part.tool_name, part.tool_call_id) for part in calls]
            assert {record.audit.tool_call_id for record in tools.records.values()} == {call.tool_call_id for call in calls}
            check = json.loads(returns[-1].content)
            assert answer["check"] == check
            assert "610e405cf3707e32" in returns[-2].content
            state = brain_state(tools.messages)
            assert state.needs == f"- [S1] {need}" and state.briefing == briefing
            assert state.revision == 4 and len(state.decisions) == len(state.adrs) == 1
            assert state.opened
            # Each result is present in the next real provider request, after
            # its committed READ audit (the durable checkpoint gate).
            audits = await fetch(host, "SELECT payload FROM outbox_events WHERE run_id=:r AND type='tool.audited' ORDER BY seq", r=first)
            assert len(audits) == 6
            for index, audit in enumerate(audits, 1):
                assert audit["payload"]["tool_call_id"] in {part.tool_call_id for part in model.http_requests[index].tool_results}
                assert audit["payload"]["tool_call_id"] in committed_reads[index]
            assert [len(reads) for reads in committed_reads] == list(range(7))
            _assert_budget(tables=await _tables(host), client=settings.client_id,
                           run_id=first, requests=7, calls=6)
        # No engine or run-local state survives reopening. The next model
        # receives all four validated notes without re-executing their tools.
        async with _serving(settings, brain_client, replay_model, clock=clock) as (api, kernel, host):
            admitted = await _start(api, session, "Review the saved design")
            assert admitted.status_code == 202
            second = admitted.json()["run_id"]
            await _execute(kernel, second)
            replay = await model_census(host.units, scope, second, replay_model)
            _assert_model_accounting(replay, 1)
            replay_tools = await tool_census(host.units, scope, second, observer)
            assert replay_tools.connector_invocations == () and replay_tools.audits == ()
            assert replay_tools.mismatches() == []
            wire = json.loads(replay_model.requests[0].body)
            for saved in (need, decision, adr, briefing):
                assert saved in json.dumps(wire["messages"])
            text = "\n".join(block.get("text", "") for message in wire["messages"]
                             for block in message.get("content", []) if isinstance(block, dict))
            assert "## Conversation records" in text
            assert html.escape(state.projection(), quote=False) in text
            assert json.loads(first_model.requests[0].body)["system"] == wire["system"]
            await eventually(lambda: _client_exported(host, settings.client_id), "journey events to be relayed")
            after = [_tree(root) for root in roots], await _tables(host)
            _assert_budget(tables=after[1], client=settings.client_id,
                           run_id=second, requests=1, calls=0)
        for root, old, new in zip(roots, before[0], after[0]):
            assert _tree_changes(old, new) == [], root
        _assert_scoped_bookkeeping(before[1], after[1], settings.client_id, {first, second}, "2026-10-13")
        print("J1: draft requests=7, READ invocations/audits/tokens=6; replay requests=1, READ invocations/audits=0; settled=1280, held=0")

    run_async(scenario())
    assert open_connections(brain_api_db, app) == 0


def _assert_model_accounting(census, count):
    assert len(census.http_requests) == len(census.attempts) == count, census.summary()
    assert census.mismatches() == [], census.summary()
    assert all(attempt.actual is not None and attempt.actual.amount == 1000 and attempt.held.amount == 0
               for attempt in census.attempts)


async def _client_exported(host, client):
    # 02.03's drain condition scoped to this client's relay. Other clients in
    # the module fixture may have ended with deliberately unexported events.
    [row] = await fetch(host, "SELECT count(*) AS pending FROM outbox_events WHERE client_id=:c AND exported_at IS NULL", c=client)
    return row["pending"] == 0


def _assert_budget(*, tables, client, run_id, requests, calls):
    rows = [row for row in tables["budget_scopes"].values()
            if row["client_id"] == client and row["kind"] == "root_run" and row["key"] == run_id]
    assert len(rows) == 1
    row = rows[0]
    assert (row["tenant_id"], row["settled"], row["held"], row["model_requests"], row["tool_calls"]) == (
        "t1", 1000 * requests, 0, requests, calls)


def _assert_scoped_bookkeeping(before, after, client, runs, day):
    """02.03's named allowlist, with every changed row bound to our run/client.

    Run tables have a run id; budget rows instead require an exact known
    (tenant, kind, key, period), and daily usage rows this client's tenant.
    Never exempt an entire schema table.
    """
    changed = _changed_rows(before, after)
    assert set(changed) <= RUN_TABLES, sorted(set(changed) - RUN_TABLES)
    assert {"runs", "messages", "outbox_events"} <= set(changed)
    assert {"spec_snapshots", "policy_revisions", "artifacts"} <= set(before) - set(changed)
    budget_keys = {("t1", "root_run", run, "run") for run in runs}
    budget_keys |= {("*", "deployment", client, day), ("t1", "principal", principal_key("t1", "u1"), day)}
    for name, rows in changed.items():
        for row in rows:
            assert row["client_id"] == client, (name, row)
            if name == "budget_scopes":
                assert (row["tenant_id"], row["kind"], row["key"], row["period"]) in budget_keys, row
            elif name == "usage_daily_rollups":
                # A daily usage row has no run id: it is bound to this client and tenant, and counts settled calls only.
                assert row["tenant_id"] == "t1" and row["attempt_count"] >= 1, (name, row)
            else:
                assert row["tenant_id"] == "t1" and row["run_id"] in runs, (name, row)


@pytest.mark.postgres
@pytest.mark.usefixtures("brain_volatile_at_p11")
def test_j3_busy_session_conflict(brain_api_db, brain_client, tmp_path):
    """A busy POST writes no input/history; the same follow-up later runs once.

    Pattern from hermes-agent@0a374d167 tests/e2e/core/chaos/
    test_gateway_turn_liveness.py:run_scenario, with changes: ASGI 409 and a
    bounded fake-provider barrier rather than a gateway process or fixed sleep.
    """
    app = app_name()
    settings = settings_for(brain_api_db, tmp_path, brain_client, app=app)
    session = "brain:ws_busy_followup"
    initial = "Our tea shop needs accurate email replies"
    followup = "Continue with that tea shop design"
    first_answer = "The tea shop draft is ready for review."
    final_answer = "The same tea shop design is still ready."
    key = new_id("queued-followup")

    async def scenario():
        reached, release = asyncio.Event(), asyncio.Event()

        async def held_answer(_sent):
            reached.set()
            await asyncio.wait_for(release.wait(), 15)
            return Text(first_answer)

        first_model = CensusTransport("anthropic", [ToolCall("record_needs", {"statements": initial}), held_answer])
        second_model = CensusTransport("anthropic", [Text(final_answer)])
        first_messages = None
        scope = Scope(client_id=settings.client_id, tenant_id="t1")
        async with _serving(settings, brain_client, first_model) as (api, kernel, host):
            admitted = await _start(api, session, initial)
            assert admitted.status_code == 202
            first = admitted.json()["run_id"]
            execution = asyncio.create_task(_execute(kernel, first))
            try:
                await asyncio.wait_for(reached.wait(), 10)
                await eventually(lambda: _client_exported(host, settings.client_id), "active turn events to be relayed", timeout=10)
                before = await _tables(host)
                busy = await _start(api, session, followup, request_key=key)
                assert (busy.status_code, busy.json()) == (409, {
                    "kind": "session_busy", "active_run_id": first, "status": "running"})
                assert await _tables(host) == before, "busy follow-up changed durable input, history or bookkeeping"
                assert len(first_model.requests) == 2 and not execution.done()
                release.set()
                await asyncio.wait_for(execution, 10)
                result = (await api.get(f"/api/runs/{first}", headers=_headers())).json()
                assert (result["status"], result["output"]) == ("completed", first_answer)
                _assert_model_accounting(await model_census(host.units, scope, first, first_model), 2)
                first_messages = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=first)
            finally:
                release.set()
                if not execution.done():
                    execution.cancel()
                await asyncio.gather(execution, return_exceptions=True)
        # Reopening also rules out an in-memory transcript as the history source.
        async with _serving(settings, brain_client, second_model) as (api, kernel, host):
            response = await _start(api, session, followup, request_key=key)
            assert response.status_code == 202
            second = response.json()["run_id"]
            assert second != first
            duplicate = await _start(api, session, followup, request_key=key)
            assert duplicate.status_code == 202 and duplicate.json()["run_id"] == second
            await _execute(kernel, second)
            result = (await api.get(f"/api/runs/{second}", headers=_headers())).json()
            assert (result["status"], result["output"]) == ("completed", final_answer)
            duplicate_done = await _start(api, session, followup, request_key=key)
            assert duplicate_done.status_code == 202 and duplicate_done.json()["run_id"] == second
            assert not await kernel.runtime.claim(new_id("empty-worker"), 1)
            _assert_model_accounting(await model_census(host.units, scope, second, second_model), 1)
            runs = await fetch(host, "SELECT run_id, input, status FROM runs WHERE client_id=:c AND session_id=:s ORDER BY created_at", c=settings.client_id, s=session)
            assert runs == [{"run_id": first, "input": initial, "status": "completed"},
                            {"run_id": second, "input": followup, "status": "completed"}]
            requests = await fetch(host, "SELECT run_id FROM run_requests WHERE client_id=:c AND request_key=:k", c=settings.client_id, k=request_key_digest(key))
            assert requests == [{"run_id": second}]
            assert await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=first) == first_messages
            rows = await fetch(host, "SELECT payload FROM messages WHERE run_id=:r ORDER BY idx", r=second)
            messages = ModelMessagesTypeAdapter.validate_python([row["payload"] for row in rows])
            answers = [part.content for message in messages if isinstance(message, ModelResponse)
                       for part in message.parts if isinstance(part, TextPart)]
            assert answers == [final_answer]
            events = await fetch(host, "SELECT run_id FROM outbox_events WHERE client_id=:c AND session_id=:s AND type='run.completed'", c=settings.client_id, s=session)
            assert {row["run_id"] for row in events} == {first, second} and len(events) == 2
            wire = json.loads(second_model.requests[0].body)
            history = json.dumps(wire["messages"])
            assert initial in history and first_answer in history and f"[S1] {initial}" in history
            assert history.count(followup) == 1
            [previous_result] = CensusRequest(second_model.requests[0]).tool_results
            audits = await fetch(host, "SELECT run_id, payload FROM outbox_events WHERE client_id=:c AND session_id=:s AND type='tool.audited'",
                                 c=settings.client_id, s=session)
            assert len(audits) == 1 and audits[0]["run_id"] == first
            assert audits[0]["payload"]["tool"] == "record_needs"
            assert audits[0]["payload"]["tool_call_id"] == previous_result.tool_call_id
            assert len(first_model.requests) == 2 and len(second_model.requests) == 1
            budgets = await _tables(host)
            _assert_budget(tables=budgets, client=settings.client_id, run_id=first, requests=2, calls=1)
            _assert_budget(tables=budgets, client=settings.client_id, run_id=second, requests=1, calls=0)
            print("J3: busy=409, rejected durable mutations=0; runs=2, requests=3, READ audits=1, completions=2, settled=2400, held=0")

    run_async(scenario())
    assert open_connections(brain_api_db, app) == 0
