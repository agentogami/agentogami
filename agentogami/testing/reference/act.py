"""03.07 B1 / 03.10 B2 act composition and real process driver (design 7.4/13.3)."""

import json
import weakref
from contextlib import contextmanager
from dataclasses import dataclass, replace

import httpx
from sqlalchemy import select, update

from agentogami.adapters.secrets import variable_for
from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import AgentSpec, Approval, SecretRef, TERMINAL_RUN_STATUSES
from agentogami.hosts.api import create_app
from agentogami.hosts.auth import authenticator_for
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.state import tables
from agentogami.testing.faults.harness import PACKAGE_ROOT, kill_and_reap, spawn_child, wait_for
from agentogami.testing.reference.harness import (
    ReferenceKernel, WORKER_SCRIPT, FAKE_KEY, KEY_VARIABLE,
)
from agentogami.testing.red_board import NotBuilt

PROFILE_VAR = "AGENTOGAMI_REFERENCE_PROFILE"
REVOKED_VAR = "AGENTOGAMI_REFERENCE_REVOKED"
VERSION_VAR = "AGENTOGAMI_REFERENCE_REFUND_VERSION"
REVIEWER_TOKEN = "reference-reviewer-0123456789abcdef"
REQUESTER_TOKEN = "reference-requester-0123456789abcdef"
ACT_SECRETS = {
    KEY_VARIABLE: FAKE_KEY,
    variable_for(SecretRef(secret="reference/dev/requester")): REQUESTER_TOKEN,
    variable_for(SecretRef(secret="reference/dev/reviewer")): REVIEWER_TOKEN,
}


def act_client(client, *, revoked=None):
    """Same offline deploy, with a declared refund and host-owned identities."""
    spec = client.spec.model_dump(mode="json")
    spec.update(profile="act", name="reference-refunds")
    spec["tools"]["modules"] = ["agentogami.testing.reference.refund_tools", "agentogami.testing.reference.client.orders"]
    spec["policy"]["approvals"] = {"refund_order": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"] = {"tokens": [
        {"token": {"secret": "reference/dev/requester"}, "account": "t1", "user": "u1",
         "scopes": ["orders.read", "orders.write"]},
        {"token": {"secret": "reference/dev/reviewer"}, "account": "t1", "user": "reviewer-1",
         "roles": ["supervisor"]},
    ]}
    # A new host reads current trusted deployment membership. Retain the
    # token so authentication still succeeds; losing scopes/roles must refuse.
    if revoked == "requester":
        deploy["identity"]["tokens"][0]["scopes"] = ["orders.read"]
    elif revoked == "reviewer":
        deploy["identity"]["tokens"][1]["roles"] = []
    return replace(client, spec=AgentSpec.model_validate(spec), deploy=DeploySpec.model_validate(deploy))


@contextmanager
def refund_version(version):
    """An actual replacement ToolSpec in the composed registry, in each host."""
    from agentogami.testing.reference import refund_tools as refunds
    original = refunds.refund_order
    declaration = original.spec.model_copy(update={"version": version})
    # A version-only replacement retains the callback and its exact transport,
    # typed arguments, effect and resource/payload mapping from the proven fixture.
    refunds.refund_order = original.model_copy(update={"spec": declaration,
        "fixtures": tuple(replace(fixture, spec=declaration)
                          if fixture.spec == original.spec and fixture.callback is original.fn else fixture
                          for fixture in original.fixtures)})
    try:
        yield
    finally:
        refunds.refund_order = original


@dataclass(frozen=True)
class ApprovalOperation:
    status: str
    dispatch_token_checked: bool
    admission_observed_before_effect: bool
    approval_status: str
    attempts: int


