"""Offline fixture actors certify tools; they never authorize a deployment.

Keep the selected shipped Brain spec, policy, callback and files unchanged.
Hermes's F3 journal observes committed effects; reference's owned identity lookup
requires the actual trusted actor, rather than trusting a supplied principal.
"""
from contextlib import asynccontextmanager, contextmanager
from dataclasses import replace
import json
from pathlib import Path

import pytest
from sqlalchemy import select

from agentogami.contracts import NotFound
from agentogami.hosts.client import load_client
from agentogami.kernel.compose import IdentitySpec
from agentogami.kernel.state import tables
from agentogami.testing import brain_build, brain_proposal
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
from agentogami.testing.reference.harness import ReferenceKernel

BRAIN = Path(__file__).resolve().parents[2] / "clients" / "brain"


@pytest.fixture
def native_brain_operator_sandbox(monkeypatch, tmp_path):
    """Supply the shipped operator's real inert host binding; never execute code."""
    from agentogami.adapters.sandbox_runner import DockerSandboxRunner
    from agentogami.hosts.task_sandbox import configured_task_sandbox
    from agentogami.testing import lost_response as driver
    from agentogami.testing.conformance import composition
    from agentogami.testing.reference import harness

    # Same explicit pinned configuration as clients/brain/test_asgi_brain.py.
    digest = "sha256:e41613d42d4891e4930f79523f93f81bbc7632584ec65e36ab055f41a800b41e"
    config = tmp_path / "task-sandbox.json"
    config.write_text(json.dumps({"image_digest": digest, "image": "python@" + digest,
        "staging_root": str(tmp_path), "limits": {"cpus": 1.0, "memory_bytes": 64 * 1024 * 1024,
            "max_processes": 24, "wall_time_s": 20.0, "output_bytes": 4096},
        "scratch_quota_bytes": 5 * 1024 * 1024, "manifest_limit_bytes": 65536,
        "sandbox_python": "python"}), encoding="utf-8")
    sandbox = configured_task_sandbox({"AGENTOGAMI_TASK_SANDBOX_CONFIG": str(config)})
    compose, open_kernel = composition.Composer, harness.open_kernel
    assert driver.open_kernel is open_kernel

    def composer(**kwargs):
        assert kwargs.get("execution") is None and kwargs.get("_task_execution_binding") is None

        def bound(service):
            return sandbox.bind(units=kwargs["units"], fence=kwargs["fence"],
                artifacts=kwargs["_task_artifacts"]._raw, clock=None if service is None else service.clock,
                execution_scope=service, environment=kwargs["deploy"].environment)

        return compose(**kwargs, execution=bound(None), _task_execution_binding=bound)

    @asynccontextmanager
    async def opened(*args, **kwargs):
        assert kwargs.get("_task_sandbox") is None
        from agentogami.hosts.product import ProductServices
        kwargs.setdefault("products", ProductServices(tmp_path / "native-products"))
        async with open_kernel(*args, **kwargs, _task_sandbox=sandbox) as kernel:
            yield kernel

    async def never_execute(*args, **kwargs):
        pytest.fail("native brain identity certification must not launch a sandbox")

    monkeypatch.setattr(composition, "Composer", composer)
    monkeypatch.setattr(harness, "open_kernel", opened)
    monkeypatch.setattr(driver, "open_kernel", opened)
    monkeypatch.setattr(DockerSandboxRunner, "run", never_execute)


def _observe_runtime(monkeypatch):
    """Read committed rows around the unchanged driver; never substitute results."""
    observations = []
    drive = ReferenceKernel._drive

    def observed(self, step):
        async def capture(kernel):
            try:
                return await step(kernel)
            finally:
                record = {"client": kernel.client}
                async with kernel.host.engine.connect() as connection:
                    for name in ("operations", "approvals", "outbox_events"):
                        table = getattr(tables, name)
                        record[name] = [dict(row) for row in (await connection.execute(
                            select(table).where(table.c.client_id == self.client_id))).mappings()]
                observations.append(record)
        return drive(self, capture)
    monkeypatch.setattr(ReferenceKernel, "_drive", observed)
    return observations


