"""T04.38: real F5 kill and F6 storage failure after unsafe capability/MCP writes.

Design 7.3 steps 7-8, 8.4 F5/F6, I6. This is the capability B5 leg,
not the generic 03.18 crash matrix or unresolved-operation scanner.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import sys
from contextlib import contextmanager
from dataclasses import replace
from types import ModuleType

import httpx
import pytest
from pydantic_ai.messages import ToolReturnPart

from agentogami.api import ALWAYS
from agentogami.contracts import (AgentSpec, ApprovalStatus, BlobRef,
                               CapabilityParts, EffectClass, ToolBinding, ToolOutcome, ToolSpec)
from agentogami.kernel.compose import Composer
from agentogami.kernel.dispatch import KernelToolCapability
from agentogami.testing.conformance.presentation import PresentationLost
from agentogami.testing.db import PgSchema
from agentogami.testing.fakes.capability import FakeDescriptor
from agentogami.testing.faults.harness import kill_at_barrier, park, spawn_child
from execute_harness import Call, Rig, Turn, committed, spec
from runtime_harness import RuntimeDb
from test_capability_result_limits import PAYLOAD, REF, stored_answer, wire_answers, wire_text_bytes
from test_dispatch_admission import authorize_rig, decide, write_fixture
from test_mcp_execution import NAME
from test_mcp_writes import WriteServer, write_rig
from test_runtime_spill_progress import store_of
from ask_probe_tools import Input
from agentogami.testing.reference.writes import DESTINATION

pytestmark = pytest.mark.postgres
CAP = "spill.write"
LIMIT = 2000


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/
# test_cell5_delivery_outbox_exactly_once.py:journal_send (107-114), with changes:
# separate destination-owned call/effect files; check the complete append.
def journal(path, value):
    line = (json.dumps(value) + "\n").encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        assert os.write(fd, line) == len(line)
        os.fsync(fd)
    finally:
        os.close(fd)


def entries(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


class Destination:
    """No dedupe: every send creates an effect; both witnesses survive hard kill."""

    def __init__(self, root):
        self.root = root

    async def send(self, payload, *, key):
        journal(self.root / "calls", {"kind": "send", "key": key, "payload": payload})
        journal(self.root / "effects", payload)
        return {"saved": PAYLOAD}

    async def lookup_outcome(self, key):
        journal(self.root / "calls", {"kind": "lookup", "key": key})
        raise AssertionError("a final unsafe write must never be looked up")


class JournalServer(WriteServer):
    async def handle_async_request(self, request):
        if request.method == "POST":
            body = json.loads(await request.aread())
            if body.get("method") == "tools/call":
                journal(self.journal_root / "physical", body["params"])
        return await super().handle_async_request(request)


def setup(db, monkeypatch, root, kind, *, client_id=None, session_id=None):
    root.mkdir(parents=True, exist_ok=True)
    destination = Destination(root)
    server = None
    if kind == "mcp":
        server = JournalServer("write_unsafe")
        server.journal_root = root
        server.destination = destination  # no intentional lost response
        rig, _ = write_rig(db, monkeypatch, server, "write_unsafe")
        raw = rig.agent.model_dump(mode="json")
        raw["mcp"]["fixture"]["allow"]["echo"]["max_result_tokens"] = LIMIT
        rig.agent = AgentSpec.model_validate(raw)
        # Reuse test_mcp_writes._certify_mcp's transport-only fixture pattern.
        # The declaration/callback come from this exact registered MCP toolset.
        from agentogami.kernel.compose import composer as module
        register = module.register_mcp_tools

        def registered(registry, servers, *, toolsets, **options):
            declarations = register(registry, servers, toolsets=toolsets, **options)
            declaration = next(item for item in declarations if item.name == NAME)
            toolset = toolsets["fixture"]

            @contextmanager
            def bind(transport):
                previous = server.destination
                server.destination = transport
                try:
                    yield
                finally:
                    server.destination = previous
            fixture = write_fixture(declaration, toolset.call_tool, {"key": "one"}, "fixture:one", {"key": "one"})
            toolset.fixtures = (replace(fixture, bind=bind,
                principal=fixture.principal.model_copy(update={"scopes": rig.scopes})),)
            return declarations
        monkeypatch.setattr(module, "register_mcp_tools", registered)
    else:
        async def body(action, context):
            journal(root / "physical", {"tool": CAP})
            transport = DESTINATION.get() if DESTINATION.get() is not None else destination
            receipt = await transport.send(dict(action.prepared.args), key=action.idempotency_key)
            return ToolOutcome.success(receipt=receipt, model_result=PAYLOAD)

        class Descriptor(FakeDescriptor):
            def build(self, ctx):
                declaration = ToolSpec(name=CAP, version="1", input_model=Input,
                    effect=EffectClass.WRITE_UNSAFE, approval=ALWAYS,
                    scopes=frozenset({"tools.write"}), untrusted=True,
                    resolve_resource=lambda args, context: "spill:" + args.key,
                    max_result_tokens=LIMIT)
                fixture = write_fixture(declaration, body, {"key": "one"}, "spill:one", {"key": "one"})
                return CapabilityParts(tools=(ToolBinding(spec=declaration, fn=body),), fixtures=(fixture,))

        module = ModuleType("spill_boundary_fixture")
        module.descriptor = Descriptor("spill-boundary")
        monkeypatch.setitem(sys.modules, module.__name__, module)
        original = Composer.__init__

        def configured(self, **kwargs):
            original(self, **{**kwargs, "catalog": {"spill-boundary": "spill_boundary_fixture:descriptor"},
                              "client_root": root})

        monkeypatch.setattr(Composer, "__init__", configured)
        raw = spec(tools=(), profile="act").model_dump(mode="json")
        raw["capabilities"] = {"spill-boundary": {}}
        raw["policy"]["approvals"] = {CAP: {"reviewers": {"role": "supervisor", "not_requester": True}}}
        rig = Rig(db, [Turn(calls=(Call(CAP, {"key": "one"}),)), Turn(text="done")],
                  tools=(), agent=AgentSpec.model_validate(raw),
                  allowed_tools=frozenset({CAP}), scopes=frozenset({"tools.write"}))
        authorize_rig(rig, monkeypatch)
    if client_id is not None:
        rig.client_id, rig.session_id = client_id, session_id
    return rig, server, store_of(rig, root / "artifacts")


@pytest.mark.parametrize("kind", ["capability", "mcp"])
def test_spill_boundary_original_callback_fixture_certifies_unsafe_reply_loss(pg_schema, monkeypatch, tmp_path, kind):
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.conformance.composition import assembled, migrate
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.reference.writes import fixture_client

    original_constructor = Composer.__init__
    rig, server, _ = setup(RuntimeDb(pg_schema), monkeypatch, tmp_path, kind)
    # Certification uses the real host's current identity/approval authority,
    # rather than the standalone Rig's client-specific admission-test adapter.
    def certified(self, **kwargs):
        if kind == "capability":
            kwargs = {**kwargs, "catalog": {"spill-boundary": "spill_boundary_fixture:descriptor"},
                      "client_root": tmp_path}
        original_constructor(self, **kwargs)
    monkeypatch.setattr(Composer, "__init__", certified)
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw["tools"]["modules"] = []
    raw["capabilities"] = rig.agent.model_dump(mode="json")["capabilities"]
    raw["mcp"] = rig.agent.model_dump(mode="json")["mcp"]
    raw["policy"]["approvals"] = rig.agent.model_dump(mode="json")["policy"]["approvals"]
    deployment = client.deploy.model_dump(mode="json")
    deployment["identity"]["tokens"][0]["scopes"] = sorted(rig.scopes)
    if kind == "mcp":
        deployment["mcp"] = rig.deploy.model_dump(mode="json")["mcp"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deployment))
    if kind == "capability":
        # The Composer is forced to tmp_path (above) so the fixture descriptor resolves; the certification
        # asserts the runtime keeps the composition's own client root, so the client must be rooted there too.
        client = replace(client, root=tmp_path)
    migrate(pg_schema)
    with assembled(client, pg_schema) as composition:
        [fixture] = registered_fixtures(composition)
        assert fixture.spec.name == (NAME if kind == "mcp" else CAP)
        assert fixture.spec.max_result_tokens == LIMIT and fixture.spec.effect is EffectClass.WRITE_UNSAFE
        proof = lost_response(composition, pg_schema, fixture)
    assert checked_evidence(proof) and proof.calls == ("send",) and proof.effects == 1
    assert proof.mode == "WRITE_UNSAFE" and proof.status == "unknown" and proof.result_status == "needs_reconciliation"
    assert len(proof.attempt_ids) == len(entries(tmp_path / "physical")) == 1
    assert entries(tmp_path / "effects") == [], "certification must substitute only the original callback's transport"


def begin(rig, server, store):
    async def before(lease):
        if server is not None:
            server.run_id, server.engine = lease.run_id, rig.probe.engine
    first = rig.execute(artifacts=store, before_execute=before)
    assert first.error is None
    run_id = first.lease.run_id
    assert rig.result(run_id).status.value == "waiting_approval"
    decide(rig, run_id, ApprovalStatus.APPROVED)
    return run_id


def resume(rig, server, store, run_id, *, recover=False):
    if recover:
        rig.clock.advance(31)  # existing runtime lease is 30s; no sleeps or row edits

    async def go(engine):
        async with httpx.AsyncClient(transport=rig.census) as client:
            runtime = await rig.wired(engine, client, artifacts=store)
            if server is not None:
                server.run_id, server.engine = run_id, engine
            if recover:
                assert (await runtime.recover(run_id)).value == "interrupted"
                assert await runtime.claim("not-resumed", 1) == []
            await runtime.resume(run_id, rig.principal())
            [lease] = await runtime.claim("spill-boundary-worker", 1)
            await runtime.execute(lease)
    rig.db.run(go)


async def committed_outcome(rig, run_id):
    [operation] = await committed(rig.probe.engine,
        "SELECT * FROM operations WHERE run_id=:r", {"r": run_id})
    events = await committed(rig.probe.engine,
        "SELECT type FROM outbox_events WHERE run_id=:r", {"r": run_id})
    assert operation["status"] == "succeeded", "presentation ran before outcome COMMIT"
    assert [e["type"] for e in events].count("operation.outcome") == 1
    assert not operation["receipt"]["omitted"]
    return operation


def snapshot(rig, run_id):
    return {table: rig.db.rows(table, "run_id=:r", {"r": run_id})
            for table in ("operations", "approvals")}


def once(rig, run_id, root):
    assert len(entries(root / "effects")) == len(entries(root / "physical")) == 1
    [call] = entries(root / "calls")
    assert call["kind"] == "send"
    [operation] = rig.db.rows("operations", "run_id=:r", {"r": run_id})
    assert call["key"] == operation["idempotency_key"]
    assert operation["receipt"]["model_result"] == ({"saved": PAYLOAD} if operation["tool"] == NAME else PAYLOAD)
    assert operation["receipt"]["omitted"] == {}
    events = [event["type"] for event in rig.events(run_id)]
    assert events.count("operation.attempt") == events.count("operation.outcome") == 1
    [approval] = rig.db.rows("approvals", "run_id=:r", {"r": run_id})
    assert approval["status"] == "consumed"
    assert rig.counted(run_id) == 1


def verify_spill(rig, run_id, store, before, kind):
    assert rig.result(run_id).status.value == "completed"
    assert snapshot(rig, run_id) == before, "presentation rewrote final outcome/receipt or consumed approval again"
    shown = stored_answer(rig, run_id)
    [ref] = REF.findall(shown)
    [row] = rig.db.rows("artifacts", "run_id=:r", {"r": run_id})
    assert ref == row["artifact_id"]
    principal = rig.principal()
    assert (row["client_id"], row["tenant_id"], row["owner"], row["tool_call_id"]) == (
        rig.client_id, principal.tenant_id, principal.subject_id, "toolu_0_0")
    # read_artifact derives the producing authority from this persisted index,
    # not from the model-facing reference. Its scope/refusal matrix is T04.37.
    [source] = rig.db.rows("message_tool_calls", "run_id=:r AND tool_call_id=:c",
                          {"r": run_id, "c": row["tool_call_id"]})
    assert source["tool_name"] == (NAME if kind == "mcp" else CAP)
    async def read(engine):
        return await store.open(BlobRef(name=row["name"], sha256=row["sha256"], size=row["size"]))
    data = rig.db.run(read)
    retained = before["operations"][0]["receipt"]["model_result"]
    # MCP retains its JSON structured response; native retains the exact string.
    assert (json.loads(data) == retained if kind == "mcp" else data == retained.encode())
    assert row["sha256"] == hashlib.sha256(data).hexdigest() and row["size"] == len(data)
    [event] = [event for event in rig.events(run_id) if event["type"] == "artifact.stored"]
    assert event["payload"]["artifact_id"] == ref
    [wire] = wire_answers(rig)
    assert wire_text_bytes(wire) <= LIMIT
    visible = json.dumps(wire)
    assert "untrusted_tool_result" in visible and (NAME if kind == "mcp" else CAP) in visible
    assert ref in visible and "HEAD-0436" in visible and "TAIL-0436" in visible
    assert "MIDDLE-0436" not in visible


def continuation(rig, run_id, store):
    async def check(sent):
        rows = await committed(rig.probe.engine,
            "SELECT * FROM artifacts WHERE run_id=:r", {"r": run_id})
        [row] = rows
        events = await committed(rig.probe.engine,
            "SELECT type FROM outbox_events WHERE run_id=:r AND type='artifact.stored'", {"r": run_id})
        assert len(events) == 1 and row["artifact_id"] in sent.body.decode()
        data = await store.open(BlobRef(name=row["name"], sha256=row["sha256"], size=row["size"]))
        assert hashlib.sha256(data).hexdigest() == row["sha256"]
        return Turn(text="done")
    rig.census._turns.clear()
    rig.census._turns.append(check)


def child_main():
    from sqlalchemy.engine import make_url
    import agentogami
    assert Path(agentogami.__file__).resolve().parents[1] == Path.cwd()
    db = RuntimeDb(PgSchema(os.environ["SPILL_SCHEMA"], make_url(os.environ["SPILL_URL"])))
    root = Path(os.environ["SPILL_ROOT"])
    with pytest.MonkeyPatch.context() as patch:
        # Reuse the suite's network guard in the standalone child too.
        import importlib.util
        source = Path.cwd() / "tests/conftest.py"
        definition = importlib.util.spec_from_file_location("spill_network_guard", source)
        guard = importlib.util.module_from_spec(definition)
        definition.loader.exec_module(guard)
        guard._block_external_network.__wrapped__(patch)
        rig, server, store = setup(db, patch, root, os.environ["SPILL_KIND"],
            client_id=os.environ["SPILL_CLIENT"], session_id=os.environ["SPILL_SESSION"])
        run_id = os.environ["SPILL_RUN"]
        async def present(self, deps, call_id, value, declaration):
            await committed_outcome(rig, run_id)
            assert not rig.census.requests, "continuation was reached before the F5 kill"
            journal(root / "barrier-proof", {"run_id": run_id, "pid": os.getpid()})
            park(root / "barrier")
            raise AssertionError("F5 worker was never killed")
        patch.setattr(KernelToolCapability, "_present", present)
        resume(rig, server, store, run_id)


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["capability", "mcp"])
def test_spill_after_outcome_commit(runtime_db, monkeypatch, tmp_path, kind):
    rig, server, store = setup(runtime_db, monkeypatch, tmp_path, kind)
    run_id = begin(rig, server, store)
    # A full SDK traceback can fill the child's pipe before it exits on Windows.
    # Keep the harness's early-exit diagnostic bounded; successful children still
    # park and must be killed by the real harness (no exception simulates F5).
    script = """import sys