class ActReferenceKernel(ReferenceKernel):
    """Real worker processes; decisions use the authenticated host route."""

    def __init__(self, schema, *, progress_crash=None, **options):
        later = {
            "connector": "03.14", "lose_response": "03.14", "auto_approve": "03.14",
            "present_failure": "03.17", "effect_class": "03.18", "snapshot": "03.27",
            "release": "03.27", "slow_write": "03.20", "keyless_write_tool": "03.20",
            "read_needs_approval": "03.21", "execute_backend": "03.22",
        }
        for option, owner in later.items():
            if option in options:
                raise NotBuilt(owner, f"reference act option {option}")
        super().__init__(schema, **options)
        self.principal = self.principal.model_copy(update={"scopes": frozenset({"orders.read", "orders.write"})})
        self.progress_crash = progress_crash
        self._child = None
        self._restarts = 0
        self._decision_revisions = {}
        self.revoked = None
        self.tool_version = "1"

    def _reference_client(self):
        return act_client(super()._reference_client(), revoked=self.revoked)

    @contextmanager
    def _desk(self):
        with refund_version(self.tool_version), super()._desk():
            yield

    def _worker_environ(self, barrier):
        env = super()._worker_environ(barrier)
        env[REVOKED_VAR] = self.revoked or ""
        env[VERSION_VAR] = self.tool_version
        return env

    def _secrets(self):
        return EnvSecretResolver(ACT_SECRETS)

    def start(self, *args, **kwargs):
        run = super().start(*args, **kwargs)
        self.restart_worker()
        return run

    def restart_worker(self):
        assert self._child is None
        self._restarts += 1
        barrier = self._dir / f"worker-{self._restarts}"
        env = self._worker_environ(barrier)
        env.update(ACT_SECRETS)
        env[PROFILE_VAR] = "act"
        env["AGENTOGAMI_REFERENCE_PROGRESS_CRASH"] = self.progress_crash or ""
        self._progress_barrier = barrier.with_name(barrier.name + ".progress")
        self._child = spawn_child(WORKER_SCRIPT, env=env, cwd=PACKAGE_ROOT)
        self._child_cleanup = weakref.finalize(self, kill_and_reap, self._child)
        ready = barrier.with_name(barrier.name + ".ready")
        wait_for(ready.exists, what="restarted worker's first committed claim", child=self._child)

    def kill_worker(self, **kwargs):
        assert self._child is not None and self._child.poll() is None
        child, self._child = self._child, None
        self._child_cleanup()
        return child.returncode

    def close(self):
        if self._child is not None:
            self._child = None
            self._child_cleanup()

    def wait(self, run_id):
        def settled():
            async def read(engine):
                async with engine.connect() as conn:
                    status = (await conn.execute(select(tables.runs.c.status).where(
                        tables.runs.c.run_id == run_id))).scalar_one()
                    pending = (await conn.execute(select(tables.approvals.c.approval_id).where(
                        tables.approvals.c.run_id == run_id, tables.approvals.c.status == "pending"))).first()
                    return status in {s.value for s in TERMINAL_RUN_STATUSES} or (
                        status == "waiting_approval" and pending is not None)
            return self._on_store(read)
        wait_for(settled, what="committed waiting or terminal run", child=self._child)
        return self._drive(lambda kernel: kernel.runtime.result(run_id, self.principal))

    def decide(self, approval_id, decision, *, reviewer, resume=True):
        response = self.decision_response(approval_id, decision, reviewer=reviewer, resume=resume)
        assert response.status_code == 200, response.text

    def decision_response(self, approval_id, decision="approved", *, reviewer="reviewer-1", resume=True,
                          extra=None):
        """Use the real route, optionally losing its after-COMMIT notification.

        UOW logs an after-COMMIT hook failure without undoing its committed
        decision. Prove that the fault ran and independently read that decision.
        """
        assert reviewer in {"reviewer-1", "u1"} and decision == "approved"
        # The reviewer submits the revision it first saw, including on a stale
        # double click. Reading through the store avoids a list call hiding rows
        # whose expiry/authority has changed since that view.
        revision = self._decision_revisions.setdefault(approval_id, self.approval(approval_id).revision)
        notifications = []
        async def post(kernel):
            if not resume:
                async def notification_lost(*args):
                    notifications.append("lost")
                    raise RuntimeError("test: approval notification lost after COMMIT")
                kernel.runtime.approvals_decided = notification_lost
            app = create_app(kernel, await authenticator_for(kernel))
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, raise_app_exceptions=False),
                                         base_url="http://test") as client:
                token = REVIEWER_TOKEN if reviewer == "reviewer-1" else REQUESTER_TOKEN
                headers = {"Authorization": f"Bearer {token}"}
                return await client.post(f"/api/approvals/{approval_id}", headers=headers,
                    json={"decision": "approve", "revision": revision, **(extra or {})})
        response = self._drive(post)
        if not resume and response.status_code == 200:
            assert notifications == ["lost"], "after-COMMIT notification fault was never reached"
            stored = self.approval(approval_id)
            assert stored.status.value == "approved" and stored.revision == revision + 1
        return response

    def approval(self, approval_id):
        async def read(engine):
            async with engine.connect() as conn:
                row = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.approval_id == approval_id,
                    tables.approvals.c.client_id == self.client_id))).mappings().one()
                return Approval.model_validate({name: row[name] for name in Approval.model_fields})
        return self._on_store(read)

    def tamper(self, field, approval_id):
        """Attack durable bindings through real SQL, never a repository double."""
        approval = self.approval(approval_id)
        if field in {"requester", "reviewer"}:
            self.revoked = field
            return
        if field == "version":
            self.tool_version = "2"
            return
        changes = {
            "args": (tables.operations, {"args": {"order_id": "o-2"}}),
            "expiry": (tables.approvals, {"expires_at": self.clock()}),
        }
        table, values = changes[field]
        async def change(engine):
            async with engine.begin() as conn:
                await conn.execute(update(table).where(table.c.op_id == approval.op_id,
                    table.c.client_id == self.client_id).values(**values))
        self._on_store(change)

    # Ported from hermes-agent@0a374d167 tests/conformance/persistence/
    # test_cell2_consume_once.py:test_exactly_one_claimant_wins (50-91), with changes:
    # two real host/runtime workers, Postgres and an independent destination log.
    def resume_from_two_processes(self, run_id):
        from agentogami.testing.reference.binding_worker import SCRIPT
        children = []
        reports = []
        release = self._dir / "resume-go"
        claim_release = self._dir / "claim-go"
        try:
            for index in range(2):
                barrier = self._dir / f"resumer-{index}"
                env = self._worker_environ(barrier)
                env.update(ACT_SECRETS)
                env.update({"AGENTOGAMI_REFERENCE_RUN": run_id,
                            "AGENTOGAMI_REFERENCE_RESUME_GO": str(release),
                            "AGENTOGAMI_REFERENCE_CLAIM_GO": str(claim_release)})
                child = spawn_child(SCRIPT, env=env, cwd=PACKAGE_ROOT)
                children.append(child)
                reports.append(barrier)
            for child, barrier in zip(children, reports):
                wait_for(lambda: barrier.with_suffix(".ready").exists(),
                         what="each independent worker at resume barrier", child=child)
            release.touch()
            for child, barrier in zip(children, reports):
                wait_for(lambda: barrier.with_suffix(".resumed").exists(),
                         what="each worker resumed before either can claim", child=child)
            claim_release.touch()
            results = [child.communicate(timeout=60) for child in children]
            codes = [child.returncode for child in children]
            assert sorted(codes) == [0, 10], (codes, [error.decode(errors="replace") for _, error in results])
            records = [json.loads(barrier.with_suffix(".result").read_text(encoding="utf-8")) for barrier in reports]
            assert len({row["pid"] for row in records}) == 2
            assert sorted(row["claimed"] for row in records) == [0, 1]
            return records
        finally:
            for child in children:
                kill_and_reap(child)

    def request_resume(self, run_id):
        self._drive(lambda kernel: kernel.runtime.resume(run_id, self.principal))

    def wait_at_progress_crash(self):
        wait_for(self._progress_barrier.exists, what=self.progress_crash, child=self._child)

    def progress_state(self, run_id):
        async def read(engine):
            async with engine.connect() as conn:
                stop = (await conn.execute(select(tables.runs.c.stop_reason).where(
                    tables.runs.c.run_id == run_id))).scalar_one()
                row = (await conn.execute(select(tables.budget_scopes).where(
                    tables.budget_scopes.c.key == run_id,
                    tables.budget_scopes.c.kind == "root_run"))).mappings().one()
                operation = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().one()
                approval = (await conn.execute(select(tables.approvals.c.status).where(
                    tables.approvals.c.approval_id == operation["approval_id"]))).scalar_one()
                return {"stop_reason": stop, "fingerprints": row["recent_fingerprints"],
                    "tool_calls": row["tool_calls"], "approval_status": approval,
                    "operation_status": operation["status"]}
        return self._on_store(read)

    def effects(self, tool="refund_order"):
        return sum(row.get("tool") == tool for row in self._effects_rows())

    def _effects_rows(self):
        return [] if not self._effects.exists() else [
            json.loads(line) for line in self._effects.read_text(encoding="utf-8").splitlines()]

    def operations(self, run_id):
        async def read(engine):
            async with engine.connect() as conn:
                ops = (await conn.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().all()
                approvals = (await conn.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id == run_id))).mappings().all()
                events = (await conn.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id,
                    tables.outbox_events.c.type == "operation.attempt"))).mappings().all()
            result = []
            for op in ops:
                effects = [e for e in self._effects_rows() if e["op_id"] == op["op_id"]]
                approval = next(a for a in approvals if a["approval_id"] == op["approval_id"])
                result.append(ApprovalOperation(op["status"], len(effects) == 1 and effects[0]["both_guards"],
                    len(effects) == 1 and effects[0]["admission_observed"], approval["status"],
                    sum(e["op_id"] == op["op_id"] for e in events)))
            return tuple(result)
        return self._on_store(read)