def _unchanged_except_fixture_actors(actual, selected):
    assert actual.root == selected.root and actual.env == selected.env
    # The kernel runs the SELECTED client's spec. The one change the reference harness makes to it: a chat role's fallback links on
    # another wire than the scripted anthropic one are not run (`reference.harness._scripted_wire_chains`; the brain's GPT links,
    # ). A client with no such link is served the very same object; for the brain only those links differ, which is
    # rebuilt here from the selected spec, not taken from the harness.
    from agentogami.testing.reference.harness import cross_wire_links
    dropped = cross_wire_links(selected)
    if not dropped:
        assert actual.spec is selected.spec
    else:
        expected = selected.spec.model_dump(mode="json")
        for role, refs in dropped.items():
            assert refs and set(refs) <= set(expected["models"][role]["fallback"])
            expected["models"][role]["fallback"] = [ref for ref in expected["models"][role]["fallback"] if ref not in refs]
        assert actual.spec.model_dump(mode="json") == expected
        from dataclasses import replace
        assert actual.spec != selected.spec and cross_wire_links(replace(selected, spec=actual.spec)) == {}
    assert actual.deploy.model_copy(update={"identity": selected.deploy.identity}) == selected.deploy


def test_native_brain_fixture_actors_are_explicit_and_minimal():
    with brain_build.setup() as build, brain_proposal.setup() as proposal:
        requester, reviewer = build.identity.tokens
        assert (requester.account, requester.user, requester.kind.value, requester.scopes, requester.roles) == (
            "t1", "u1", "user", ("workspace.build",), ("client",))
        assert (reviewer.account, reviewer.user, reviewer.kind.value, reviewer.scopes, reviewer.roles) == (
            "t1", "reviewer-1", "user", (), ("client", "supervisor"))
        [requester] = proposal.identity.tokens
        assert (requester.account, requester.user, requester.kind.value, requester.scopes, requester.roles) == (
            "t1", "u1", "user", ("workspace.propose",), ("client",))
        assert build.principal.scopes == {"workspace.build"}
        assert proposal.principal.scopes == {"workspace.propose"}
        assert (build.principal.tenant_id, build.principal.subject_id, build.principal.kind.value) == ("t1", "u1", "user")
        assert (proposal.principal.tenant_id, proposal.principal.subject_id, proposal.principal.kind.value) == ("t1", "u1", "user")
        assert build.reviewer.subject_id == "reviewer-1" and build.reviewer.scopes == set()


@pytest.mark.postgres
def test_shipped_brain_native_f3_uses_fixture_actors_without_changing_selected_client(
        pg_schema, monkeypatch, native_brain_operator_sandbox):
    from agentogami.api import NativeToolLostResponseFixture
    from brain.build import build_agent
    from brain.proposal import propose_spec

    selected = load_client(BRAIN, "dev")
    assert selected.deploy.identity.tokens == ()
    files = {path: path.read_bytes() for path in (BRAIN / "agent.yaml", BRAIN / "deploy" / "dev.yaml")}
    before = selected.spec.model_dump(mode="json"), selected.deploy.model_dump(mode="json")
    observations = _observe_runtime(monkeypatch)
    migrate(pg_schema)
    with assembled(selected, pg_schema) as composition:
        fixtures = registered_fixtures(composition)
        proofs = []
        # This actor check covers the original two native brain destinations.
        # Keep the complete selected composition and registered fixture authority.
        expected = {"brain.build_agent": build_agent, "propose_spec": propose_spec}
        native = [fixture for fixture in fixtures if fixture.spec.name in expected]
        assert len(native) == 2 and {fixture.spec.name for fixture in native} == set(expected)
        for fixture in native:
            binding = expected[fixture.spec.name]
            assert type(fixture) is NativeToolLostResponseFixture
            assert fixture.spec is binding.spec and fixture.callback is binding.fn
            for cancel in (False, True):
                proofs.append(lost_response(composition, pg_schema, fixture, cancel=cancel))
        assert len(proofs) == 4 and all(checked_evidence(proof) for proof in proofs)
        assert all(proof.effects == 1 for proof in proofs)
        assert all(any(proof._fixture is fixture for fixture in fixtures) for proof in proofs)
    assert len(observations) == 4
    primary_runs = {proof.run_id for proof in proofs}
    for record in observations:
        _unchanged_except_fixture_actors(record["client"], selected)
        [operation] = [row for row in record["operations"] if row["run_id"] in primary_runs]
        if operation["tool"] == "brain.build_agent":
            [approval] = [row for row in record["approvals"] if row["run_id"] == operation["run_id"]]
            assert approval["status"] == "consumed" and approval["decided_by"] == "reviewer-1"
            assert operation["approval_id"] == approval["approval_id"]
            assert operation["status"] == "succeeded"
        else:
            assert operation["tool"] == "propose_spec" and record["approvals"] == []
        assert not [event for event in record["outbox_events"]
                    if event["type"] == "tool.denied" and event["run_id"] == operation["run_id"]]
    assert (selected.spec.model_dump(mode="json"), selected.deploy.model_dump(mode="json")) == before
    assert {path: path.read_bytes() for path in files} == files


