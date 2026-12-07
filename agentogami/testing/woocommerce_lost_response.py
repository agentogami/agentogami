"""04.87 async HTTP/PG certification, retaining the checked tool callback.

Only offline destination replies, explicit fixture membership/customer admission,
and the acknowledgement after the real callback are substituted. No pass rows,
alternate body, live provider, production identity mapping or default activation.
"""
from contextlib import asynccontextmanager
from dataclasses import replace
import json
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import httpx
from sqlalchemy import select

from agentogami.contracts import Principal, RunIdentity, SecretRef
from agentogami.kernel.policy import scope_of
from agentogami.testing.fixture_harness import fixture_setup


def fixture_host(client):
    """An inert catalog assembly blueprint; no authority, keys or verified rows."""
    from agentogami.hosts.credentials import CredentialService
    from agentogami.hosts.woocommerce import WooCommerceHost, WooCommerceProbe
    owner = Principal(client_id="conformance", tenant_id="t1", subject_id="woo-owner", kind="user",
        scopes={"credentials.write"})
    probe = WooCommerceProbe(client_id=owner.client_id, tenant_id="t1", subject_id=owner.subject_id,
        key=SecretRef(secret="testing/woo/key"), secret=SecretRef(secret="testing/woo/secret"), versions=(0, 0),
        host="shop.example.com", shop_path="", timeout_s=5.0, max_response_bytes=4096)
    service = CredentialService(SimpleNamespace(client=client), None, _http_probes=(probe,))
    return WooCommerceHost(service, owner, probe)


async def execute_bound(host, kernel, lease, principal):
    async with kernel.host.units(scope_of(principal)) as uow:
        run = await uow.runs.get(lease.run_id)
    identity = RunIdentity(principal=run.principal, acting_as=None, session_id=run.session_id, run_id=run.run_id,
        segment_id=lease.segment_id, root_run_id=run.root_run_id, parent_run_id=run.parent_run_id,
        policy_revision=run.policy_revision, generation=lease.generation)
    with host._bind_verified_customer(identity, 17):
        await kernel.runtime.execute(lease)


