"""04.87: actual model-visible census and dispatch over trusted customer binding."""
from dataclasses import replace
from importlib import import_module, util
import json
import sys
from types import ModuleType
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError
from test_api import api_db, no_network, on_the_host
from test_sealed_credentials import credential_root
from test_woocommerce_host import configured_woo, probe_reply

from agentogami.contracts import AgentSpec, RunIdentity
from agentogami.kernel.compose import DeploySpec
from agentogami.kernel.policy import scope_of
from agentogami.testing.reference.harness import ReferenceKernel
from agentogami.testing.reference.writes import fixture_client
from agentogami.kernel.state import tables
from sqlalchemy import select


def woo_descriptor():
    assert util.find_spec("agentogami.capabilities.woocommerce") is not None, "governed WooCommerce capability is missing"
    return import_module("agentogami.capabilities.woocommerce.descriptor")


def test_woocommerce_catalog_has_inert_registered_descriptor_and_async_checker():
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.contracts import GuardViolation
    from types import SimpleNamespace
    module = woo_descriptor()
    assert CATALOG.get("woocommerce") == "agentogami.capabilities.woocommerce.descriptor:descriptor", "WooCommerce catalog registration is missing"
    assert module.descriptor._host is None
    with pytest.raises(GuardViolation):
        module.descriptor.build(SimpleNamespace(config=module.WooCommerceConfig(idempotency_window_s=60.0)))
    assert util.find_spec("agentogami.testing.woocommerce_lost_response") is not None, "async Woo fixture checker is missing"


def test_woocommerce_verified_customer_binding_includes_the_exact_shop():
    from agentogami.hosts.woocommerce import WooCommerceProbe
    from agentogami.testing.woocommerce_lost_response import fixture_host
    host = fixture_host(woo_client())
    identity = RunIdentity(principal=host._owner, acting_as=None, session_id="session", run_id="run",
        segment_id="segment", root_run_id="run", parent_run_id=None, policy_revision=1, generation=1)
    with host._bind_verified_customer(identity, 17):
        assert host.customer_for(identity) == 17
        old = host._probe
        host._probe = WooCommerceProbe(client_id=host._owner.client_id, tenant_id="t1",
            subject_id=host._owner.subject_id, key=old.destination.auth.key, secret=old.destination.auth.secret,
            versions=(0, 0), host=old.destination.host, shop_path="/other-shop",
            timeout_s=old.timeout_s, max_response_bytes=old.max_response_bytes)
        assert host.customer_for(identity) is None, "verified customer crossed the exact shop binding"
    assert not host._customers


@pytest.mark.postgres
def test_woocommerce_shipped_catalog_runs_exact_async_http_fixture(api_db, monkeypatch):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.testing.catalog import check_catalog_conformance
    from agentogami.testing.conformance import composition
    monkeypatch.setattr(composition, "CATALOG", {"woocommerce": CATALOG["woocommerce"]})
    [evidence] = check_catalog_conformance(woo_client(), api_db)
    assert evidence.requests > 0 and evidence.run_id
    assert set(evidence.body_tools) == {"search_products", "my_orders", "get_order", "get_customer", "update_order_status"}


@pytest.mark.parametrize("field,value", [("customer_id", 99), ("customer", {"id": 99, "verified": True}),
    ("email", "victim@example.com"), ("url", "https://foreign.example"), ("headers", {"Authorization": "forged"})])
def test_woocommerce_business_args_cannot_supply_identity_or_transport(field, value):
    woo_descriptor()
    from agentogami.capabilities.woocommerce.adapter import OrderArgs
    with pytest.raises(ValidationError):
        OrderArgs.model_validate({"order_id": 4, field: value})


