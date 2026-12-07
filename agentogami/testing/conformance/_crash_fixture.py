"""Private B4 destination/declared-tool fixture; real host composition, fake transport only.

Design 8.4: independent fsynced destination truth survives a killed interpreter.
Adapted from approved 04.38@00d71bb test_capability_spill_boundary.py and the
existing reference/writes.py bindings; no alternate dispatch protocol.
"""
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
import json
import os
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import select

from agentogami.contracts import AgentSpec, ApprovalNever, AuditMode, EffectClass, ToolCost, ToolOutcome
from agentogami.testing.census import ToolCensus
from agentogami.testing.fakes.connector import LookupResult
from agentogami.testing.faults import park
from agentogami.testing.reference.act import ActReferenceKernel
from agentogami.testing.reference import writes
from agentogami.kernel.state import tables

ACTIVE = ContextVar("b4-destination", default=None)
PAYLOAD = "B4-retained-result " + "durable output " * 1600


# Ported from hermes-agent@0a374d167 tests/conformance/persistence/
# test_cell5_delivery_outbox_exactly_once.py:journal_send (107-115), with changes:
# separate destination witnesses and verify the complete append (04.38@00d71bb).
def journal(path, entry):
    line = (json.dumps(entry) + "\n").encode()
    fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        assert os.write(fd, line) == len(line)
        os.fsync(fd)
    finally:
        os.close(fd)


def entries(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


async def rows(engine, table, run_id):
    async with engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(table).where(table.c.run_id == run_id))).mappings()]


class Destination:
    def __init__(self, root, effect, point, *, killing=False):
        self.root, self.effect, self.point, self.killing = Path(root), effect, point, killing
        self.engine = None
        self.run_id = None

    def record(self, file, entry):
        journal(self.root / file, {"pid": os.getpid(), **entry})

    def stop(self, point):
        if self.killing and self.point == point:
            self.record("barrier-proof", {"point": point})
            park(self.root / "barrier")
            raise AssertionError("B4 barrier was reached but worker was not killed")

    async def send(self, action):
        key = action.idempotency_key
        events = await rows(self.engine, tables.outbox_events, self.run_id)
        if self.effect == "READ":
            assert any(e["type"] == "tool.audited" and e["payload"]["tool_call_id"] == action.prepared.call_key[1]
                       for e in events), "READ body before matching audit COMMIT"
        else:
            [operation] = await rows(self.engine, tables.operations, self.run_id)
            [approval] = await rows(self.engine, tables.approvals, self.run_id)
            assert operation["status"] == "admitted" and approval["status"] == "consumed"
            assert any(e["type"] == "operation.attempt" and e["attempt_id"] == action.reservation_id for e in events)
            [hold] = [r for r in await rows(self.engine, tables.reservations, self.run_id)
                      if r["attempt_id"] == action.reservation_id]
            assert hold["status"] == "held" and hold["bound"] == 19
        minted = [e for e in entries(self.root / "tokens") if e["kind"] == "minted"][-1]
        redeemed = [e for e in entries(self.root / "tokens") if e["kind"] == "redeemed"][-1]
        assert minted["token"] == redeemed["token"]
        self.record("calls", {"kind": "send", "key": key, "op_id": action.prepared.op_id,
            "attempt_id": action.reservation_id, "token": minted["token"], "committed_before_call": True})
        for step in range(1, 3 if self.point == "F4" else 2):
            step_key = f"{key}:{step}"
            previous = entries(self.root / "effects")
            if self.effect != "WRITE_IDEMPOTENT" or not any(e["key"] == step_key for e in previous):
                self.record("effects", {"key": step_key, "step": step, "op_id": action.prepared.op_id})
            if step == 1:
                self.stop("F4")
        self.stop("F3")
        return {"key": key, "saved": True}

    async def lookup_outcome(self, key):
        assert self.effect == "WRITE_RECONCILABLE"
        events = await rows(self.engine, tables.outbox_events, self.run_id)
        attempts = sorted([e for e in events if e["type"] == "operation.attempt"], key=lambda e:e["seq"])
        [hold] = [r for r in await rows(self.engine, tables.reservations, self.run_id)
                  if r["attempt_id"] == attempts[-1]["attempt_id"]]
        assert hold["status"] == "held" and hold["bound"] == 19
        minted = [e for e in entries(self.root / "tokens") if e["kind"] == "minted"][-1]
        self.record("calls", {"kind": "lookup", "key": key, "attempt_id": attempts[-1]["attempt_id"],
            "token": minted["token"], "committed_before_call": True})
        effects = [e for e in entries(self.root / "effects") if e["key"].startswith(key + ":")]
        if self.point == "F4" and len(effects) != 2:
            return LookupResult("indeterminate")
        return LookupResult("found", {"key": key, "saved": True}) if effects else LookupResult("absent")