sys.path.insert(0, 'tests/kernel/runtime')
try:
    from test_capability_spill_boundary import child_main
    child_main()
except BaseException as error:
    print(type(error).__name__ + ': ' + str(error)[:500], file=sys.stderr, flush=True)
    raise SystemExit(2)
"""
    child = spawn_child(script, env={
        "SPILL_SCHEMA": runtime_db.schema.name,
        "SPILL_URL": runtime_db.schema.url.render_as_string(hide_password=False),
        "SPILL_ROOT": str(tmp_path), "SPILL_KIND": kind, "SPILL_CLIENT": rig.client_id,
        "SPILL_SESSION": rig.session_id, "SPILL_RUN": run_id})
    kill_at_barrier(child, tmp_path / "barrier", what="04.38 outcome COMMIT before spill")
    [proof] = entries(tmp_path / "barrier-proof")
    assert proof["run_id"] == run_id and proof["pid"] != os.getpid()
    before = snapshot(rig, run_id)
    assert runtime_db.run_row(run_id)["status"] == "running"
    assert runtime_db.rows("artifacts", "run_id=:r", {"r": run_id}) == []
    assert not any(isinstance(part, ToolReturnPart) for message in rig.stored(run_id) for part in message.parts)
    assert len(rig.census.requests) == 1
    once(rig, run_id, tmp_path)
    continuation(rig, run_id, store)
    resume(rig, server, store, run_id, recover=True)
    verify_spill(rig, run_id, store, before, kind)
    once(rig, run_id, tmp_path)


@pytest.mark.parametrize("kind", ["capability", "mcp"])
def test_spill_failure_never_reexecutes(runtime_db, monkeypatch, tmp_path, kind):
    # Separate histories: actual fallback at the provider, then loss before the
    # checkpoint so the committed receipt must be presented again on recovery.
    for lose_presentation in (False, True):
        with monkeypatch.context() as patch:
            root = tmp_path / str(lose_presentation)
            rig, server, store = setup(runtime_db, patch, root, kind)
            run_id = begin(rig, server, store)
            observed, fallbacks = [], []
            original_put = type(store).put
            original_present = KernelToolCapability._present

            async def fail_put(self, scope, data, media_type):
                observed.append(await committed_outcome(rig, run_id))
                raise OSError("04.38 artifact storage unavailable")

            async def present(self, deps, call_id, value, declaration):
                shown = await original_present(self, deps, call_id, value, declaration)
                assert "Full output could not be saved" in shown
                assert not REF.findall(shown) and "<persisted-output>" not in shown
                fallbacks.append(shown)
                if lose_presentation:
                    raise PresentationLost()
                return shown

            patch.setattr(type(store), "put", fail_put)
            patch.setattr(KernelToolCapability, "_present", present)
            if lose_presentation:
                with pytest.raises(PresentationLost):
                    resume(rig, server, store, run_id)
            else:
                resume(rig, server, store, run_id)
            assert len(observed) == len(fallbacks) == 1
            before = snapshot(rig, run_id)
            assert before["operations"] == observed
            assert runtime_db.rows("artifacts", "run_id=:r", {"r": run_id}) == []
            assert not [event for event in rig.events(run_id) if event["type"] == "artifact.stored"]
            once(rig, run_id, root)
            if not lose_presentation:
                assert rig.result(run_id).status.value == "completed"
                [wire] = wire_answers(rig)
                assert wire_text_bytes(wire) <= LIMIT
                visible = json.dumps(wire)
                assert "untrusted_tool_result" in visible and "Full output could not be saved" in visible
                assert (NAME if kind == "mcp" else CAP) in visible
                assert "HEAD-0436" in visible and "TAIL-0436" in visible and "MIDDLE-0436" not in visible
                assert "<persisted-output>" not in visible and "Full output saved to:" not in visible
            else:
                assert len(rig.census.requests) == 1
                patch.setattr(type(store), "put", original_put)
                patch.setattr(KernelToolCapability, "_present", original_present)
                continuation(rig, run_id, store)
                resume(rig, server, store, run_id, recover=True)
                verify_spill(rig, run_id, store, before, kind)
                once(rig, run_id, root)