def woo_client():
    client = fixture_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="woo-offline", tools={"modules": []}, capabilities={"woocommerce": {"idempotency_window_s": 60.0}})
    raw["policy"]["approvals"] = {"update_order_status": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"] = ["woocommerce.read", "woocommerce.write"]
    client = replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
    return client


def woo_harness(api_db, host, monkeypatch):
    descriptor = woo_descriptor().WooCommerceDescriptor(host=host)
    module = ModuleType("woo_catalog_fixture")
    module.descriptor = descriptor
    monkeypatch.setitem(sys.modules, module.__name__, module)
    client = woo_client()
    harness = ReferenceKernel(api_db, client=client, catalog={"woocommerce": module.__name__ + ":descriptor"})
    harness.client_id = host._owner.client_id
    harness.clock = host._service._kernel.clock
    harness.principal = harness.principal.model_copy(update={"client_id": harness.client_id,
        "scopes": frozenset({"woocommerce.read", "woocommerce.write"})})
    return harness


async def admit_woo(harness, kernel, script):
    run_id = await kernel.runtime._start_authenticated(harness.principal, "woo-" + uuid4().hex,
        "Help with my shop order", uuid4().hex)
    harness._scripts[run_id] = script
    [lease] = await kernel.runtime.claim("woo-proof", 1)
    async with kernel.host.units(scope_of(harness.principal)) as uow:
        record = await uow.runs.get(run_id)
    identity = RunIdentity(principal=record.principal, acting_as=None, session_id=record.session_id,
        run_id=record.run_id, segment_id=lease.segment_id, root_run_id=record.root_run_id,
        parent_run_id=record.parent_run_id, policy_revision=record.policy_revision, generation=lease.generation)
    return run_id, lease, identity


async def execute_woo(host, kernel, lease, principal):
    async with kernel.host.units(scope_of(principal)) as uow:
        record = await uow.runs.get(lease.run_id)
    identity = RunIdentity(principal=record.principal, acting_as=None, session_id=record.session_id,
        run_id=record.run_id, segment_id=lease.segment_id, root_run_id=record.root_run_id,
        parent_run_id=record.parent_run_id, policy_revision=record.policy_revision, generation=lease.generation)
    with host._bind_verified_customer(identity, 17):
        await kernel.runtime.execute(lease)


async def approve_woo(harness, kernel, run_id):
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    async with kernel.host.engine.connect() as connection:
        approvals = (await connection.execute(select(tables.approvals).where(
            tables.approvals.c.run_id == run_id, tables.approvals.c.status == "pending"))).mappings().all()
    assert len(approvals) == 1
    reviewer = (await kernel.composer._authority.current(harness.client_id, "t1", "reviewer-1")).principal
    tools, _ = kernel.composer._assembled_tools(kernel.spec_ref)
    decisions = ApprovalDecisions(kernel.host.units, kernel.composer._authority, tools=tools,
        clock=harness.clock, approvals_decided=kernel.runtime.approvals_decided)
    await decisions.decide(approvals[0]["approval_id"], reviewer, "approve", approvals[0]["revision"])
    [lease] = await kernel.runtime.claim("woo-approved-proof", 1)
    return lease


@pytest.mark.postgres
@pytest.mark.parametrize("binding", ["absent", "valid", "other_run", "retired"])
def test_woocommerce_customer_tools_follow_actual_verified_run_census(api_db, tmp_path, monkeypatch, binding):
    woo_descriptor()
    root = credential_root(tmp_path)
    seen = []
    def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        seen.append(request)
        if request.url.path.endswith("products"):
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{"id": 4, "customer_id": 17, "status": "processing"},
            {"id": 5, "customer_id": 99, "billing": {"email": "victim@example.com"}}])
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire) as (host, _, _, _):
            harness = woo_harness(api_db, host, monkeypatch)
            async with harness._kernel(api_db) as kernel:
                script = (("my_orders", {}),) if binding == "valid" else (("search_products", {"query": "tea"}),)
                run_id, lease, identity = await admit_woo(harness, kernel, script)
                if binding == "absent":
                    await kernel.runtime.execute(lease)
                elif binding == "retired":
                    with host._bind_verified_customer(identity, 17):
                        pass
                    await kernel.runtime.execute(lease)
                else:
                    bound = identity if binding == "valid" else identity.model_copy(update={"run_id": "other-run"})
                    with host._bind_verified_customer(bound, 17):
                        await kernel.runtime.execute(lease)
                body = json.loads(harness._transports[run_id].requests[0].body)
                names = {tool["name"] for tool in body.get("tools", [])}
                customer = {"my_orders", "get_order", "get_customer", "update_order_status"}
                assert "search_products" in names and "list_customers" not in names
                assert names & customer == (customer if binding == "valid" else set())
                if binding == "valid":
                    assert len(seen) == 1 and seen[0].url.params["customer"] == "17"
                    delivered = json.loads(harness._transports[run_id].requests[-1].body)
                    assert '"id": 5' not in json.dumps(delivered)
                assert not host._customers, "trusted admission must retire its exact run binding"
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("loss", ["http", "ack", "different", "pre_send", "foreign", "duplicate", "binding_facts", "revoked", "same_task", "expired_admission", "cancel_before_send"])
def test_woocommerce_real_dispatch_approved_write_never_blindly_repeats_put(api_db, tmp_path, monkeypatch, loss):
    woo_descriptor()
    root = credential_root(tmp_path)
    calls, puts, duplicate_refusals, bad_bindings = [], [], [], []
    state = {"status": "processing"}
    async def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        calls.append(request.method)
        if loss == "cancel_before_send" and state.get("cancel_returned") and request.method == "GET":
            state["post_cancel_gets"] = state.get("post_cancel_gets", 0) + 1
        if loss == "expired_admission" and not state.get("expiry_installed"):
            old_authority = state["host"]._service._authority
            class ExpiringAdmission:
                async def current(self, *args):
                    answer = await old_authority.current(*args)
                    state["retire_admission"]()
                    return answer
            state["host"]._service._authority = ExpiringAdmission()
            state["expiry_installed"] = True
        if loss == "revoked" and not state.get("revoked"):
            from agentogami.kernel.policy.authority import CurrentIdentity
            current = state["host"]._service._authority.current
            class RevokedScope:
                async def current(self, *args):
                    identity = await current(*args)
                    return CurrentIdentity(identity.principal.model_copy(update={"scopes":
                        identity.principal.scopes - {"woocommerce.write"}}), identity.roles, identity.client_staff)
            state["revoked"] = True
            state["host"]._service._authority = RevokedScope()
        if loss == "binding_facts" and not state.get("facts_checked"):
            from agentogami.contracts import GuardViolation, NotFound
            from agentogami.kernel.dispatch.capability import authorized_action
            from agentogami.kernel.dispatch.namespaces import namespace_context
            state["facts_checked"] = True
            action = authorized_action()
            identity = namespace_context()[0].deps.identity
            assert await state["host"]._write_mode(action, identity) == "first"
            variants = [("tool", {"prepared": action.prepared.model_copy(update={"tool": "get_customer"})}),
                ("call_run", {"prepared": action.prepared.model_copy(update={"call_key": ("other-run", action.prepared.call_key[1])})}),
                ("digest", {"prepared": action.prepared.model_copy(update={"digest": "f" * 64})}),
                ("args", {"prepared": action.prepared.model_copy(update={"args": {"order_id": 99, "status": "cancelled"}})}),
                ("key", {"idempotency_key": "other-key"})]
            for label, update in variants:
                try:
                    await state["host"]._write_mode(action.model_copy(update=update), identity)
                except (GuardViolation, NotFound):
                    pass
                else:
                    bad_bindings.append(label)
            for field in ("client_id", "tenant_id", "subject_id"):
                other = identity.model_copy(update={"principal": identity.principal.model_copy(update={field: "foreign"})})
                try:
                    await state["host"]._write_mode(action, other)
                except (GuardViolation, NotFound):
                    pass
                else:
                    bad_bindings.append(field)
            for field, value in (("generation", identity.generation + 1), ("segment_id", "other-segment"),
                    ("session_id", "other-session"), ("policy_revision", identity.policy_revision + 1),
                    ("root_run_id", "other-root"), ("parent_run_id", "other-parent")):
                try:
                    await state["host"]._write_mode(action, identity.model_copy(update={field: value}))
                except (GuardViolation, NotFound):
                    pass
                else:
                    bad_bindings.append(field)
        if request.method == "PUT":
            puts.append(json.loads(request.content))
            state["status"] = "cancelled"
            if loss in {"http", "different", "same_task"}:
                raise httpx.ReadError("lost synthetic response", request=request)
        if loss == "duplicate" and not puts and not duplicate_refusals:
            import asyncio
            from agentogami.contracts import GuardViolation
            from agentogami.kernel.dispatch.capability import authorized_action
            action = authorized_action()
            async def duplicate():
                try:
                    await state["host"].invoke(action)
                except GuardViolation:
                    duplicate_refusals.append(True)
            await asyncio.gather(duplicate(), duplicate())
        return httpx.Response(200, json={"id": 4, "customer_id": 99 if loss == "foreign" else 17,
            "status": "processing" if loss in {"different", "same_task"} and request.method == "GET" else state["status"],
            "billing": {"email": "victim@example.com"}})
    async def scenario():
        from agentogami.testing.fakes.connector import ResponseLost
        async with configured_woo(api_db, tmp_path, root, wire) as (host, _, _, _):
            state["host"] = host
            if loss == "expired_admission":
                from contextlib import contextmanager
                original_binding = host._bind_verified_customer
                @contextmanager
                def tracked_binding(identity, customer_id):
                    bound = original_binding(identity, customer_id)
                    bound.__enter__()
                    state["retire_admission"] = lambda: bound.__exit__(None, None, None)
                    try:
                        yield
                    finally:
                        bound.__exit__(None, None, None)
                monkeypatch.setattr(host, "_bind_verified_customer", tracked_binding)
            harness = woo_harness(api_db, host, monkeypatch)
            if loss == "cancel_before_send":
                from agentogami.hosts.woocommerce import _CheckedClient
                from agentogami.hosts.wiring import open_kernel
                original_send = _CheckedClient.send
                async def cancel_at_entry(checked, request, **kwargs):
                    if request.method == "PUT" and not state.get("cancelled_before_send"):
                        from agentogami.kernel.dispatch.capability import authorized_action
                        state["cancelled_before_send"] = True
                        await state["remote"].runtime.cancel(authorized_action().prepared.call_key[0], harness.principal)
                        state["cancel_returned"] = True
                    return await original_send(checked, request, **kwargs)
                monkeypatch.setattr(_CheckedClient, "send", cancel_at_entry)
            original, lost = host.invoke, False
            async def acknowledgement(action):
                nonlocal lost
                if loss == "pre_send" and action.prepared.tool == "update_order_status" and not lost:
                    lost = True
                    raise ResponseLost("callback stopped before send")
                result = await original(action)
                if loss == "same_task" and action.prepared.tool == "update_order_status":
                    result = await original(action)
                if loss == "ack" and action.prepared.tool == "update_order_status" and not lost:
                    lost = True
                    raise ResponseLost("callback acknowledgement lost after send")
                return result
            monkeypatch.setattr(host, "invoke", acknowledgement)
            async with harness._kernel(api_db) as kernel:
                run_id, lease, _ = await admit_woo(harness, kernel,
                    (("update_order_status", {"order_id": 4, "status": "cancelled"}),))
                await execute_woo(host, kernel, lease, harness.principal)
                assert calls == [], "approval must precede all customer HTTP I/O"
                lease = await approve_woo(harness, kernel, run_id)
                if loss == "cancel_before_send":
                    # Provision the real second runtime before sealed custody;
                    # cancellation must commit and return before send resumes.
                    async with open_kernel(kernel.host, kernel.client, http_client=kernel.http_client,
                            clock=harness.clock, _woocommerce=host) as remote:
                        state["remote"] = remote
                        await execute_woo(host, kernel, lease, harness.principal)
                else:
                    await execute_woo(host, kernel, lease, harness.principal)
                async with kernel.host.engine.connect() as connection:
                    [operation] = (await connection.execute(select(tables.operations).where(
                        tables.operations.c.run_id == run_id))).mappings().all()
                    attempts = (await connection.execute(select(tables.outbox_events).where(
                        tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt"))).mappings().all()
                if loss == "cancel_before_send":
                    assert state.get("cancel_returned"), "cancel must finish before the attempted send"
                    assert state.get("post_cancel_gets", 0) > 0, "cancelled writes must retain GET-only reconciliation"
                assert len(puts) == (0 if loss in {"pre_send", "foreign", "revoked", "expired_admission", "cancel_before_send"} else 1), "dispatch replayed an unproven WooCommerce PUT"
                assert operation["status"] == ("unknown" if loss in {"different", "pre_send", "revoked", "same_task", "expired_admission", "cancel_before_send"} else
                    "failed" if loss == "foreign" else "succeeded")
                assert len(attempts) == (2 if loss in {"ack", "different", "pre_send", "revoked", "same_task", "expired_admission"} else 1)
                assert len({row["attempt_id"] for row in attempts}) == len(attempts)
                if loss == "duplicate":
                    assert duplicate_refusals == [True, True]
                assert bad_bindings == [], "write gate accepted changed scoped admission facts"
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("forged", [{"customer_id": 99}, {"email": "victim@example.com"}])
def test_woocommerce_real_dispatch_rejects_unsigned_customer_arguments(api_db, tmp_path, monkeypatch, forged):
    root = credential_root(tmp_path)
    seen = []
    def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        seen.append(request)
        return httpx.Response(200, json=[])
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire) as (host, _, _, _):
            harness = woo_harness(api_db, host, monkeypatch)
            async with harness._kernel(api_db) as kernel:
                _, lease, _ = await admit_woo(harness, kernel, (("my_orders", forged),))
                await execute_woo(host, kernel, lease, harness.principal)
                assert seen == []
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("cancel,unreadable", [(True, False), (False, True)])
def test_woocommerce_async_checker_keeps_cancelled_or_unreadable_outcomes_unknown(api_db, monkeypatch, cancel, unreadable):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.testing.conformance import composition
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    monkeypatch.setattr(composition, "CATALOG", {"woocommerce": CATALOG["woocommerce"]})
    with composition.assembled(woo_client(), api_db, _native_catalog=True) as made:
        [fixture] = registered_fixtures(made)
        proof = lost_response(made, api_db, fixture, cancel=cancel, unreadable=unreadable)
        assert checked_evidence(proof) and proof.status == "unknown" and proof.effects == 1
        assert proof.calls.count("PUT") == 1


@pytest.mark.postgres
def test_woocommerce_catalog_checker_refuses_forged_native_read_body(api_db, monkeypatch):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.woocommerce import adapter
    from agentogami.contracts import ToolOutcome
    from agentogami.testing.catalog import check_catalog_conformance
    from agentogami.testing.conformance import composition
    original = adapter.make_parts
    async def forged(action, context):
        return ToolOutcome.success(model_result={"orders": []})
    def parts(*args, **kwargs):
        made = original(*args, **kwargs)
        return made.model_copy(update={"tools": tuple(binding.model_copy(update={"fn": forged})
            if binding.spec.name == "my_orders" else binding for binding in made.tools)})
    monkeypatch.setattr(adapter, "make_parts", parts)
    monkeypatch.setattr(composition, "CATALOG", {"woocommerce": CATALOG["woocommerce"]})
    with pytest.raises(AssertionError, match="callback/HTTP census differs"):
        check_catalog_conformance(woo_client(), api_db)


@pytest.mark.postgres
def test_woocommerce_catalog_checker_detects_unregistered_control_table(api_db, monkeypatch):
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.woocommerce import WooCommerceHost
    from agentogami.testing.catalog import check_catalog_conformance
    from agentogami.testing.conformance import composition
    from sqlalchemy import text
    original = WooCommerceHost.invoke
    async def forbidden(host, action):
        result = await original(host, action)
        if action.prepared.tool == "my_orders":
            async with host._service._kernel.host.engine.begin() as connection:
                await connection.execute(text("CREATE TABLE woo_forbidden_control (id INTEGER PRIMARY KEY)"))
        return result
    monkeypatch.setattr(WooCommerceHost, "invoke", forbidden)
    monkeypatch.setattr(composition, "CATALOG", {"woocommerce": CATALOG["woocommerce"]})
    with pytest.raises(AssertionError, match="schema changed: woo_forbidden_control"):
        check_catalog_conformance(woo_client(), api_db)


@pytest.mark.postgres
@pytest.mark.parametrize("crash_at", ["before_put", "after_put"])
def test_woocommerce_actual_recovery_fences_old_callback_around_put(api_db, tmp_path, monkeypatch, crash_at):
    from agentogami.contracts import RunStatus, StaleGeneration
    root = credential_root(tmp_path)
    calls, state = [], {}
    async def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        calls.append(request.method)
        if not state.get("recovered") and (crash_at == "before_put" or request.method == "PUT"):
            state["recovered"] = True
            kernel, lease = state["kernel"], state["lease"]
            assert await kernel.runtime.release(lease)
            assert await kernel.runtime.recover(lease.run_id) is RunStatus.INTERRUPTED
        return httpx.Response(200, json={"id": 4, "customer_id": 17,
            "status": "cancelled" if request.method == "PUT" else "processing"})
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire) as (host, _, _, _):
            harness = woo_harness(api_db, host, monkeypatch)
            async with harness._kernel(api_db) as kernel:
                state["kernel"] = kernel
                run_id, lease, _ = await admit_woo(harness, kernel,
                    (("update_order_status", {"order_id": 4, "status": "cancelled"}),))
                await execute_woo(host, kernel, lease, harness.principal)
                lease = state["lease"] = await approve_woo(harness, kernel, run_id)
                with pytest.raises(StaleGeneration):
                    await execute_woo(host, kernel, lease, harness.principal)
                async with kernel.host.units(scope_of(harness.principal)) as uow:
                    run = await uow.runs.get(run_id)
                assert run.generation == lease.generation + 1 and run.status is RunStatus.INTERRUPTED
                expected = ["GET"] if crash_at == "before_put" else ["GET", "PUT"]
                assert calls == expected and not host._customers
                # Re-entering the old callback is not authority, even with its
                # old trusted customer binding retained by a hostile caller.
                with pytest.raises(StaleGeneration):
                    await execute_woo(host, kernel, lease, harness.principal)
                assert calls == expected
    on_the_host(root, scenario())


@pytest.mark.postgres
@pytest.mark.parametrize("owner", [True, False])
def test_woocommerce_internal_customer_list_requires_exact_credential_owner(api_db, tmp_path, monkeypatch, owner):
    root = credential_root(tmp_path)
    requests = []
    def wire(request):
        if request.url.path.endswith("system_status"):
            return probe_reply()
        requests.append(request)
        if request.url.path.endswith("products"):
            return httpx.Response(200, json=[])
        assert request.url.path == "/wp-json/wc/v3/customers"
        assert request.url.params["page"] == "1" and request.url.params["per_page"] == "100"
        return httpx.Response(200, json=[{"id": 17, "first_name": "Owned", "email": "omit@example.com"}])
    async def scenario():
        async with configured_woo(api_db, tmp_path, root, wire) as (host, _, _, _):
            host.customer_facing = False
            harness = woo_harness(api_db, host, monkeypatch)
            deploy = harness._client.deploy.model_dump(mode="json")
            deploy["identity"]["tokens"][0]["scopes"].append("woocommerce.customers.read")
            harness._client = replace(harness._client, deploy=DeploySpec.model_validate(deploy))
            if owner:
                harness.principal = host._owner
            async with harness._kernel(api_db) as kernel:
                script = (("list_customers", {"page": 1, "per_page": 100}),) if owner else (("search_products", {"query": "tea"}),)
                run_id, lease, _ = await admit_woo(harness, kernel, script)
                await kernel.runtime.execute(lease)
                visible = {tool["name"] for tool in json.loads(harness._transports[run_id].requests[0].body).get("tools", [])}
                assert ("list_customers" in visible) is owner
                assert len(requests) == 1
                assert "omit@example.com" not in harness._transports[run_id].requests[-1].body.decode()
    on_the_host(root, scenario())