@pytest.mark.postgres
@pytest.mark.parametrize("attack", ["omitted", "requester-scope", "reviewer-client-role"])
def test_native_brain_fixture_actor_denials_keep_real_authority_and_no_effect(
        pg_schema, monkeypatch, attack, native_brain_operator_sandbox):
    observations = _observe_runtime(monkeypatch)
    setup = brain_build.setup
    destinations, snapshots = [], []

    @contextmanager
    def unauthorized_setup():
        with setup() as current:
            identity = current.identity
            if attack == "omitted":
                identity = None
            else:
                tokens = list(identity.tokens)
                index, field, value = ((0, "scopes", ()) if attack == "requester-scope" else
                                       (1, "roles", ("supervisor",)))
                tokens[index] = tokens[index].model_copy(update={field: value})
                identity = identity.model_copy(update={"tokens": tuple(tokens)})
            destination = current.native_destination
            destinations.append(destination)
            before = destination.store.status(destination.workspace_id)
            try:
                yield replace(current, identity=identity)
            finally:
                snapshots.append((before, destination.store.status(destination.workspace_id)))
    monkeypatch.setattr(brain_build, "setup", unauthorized_setup)
    selected = load_client(BRAIN, "dev")
    migrate(pg_schema)
    with assembled(selected, pg_schema) as composition:
        fixture = next(item for item in registered_fixtures(composition) if item.spec.name == "brain.build_agent")
        error, message = ((NotFound, "no eligible approval") if attack == "reviewer-client-role" else
                          (ValueError, "not enough values to unpack"))
        with pytest.raises(error, match=message):
            lost_response(composition, pg_schema, fixture)
    [record] = observations
    _unchanged_except_fixture_actors(record["client"], selected)
    assert destinations[0].calls == destinations[0].effects == []
    assert snapshots[0][0] == snapshots[0][1]
    assert not [event for event in record["outbox_events"] if event["type"] == "operation.attempt"]
    if attack == "reviewer-client-role":
        [operation], [approval] = record["operations"], record["approvals"]
        assert operation["status"] == "awaiting_approval" and approval["status"] == "pending"
        assert approval["decided_by"] is None
    else:
        assert record["operations"] == record["approvals"] == []
        denied = [event for event in record["outbox_events"] if event["type"] == "tool.denied"]
        assert len(denied) == 1 and denied[0]["payload"]["reason"] == "requester is not currently authorized"


@pytest.mark.postgres
@pytest.mark.parametrize("empty", [False, True], ids=["default-none", "explicit-empty"])
def test_generic_f3_identity_none_preserves_deployment_and_empty_does_not_fall_back(pg_schema, monkeypatch, empty):
    from agentogami.testing.reference import writes
    binding = writes.reconcilable
    [fixture] = binding.fixtures
    assert fixture.identity is None
    if empty:
        fixture = replace(fixture, identity=IdentitySpec())
        monkeypatch.setattr(writes, "reconcilable", binding.model_copy(update={"fixtures": (fixture,)}))
    selected = writes.fixture_client()
    observations = _observe_runtime(monkeypatch)
    migrate(pg_schema)
    with assembled(selected, pg_schema) as composition:
        if empty:
            with pytest.raises(ValueError, match="not enough values to unpack"):
                lost_response(composition, pg_schema, fixture)
        else:
            proof = lost_response(composition, pg_schema, fixture)
            assert checked_evidence(proof) and proof.calls == ("send", "lookup") and proof.effects == 1
    [record] = observations
    _unchanged_except_fixture_actors(record["client"], selected)
    if empty:
        assert record["client"].deploy.identity.tokens == () and selected.deploy.identity.tokens
        assert record["operations"] == record["approvals"] == []
        assert not [event for event in record["outbox_events"] if event["type"] == "operation.attempt"]
        denied = [event for event in record["outbox_events"] if event["type"] == "tool.denied"]
        assert len(denied) == 1 and denied[0]["payload"]["reason"] == "requester is not currently authorized"
    else:
        assert record["client"].deploy is selected.deploy
