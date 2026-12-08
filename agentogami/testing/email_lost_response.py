"""The email capability's catalog proof, on Postgres with a fake SMTP server (nothing leaves the process).

The checked composition's own `send_email` (its registered callback and fixture) runs through the real dispatch, policy,
approvals and runtime, from the owner's sealed `smtp` card:

- the call waits on its card and nothing is sent before a reviewer approves it;
- once approved, the message reaches the server once and the answer is lost after its content: the operation is `unknown`,
  one attempt is recorded, the run stops for reconciliation, and nothing is sent again;
- the password is in no event, operation, approval or message row, and never in a model request.

Only the SMTP server is substituted (`_email_session`), and the identities are this proof's own (as the WooCommerce proof's).
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import replace
from unittest.mock import patch
from uuid import uuid4

from sqlalchemy import select, text

__all__ = ["check_email_conformance"]

PASSWORD = "synthetic-email-conformance-password"
REF = "conformance_mail"
DESTINATION = {"host": "smtp.conformance.example", "port": 587, "security": "starttls", "sender": "agent@conformance.example",
               "allowed_recipients": ["@client.example"]}
CALL = {"to": "ana@client.example", "subject": "Your order", "body": "Your order is ready."}


def check_email_conformance(composition, schema):
    from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
    from agentogami.hosts.credential_routes import PutCredential
    from agentogami.hosts.credentials import CredentialService
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import ApprovalDecisions
    from agentogami.kernel.state import tables
    from agentogami.testing.conformance.capabilities import CapabilityEvidence
    from agentogami.testing.db import isolated_schema
    from agentogami.testing.fakes.smtp import FakeSmtp
    from agentogami.testing.lost_response import registered_fixtures
    from agentogami.testing.reference import harness as harness_module
    from agentogami.testing.reference.harness import ReferenceKernel

    [fixture] = [item for item in registered_fixtures(composition) if item.spec.name == "send_email"]
    server = FakeSmtp(mode="lost_after_data", password=PASSWORD)
    deploy = composition.client.deploy.model_dump(mode="json")
    deploy["credentials"] = {"active_key_id": "email-fixture", "keys": {"email-fixture": {"secret": "testing/email/sealing"}}}
    deploy["identity"] = {"tokens": [
        {"token": {"secret": "testing/email/requester"}, "account": "t1", "user": "u1",
         "scopes": ["connectors.write", "credentials.write"]},
        {"token": {"secret": "testing/email/reviewer"}, "account": "t1", "user": "reviewer-1", "roles": ["supervisor"],
         "client_staff": True}]}
    raw = composition.client.spec.model_dump(mode="json")
    raw["policy"]["approvals"][CONNECTOR_WRITE_RULE] = {"reviewers": {"role": "supervisor", "not_requester": True}}
    raw["policy"]["roles"] = {}   # this proof's own identities, as the WooCommerce proof's (see its note)
    raw["capabilities"]["email"] = {"account": REF, "allowed_recipients": ["@client.example"]}
    client = replace(composition.client, spec=type(composition.client.spec).model_validate(raw),
                     deploy=type(composition.client.deploy).model_validate(deploy))
    original_open = harness_module.open_kernel

    @asynccontextmanager
    async def opened(*args, **kwargs):
        kwargs.update(_email_session=server.open_session, _email_owner=("t1", "u1"))
        async with original_open(*args, **kwargs) as kernel:
            yield kernel

    with isolated_schema(schema.url) as outer:
        harness = ReferenceKernel(outer, client=client, catalog=composition.composer._catalog)
        harness.client_id = composition.spec_ref.client_id
        harness.principal = harness.principal.model_copy(update={"client_id": harness.client_id,
            "scopes": frozenset({"connectors.write", "credentials.write"})})

        async def scenario(kernel):
            authority = kernel.composer._authority
            owner = (await authority.current(harness.client_id, "t1", "u1")).principal
            await CredentialService(kernel, authority).put(owner, REF, PutCredential(
                value=PASSWORD, kind="smtp", expected_revision=None, destination=DESTINATION))
            declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
            fixtures, callbacks = kernel.composer._assembled_fixtures(kernel.spec_ref)
            [own] = [item for item in fixtures if item.spec.name == "send_email"]
            # this kernel's own assembly of the same checked declaration (its closures are this kernel's binder)
            assert (own.spec.name, own.spec.version, own.spec.effect, own.spec.scopes) == (
                fixture.spec.name, fixture.spec.version, fixture.spec.effect, fixture.spec.scopes)
            assert callbacks["send_email"] is own.callback
            run_id = await kernel.runtime._start_authenticated(harness.principal, "email-fixture-" + uuid4().hex,
                                                               "Tell Ana her order is ready", uuid4().hex)
            harness._scripts[run_id] = (("send_email", CALL),)
            [lease] = await kernel.runtime.claim("email-fixture", 1)
            await kernel.runtime.execute(lease)
            assert not server.sessions, "an email was sent before its approval"
            async with kernel.host.engine.connect() as connection:
                [approval] = (await connection.execute(select(tables.approvals).where(
                    tables.approvals.c.run_id == run_id))).mappings().all()
            reviewer = (await authority.current(harness.client_id, "t1", "reviewer-1")).principal
            decisions = ApprovalDecisions(kernel.host.units, authority, tools=declarations, clock=harness.clock,
                                          approvals_decided=kernel.runtime.approvals_decided)
            await decisions.decide(approval["approval_id"], reviewer, "approve", approval["revision"])
            [lease] = await kernel.runtime.claim("email-fixture-approved", 1)
            await kernel.runtime.execute(lease)
            async with kernel.host.engine.connect() as connection:
                [operation] = (await connection.execute(select(tables.operations).where(
                    tables.operations.c.run_id == run_id))).mappings().all()
                attempts = (await connection.execute(select(tables.outbox_events).where(
                    tables.outbox_events.c.run_id == run_id, tables.outbox_events.c.type == "operation.attempt")
                )).mappings().all()
                stored = []
                for table in ("outbox_events", "operations", "approvals", "messages"):
                    stored += (await connection.execute(text(f"SELECT CAST(t AS text) FROM {table} t"))).scalars().all()
            assert (operation["status"], operation["resource_key"]) == ("unknown", "email:recipient:ana@client.example"), (
                operation["status"], operation["resource_key"], server.sessions, server.delivered)
            assert len(attempts) == 1 and len(server.delivered) == 1, "an email of unknown outcome was sent again"
            async with kernel.host.units(scope_of(harness.principal)) as uow:
                final = await uow.runs.get(run_id)
            assert final.status.value == "needs_reconciliation", final.status
            model = harness._transports[run_id]
            assert not any(PASSWORD in row for row in stored), "the password left its sealed card"
            assert not any(PASSWORD in request.body.decode() for request in model.requests)
            return run_id, len(model.requests)

        with patch.object(harness_module, "open_kernel", opened):
            run_id, requests = harness._drive(scenario)
    return CapabilityEvidence("email", run_id, requests, ("send_email",),
                              ("census", "sealed custody", "card per call", "native callback", "lost response",
                               "never sent again", "no secret in records"))