def woocommerce_lost_response(composition, schema, fixture, *, cancel=False, unreadable=False, _conformance=False):
    """Certify HTTP reply loss and post-callback F3 in separate owned schemas."""
    from agentogami.kernel.state import tables
    from agentogami.testing.census import Minted, Redeemed
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.fakes.connector import ResponseLost
    from agentogami.testing.lost_response import (_checked_contributions, registered_fixtures,
        ToolLostResponseEvidence, _PROOF_AUTHORITY, _proof_facts)
    from agentogami.testing.reference.harness import ReferenceKernel
    from agentogami.testing.conformance.capabilities import CapabilityEvidence, schema_rows, _assert_label, _results
    from agentogami.testing.conformance.native import _delta
    from agentogami.testing.conformance.tasks import _check_fixture_control
    from agentogami.testing.fakes.capability_conformance import HOSTILE
    from agentogami.hosts.credentials import CredentialService
    from agentogami.hosts.woocommerce import WooCommerceHost, WooCommerceProbe
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.testing.reference import harness as harness_module
    assert any(item is fixture for item in registered_fixtures(composition)), "Woo fixture is not from checked assembly"
    requests = 0
    with fixture_setup(fixture) as host:
        assert type(host) is WooCommerceHost
        original_open = harness_module.open_kernel
        for loss in ("http", "ack"):
            state, physical, effects = {"status": "processing", "lost": False}, [], []
            deploy = composition.client.deploy.model_dump(mode="json")
            deploy["credentials"] = {"active_key_id": "woo-fixture", "keys": {
                "woo-fixture": {"secret": "testing/woo/sealing"}}}
            deploy["identity"] = {"tokens": [
                {"token": {"secret": "testing/woo/requester"}, "account": "t1", "user": "u1",
                 "scopes": ["woocommerce.read", "woocommerce.write"]},
                {"token": {"secret": "testing/woo/owner"}, "account": "t1", "user": "woo-owner",
                 "scopes": ["credentials.write"]},
                {"token": {"secret": "testing/woo/reviewer"}, "account": "t1", "user": "reviewer-1",
                 "roles": ["supervisor"], "client_staff": True}]}
            raw = composition.client.spec.model_dump(mode="json")
            raw["policy"]["approvals"]["update_order_status"] = {"reviewers": {"role": "supervisor", "not_requester": True}}
            # This proof certifies the capability's own lost-response behaviour with identities it defines itself. The spec's
            # `policy.roles` is a ceiling (a principal naming no listed role has no scope), and a designed spec carries
            # the DESIGNING deployment's role vocabulary: left in, the project's roles would decide whether the fixture's own
            # owner may save credentials, which is not what is being certified.
            raw["policy"]["roles"] = {}
            client = replace(composition.client, spec=type(composition.client.spec).model_validate(raw),
                deploy=type(composition.client.deploy).model_validate(deploy))

            async def wire(request):
                from agentogami.kernel.dispatch.capability import authorized_action
                if request.url.path.endswith("system_status"):
                    return httpx.Response(200, json={"environment": {"site_url": host._probe.shop, "version": "9.1"}})
                action = authorized_action()
                assert action is not None, "Woo HTTP left without its admitted callback"
                kernel, harness = state["kernel"], state["harness"]
                async with kernel.host.engine.connect() as connection:
                    operation = (await connection.execute(select(tables.operations).where(
                        tables.operations.c.op_id == action.prepared.op_id))).mappings().first()
                minted = [event for event in harness.census.of(Minted) if event.tool_name == action.prepared.tool]
                redeemed = [event for event in harness.census.of(Redeemed) if event.tool_name == action.prepared.tool]
                assert minted and redeemed and minted[-1].token == redeemed[-1].token
                assert any(item[3] == minted[-1].token and item[4].prepared == action.prepared for item in state["redemptions"])
                if action.prepared.tool == "update_order_status":
                    assert operation is not None and operation["status"] == "admitted"
                    assert operation["digest"] == action.prepared.digest == minted[-1].digest
                    assert operation["idempotency_key"] == action.idempotency_key
                    assert operation["args"] == {"order_id": 4, "status": "cancelled"}
                    assert operation["run_id"] == action.prepared.call_key[0] == state["run_id"]
                physical.append((action.prepared.tool, request.method, request.url.path))
                order = {"id": 4, "customer_id": 17, "status": state["status"]}
                if request.method == "PUT":
                    assert request.url.path == host._probe.path[:-len("/system_status")] + "/orders/4"
                    assert json.loads(request.content) == {"status": "cancelled"}
                    effects.append((action.prepared.op_id, action.idempotency_key))
                    state["status"] = order["status"] = "cancelled"
                    if loss == "http":
                        raise httpx.ReadError("offline acknowledgement lost", request=request)
                if loss == "ack" and unreadable and state["lost"]:
                    return httpx.Response(503)
                if request.url.path.endswith("/products"):
                    return httpx.Response(200, json=[{"id": 7, "name": HOSTILE, "price": "9"}])
                if request.url.path.endswith("/orders"):
                    assert request.url.params["customer"] == "17"
                    return httpx.Response(200, json=[order, {"id": 5, "customer_id": 99}])
                if request.url.path.endswith("/customers/17"):
                    return httpx.Response(200, json={"id": 17, "first_name": "Owned customer"})
                return httpx.Response(200, json=order)

            @asynccontextmanager
            async def opened(*args, **kwargs):
                kwargs["_woocommerce"] = host
                async with original_open(*args, **kwargs) as kernel:
                    state["kernel"] = kernel
                    owner = (await kernel.composer._authority.current(kernel.host.settings.client_id, "t1", "woo-owner")).principal
                    old = host._probe
                    probe = WooCommerceProbe(client_id=owner.client_id, tenant_id="t1", subject_id="woo-owner",
                        key=old.destination.auth.key, secret=old.destination.auth.secret, versions=(0, 0),
                        host=old.destination.host, shop_path=old.shop.partition(old.destination.host)[2],
                        timeout_s=old.timeout_s, max_response_bytes=old.max_response_bytes)
                    service = CredentialService(kernel, kernel.composer._authority, _http_probes=(probe,),
                        _http_client_factory=lambda **kw: httpx.AsyncClient(transport=httpx.MockTransport(wire)))
                    with patch.object(host, "_service", service), patch.object(host, "_owner", owner), \
                            patch.object(host, "_probe", probe), patch.object(host, "_customers", {}):
                        assert (await host.save_credentials("synthetic-woo-key", "synthetic-woo-secret",
                            expected_key_revision=None, expected_secret_revision=None))["ok"]
                        yield kernel

            with isolated_schema(schema.url) as outer:
                harness = ReferenceKernel(outer, client=client, catalog=composition.composer._catalog)
                harness.client_id = composition.spec_ref.client_id
                harness.principal = harness.principal.model_copy(update={"client_id": harness.client_id,
                    "scopes": frozenset({"woocommerce.read", "woocommerce.write"})})
                state["harness"] = harness
                async def scenario(kernel):
                    declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
                    fixtures, callbacks = kernel.composer._assembled_fixtures(kernel.spec_ref)
                    assert any(item is fixture for item in fixtures) and callbacks[fixture.spec.name] is fixture.callback
                    before = await schema_rows(kernel.host.engine)
                    run_id = await kernel.runtime._start_authenticated(harness.principal, "woo-fixture-" + uuid4().hex,
                        "Read my shop data and cancel my order", uuid4().hex)
                    state["run_id"] = run_id
                    async with kernel.host.units(scope_of(harness.principal)) as uow:
                        initial = await uow.runs.get(run_id)
                    script = (("search_products", {"query": "tea"}), ("my_orders", {}),
                        ("get_order", {"order_id": 4}), ("get_customer", {}),
                        ("update_order_status", {"order_id": 4, "status": "cancelled"}))
                    harness._scripts[run_id] = script
                    original = host.invoke
                    async def acknowledgement(action):
                        result = await original(action)
                        if loss == "ack" and action.prepared.tool == "update_order_status" and not state["lost"]:
                            state["lost"] = True
                            if cancel:
                                # Existing lost-response fixture pattern: a
                                # second host records cancellation, without
                                # cancelling this checker's executing task.
                                async with original_open(kernel.host, kernel.client,
                                        http_client=kernel.http_client, clock=harness.clock,
                                        _woocommerce=host) as remote:
                                    await remote.runtime.cancel(run_id, harness.principal)
                            raise ResponseLost("offline callback acknowledgement lost")
                        return result
                    with patch.object(host, "invoke", acknowledgement):
                        [lease] = await kernel.runtime.claim("woo-fixture", 1)
                        await execute_bound(host, kernel, lease, harness.principal)
                        assert not effects, "Woo wrote before actual staff approval"
                        async with kernel.host.engine.connect() as connection:
                            [approval] = (await connection.execute(select(tables.approvals).where(
                                tables.approvals.c.run_id == run_id))).mappings().all()
                        reviewer = (await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")).principal
                        decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=declarations,
                            clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
                        await decisions.decide(approval["approval_id"], reviewer, "approve", approval["revision"])
                        [lease] = await kernel.runtime.claim("woo-fixture-approved", 1)
                        await execute_bound(host, kernel, lease, harness.principal)
                    async with kernel.host.engine.connect() as connection:
                        [operation] = (await connection.execute(select(tables.operations).where(
                            tables.operations.c.run_id == run_id))).mappings().all()
                        attempts = (await connection.execute(select(tables.outbox_events).where(
                            tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt")
                            .order_by(tables.outbox_events.c.seq))).mappings().all()
                    status = "unknown" if loss == "ack" and (cancel or unreadable) else "succeeded"
                    assert operation["status"] == status
                    assert len(effects) == 1 and effects[0] == (operation["op_id"], operation["idempotency_key"])
                    assert len(attempts) == (1 if loss == "http" or cancel else 2)
                    assert len({row["attempt_id"] for row in attempts}) == len(attempts)
                    writes = [method for name, method, _ in physical if name == "update_order_status"]
                    assert writes == (["GET", "PUT", "GET"] if loss == "http" or not cancel else ["GET", "PUT"])
                    names = {name for name, _, _ in physical}
                    assert names == {name for name, _ in script}, "Woo native callback/HTTP census differs"
                    model = harness._transports[run_id]
                    visible = {tool["name"] for tool in json.loads(model.requests[0].body).get("tools", [])}
                    assert "list_customers" not in visible and names <= visible
                    assert not host._customers
                    labelled = set()
                    for request in model.requests:
                        for block in _results(request.body):
                            if "external fixture content" in str(block["content"]):
                                _assert_label(block["content"], "search_products")
                                labelled.add("search_products")
                    assert labelled == {"search_products"}, "Woo provider content bypassed untrusted presentation"
                    async with kernel.host.units(scope_of(harness.principal)) as uow:
                        final = await uow.runs.get(run_id)
                    assert (final.principal, final.scope) == (initial.principal, initial.scope), "Woo content broadened authority"
                    budget_keys = frozenset((key.kind.value, key.key, key.period,
                        "*" if key.kind.value == "deployment" else harness.principal.tenant_id)
                        for key in kernel.budget.scope_keys(final))
                    after = await schema_rows(kernel.host.engine)
                    def owned_operation(row):
                        assert row == dict(operation) and (row["client_id"], row["tenant_id"], row["run_id"]) == (
                            harness.client_id, harness.principal.tenant_id, run_id), "Woo operation census differs"
                    def owned_approval(row):
                        assert (row["client_id"], row["tenant_id"], row["run_id"], row["op_id"], row["digest"],
                            row["approval_id"], row["status"], row["decided_by"]) == (
                            harness.client_id, harness.principal.tenant_id, run_id, operation["op_id"],
                            operation["digest"], operation["approval_id"], "consumed", "reviewer-1")
                    _delta(before, after, "operations", 1, owned_operation)
                    _delta(before, after, "approvals", 1, owned_approval)
                    _check_fixture_control(before, after, runs=[run_id], client_id=harness.client_id,
                        tenant_id=harness.principal.tenant_id, budget_keys=budget_keys)
                    result = await kernel.runtime.result(run_id, harness.principal)
                    proof = ToolLostResponseEvidence("WRITE_IDEMPOTENT", status, tuple(writes), 1,
                        tuple(row["attempt_id"] for row in attempts), run_id, result.status.value, cancel,
                        composition, fixture)
                    return replace(proof, _seal=(_PROOF_AUTHORITY, _proof_facts(proof))), len(model.requests), tuple(sorted(names))
                with _checked_contributions(composition) as redemptions, patch.object(harness_module, "open_kernel", opened):
                    state["redemptions"] = redemptions
                    proof, count, body_tools = harness._drive(scenario)
                    requests += count
        if _conformance:
            return CapabilityEvidence("woocommerce", proof.run_id, requests, body_tools,
                ("census", "sealed custody", "verified customer", "native callback", "lost response", "GET-only recovery",
                 "untrusted content", "grants nothing", "control isolation"))
        return proof