async def body(action, context):
    receipt = await ACTIVE.get().send(action)
    return ToolOutcome.success(receipt=receipt, model_result=PAYLOAD if ACTIVE.get().point == "F6" else "B4 stored result")


class _FixtureDestination:
    """Adapt only the crash body's service call to the F3 transport interface."""
    point = "F3"

    def __init__(self, destination):
        self.destination = destination

    async def send(self, action):
        return await self.destination.send(dict(action.prepared.args), key=action.idempotency_key)


@contextmanager
def _bind_fixture(destination):
    token = ACTIVE.set(_FixtureDestination(destination))
    try:
        # The original reconcilable lookup uses this same destination journal.
        with writes.bind(destination):
            yield
    finally:
        ACTIVE.reset(token)


def binding(effect):
    original = {"READ": writes.unsafe, "WRITE_UNSAFE": writes.unsafe,
                "WRITE_IDEMPOTENT": writes.idempotent, "WRITE_RECONCILABLE": writes.reconcilable}[effect]
    spec = original.spec.model_copy(update={"max_result_tokens": 1000, "cost": ToolCost(per_call=19)})
    if effect == "READ":
        spec = spec.model_copy(update={"name": "records.read", "effect": EffectClass.READ,
            "scopes": frozenset({"orders.read"}), "approval": ApprovalNever(),
            "audit": AuditMode.BEFORE_CALL, "cost": None, "resolve_resource": None})
    fixtures = ()
    if effect != "READ":
        [fixture] = original.fixtures
        fixtures = (replace(fixture, spec=spec, callback=body, bind=_bind_fixture),)
    return original.model_copy(update={"spec": spec, "fn": body, "fixtures": fixtures})


selected = binding("WRITE_UNSAFE")


class JournalCensus(ToolCensus):
    def __init__(self, root):
        super().__init__()
        self.root = root

    def minted(self, run_id, call_id, tool, token, digest=None):
        journal(self.root / "tokens", {"kind": "minted", "token": token, "call_id": call_id})
        super().minted(run_id, call_id, tool, token, digest)

    def redeemed(self, run_id, call_id, tool, token):
        journal(self.root / "tokens", {"kind": "redeemed", "token": token, "call_id": call_id})
        super().redeemed(run_id, call_id, tool, token)


class CrashKernel(ActReferenceKernel):
    """Reuse the existing private host driver; no new public reference facade."""
    def __init__(self, schema, root, effect, point, *, killing=False):
        super().__init__(schema)
        self.destination = Destination(root, effect, point, killing=killing)
        self.census = JournalCensus(Path(root))

    def _reference_client(self):
        client = super()._reference_client()
        raw = client.spec.model_dump(mode="json")
        raw["tools"]["modules"] = [__name__]
        raw["policy"]["approvals"] = {} if self.destination.effect == "READ" else {
            selected.spec.name: {"reviewers": {"role": "supervisor", "not_requester": True}}}
        return replace(client, spec=AgentSpec.model_validate(raw))

    @contextmanager
    def _desk(self):
        import sys
        with patch.object(sys.modules[__name__], "selected", binding(self.destination.effect)), writes.bind(self.destination):
            token = ACTIVE.set(self.destination)
            try:
                yield
            finally:
                ACTIVE.reset(token)

    def _drive(self, step):
        async def attached(host):
            self.destination.engine = host.host.engine
            return await step(host)
        return super()._drive(attached)
