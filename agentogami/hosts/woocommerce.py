"""04.87 / private deployment binding, sealed pairs and verified admission.

This is an opt-in host service, never a global customer secret resolver. 05.53
must supply authenticated customer admission before customer tools can activate.
"""
import asyncio
import copy
from contextlib import contextmanager
from collections.abc import Mapping
from weakref import WeakKeyDictionary
from sqlalchemy import select

from agentogami.adapters.http.connector import DestinationContract, KeyPairAuth
from agentogami.adapters.http.web import create_web_client
from agentogami.adapters.woocommerce import WooCommerceConnector
from agentogami.contracts import GuardViolation, LookupFound, OperationStatus, OutcomeKind, PrincipalKind, RunIdentity, RunStatus, Secret, ToolOutcome
from agentogami.hosts.credential_http import HttpCredentialProbe, _bounded_http, locked_http_rows, pin_current
from agentogami.hosts.credential_routes import PutCredential
from agentogami.hosts.credentials import _success_proof
from agentogami.kernel.policy import scope_of
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import OperationRepository, in_scope


# What the model reads when an unsigned website visitor asks about an order (G6-X02 expected "sign in" wording and got
# "I can't look up orders in this chat" before the connector was on). Plain words, so the answer does not depend on the model
# decoding the error code; nothing of any customer, and no invitation to look an order up from a typed email or number.
SIGN_IN_MESSAGE = ("This visitor is not signed in, so no order can be looked up. Ask them to sign in to their account on the "
                   "website and ask again. Do not look an order up from an email address or order number they type.")


class _CheckedClient:
    
    # run inside the kit's bounded send task, after credentials and scheduling.
    def __init__(self, client, recheck):
        self.client, self.recheck = client, recheck

    async def send(self, request, **kwargs):
        mode = await self.recheck()
        if request.method == "PUT" and mode != "first":
            raise GuardViolation("WooCommerce write authority expired")
        return await self.client.send(request, **kwargs)


class WooCommerceProbe(HttpCredentialProbe):
    """Fixed authenticated endpoint and nested Woo evidence; no caller predicate.

    P82: the key pair's revisions are not pinned when the app starts: a test and each shop call pin the revisions the stored pair
    holds when THEY begin (`pin_current`), so a card entered or rotated later is used without a restart, and a change during one
    use is still refused. `versions` is only the declaration's placeholder (revision 0)."""
    pins_current = True

    def __init__(self, *, client_id, tenant_id, subject_id, key, secret, versions,
                 host, shop_path, timeout_s, max_response_bytes):
        if (not isinstance(shop_path, str) or (shop_path and not shop_path.startswith("/"))
                or shop_path.endswith("/") or "%" in shop_path
                or any(part in {".", ".."} for part in shop_path.split("/"))):
            raise ValueError("WooCommerce requires one exact shop path")
        super().__init__(client_id=client_id, tenant_id=tenant_id, subject_id=subject_id, ref=key,
            credential_versions=((key, versions[0]), (secret, versions[1])),
            destination=DestinationContract(scheme="https", host=host, idempotency_header=None,
                auth=KeyPairAuth(key=key, secret=secret)),
            path=shop_path + "/wp-json/wc/v3/system_status", timeout_s=timeout_s,
            max_response_bytes=max_response_bytes, success_status=200, success_json=(("woocommerce", True),))

    @property
    def shop(self):
        return "https://" + self.destination.host + self.path[:-len("/wp-json/wc/v3/system_status")]

    
    # backend/app/connectors/woocommerce.py:WooCommerceConnector.verify_credentials,
    # with changes per connections-knowledge section8: 404 never verifies; require
    # exact configured shop in the authenticated endpoint's nested environment.
    def accepts(self, outcome):
        if outcome.kind != OutcomeKind.SUCCESS or outcome.status != 200 or type(outcome.body) is not dict:
            return False
        environment = outcome.body.get("environment")
        return (type(environment) is dict and environment.get("site_url") in (self.shop, self.shop + "/")
            and type(environment.get("version")) is str and 0 < len(environment["version"].strip()) <= 128)


class WooCommerceHost:
    def __init__(self, service, owner, probe, *, customer_facing=True):
        if (type(probe) is not WooCommerceProbe or service._http_probes.get(probe.key) is not probe
                or probe.key[:3] != (owner.client_id, owner.tenant_id, owner.subject_id)):
            raise ValueError("WooCommerce requires its registered owner-scoped probe")
        self._service, self._owner, self._probe = service, owner, probe
        if type(customer_facing) is not bool:
            raise ValueError("WooCommerce audience must be an explicit bool")
        self.customer_facing = customer_facing
        self._customers = {}
        # A redeemed callback has one send opportunity, including when it exits
        # before PUT. Task lifetime bounds this memory; durable recovery remains
        # exclusively dispatch-owned and every later attempt observes only.
        self._write_calls = WeakKeyDictionary()
        # 04.96: per-kernel trusted sample retention (hosts/woo_captures.py). None unless a
        # quality-enabled kernel binds it, so no other composition ever retains a sample.
        self._captures = None

    def with_captures(self, captures):
        """A copy sharing every admission and write record, plus this kernel's sample writer."""
        bound = copy.copy(self)
        bound._captures = captures
        return bound

    def bind_capture(self, spec_ref, registry):
        """The copy one assembled spec uses; without a writer the host is returned unchanged."""
        if self._captures is None:
            return self
        bound = copy.copy(self)
        bound._captures = self._captures.bind(bound, spec_ref, registry)
        return bound

    def capture_reader(self):
        return self._captures

    @contextmanager
    def _bind_verified_customer(self, identity, customer_id):
        """Private trusted05.53 admission seam; never called by a tool or auth fallback.

        The authenticated producer must map the shop's numeric customer ID. This
        method does not verify widget attributes. Retire on segment completion,
        pause, cancellation or error; a resumed immutable identity is rebound.
        """
        if (type(identity) is not RunIdentity or identity.principal.kind is not PrincipalKind.USER
                or (identity.principal.client_id, identity.principal.tenant_id)
                    != (self._owner.client_id, self._owner.tenant_id)
                or type(customer_id) is not int or customer_id <= 0):
            raise GuardViolation("WooCommerce requires exact verified run/shop admission")
        key = (identity.model_dump_json(), self._probe.shop)
        if key in self._customers:
            raise GuardViolation("WooCommerce admission is already bound")
        admission = (customer_id, object())
        self._customers[key] = admission
        try:
            yield
        finally:
            if self._customers.get(key) is admission:
                self._customers.pop(key)

    def customer_for(self, identity):
        admission = self._customers.get((identity.model_dump_json(), self._probe.shop)) if type(identity) is RunIdentity else None
        return admission[0] if admission is not None else None

    def sign_in_needed(self, identity):
        """True for a widget visitor who has no verified shop customer: anonymous (`widget-visitor:<random>`) or
        signed with an id that is not a plain shop customer number. The same rule as a kept query bound to the visitor
        (`kept_query_reads.visitor_arguments`): the visitor's customer tools are offered, and a call is answered
        `sign_in_needed` before any I/O, so the model can tell a missing sign-in from a missing order. False for staff, a
        service, a child run, and a visitor whose verified customer is bound (those keep the customer binding exactly)."""
        if type(identity) is not RunIdentity or self.customer_for(identity) is not None:
            return False
        from agentogami.hosts.delivery_widget import USER_PREFIX, VISITOR_PREFIX, verified_customer_id
        principal = identity.principal
        return (principal.kind is PrincipalKind.USER and principal.subject_id.startswith((VISITOR_PREFIX, USER_PREFIX))
                and verified_customer_id(principal) is None)

    def _identity(self, action=None, *, _dispatch_task=None):
        authority, call = namespace_context()
        if (authority is None or call is None or not authority.active or not call.active
                or authority.capability != "woocommerce" or call.authority is not authority
                or call.task is not (_dispatch_task or asyncio.current_task()) or authority.cancelled()
                or authority.deps.stop.is_set()):
            raise GuardViolation("WooCommerce requires current dispatch authority")
        identity = authority.deps.identity
        if ((identity.principal.client_id, identity.principal.tenant_id)
                != (self._owner.client_id, self._owner.tenant_id)
                or (action is not None and (authorized_action() is not action
                    or action.prepared.call_key[0] != identity.run_id
                    or action.generation != identity.generation))):
            raise GuardViolation("WooCommerce dispatch binding changed")
        return identity

    async def invoke(self, action):
        identity = self._identity(action)
        dispatch_task = asyncio.current_task()
        name, args = action.prepared.tool, dict(action.prepared.args)
        capture = self._completion(action, identity, dispatch_task)
        if name == "search_products":
            return await self._with_connector(lambda connector: connector.search_products(args["query"]),
                capture=capture)
        customer = self.customer_for(identity)
        admission_key = (identity.model_dump_json(), self._probe.shop)
        admission = self._customers.get(admission_key)
        if name == "list_customers":
            if self.customer_facing or identity.principal.subject_id != self._owner.subject_id:
                return ToolOutcome.no_effect_failure(model_result={"error": "not_found"})
        elif customer is None:
            # A visitor who is not signed in is told so (before any I/O); everyone else keeps the plain `not_found`.
            if self.sign_in_needed(identity):
                return ToolOutcome.no_effect_failure(model_result={"error": "sign_in_needed", "message": SIGN_IN_MESSAGE})
            return ToolOutcome.no_effect_failure(model_result={"error": "not_found"})
        def live():
            if self._identity(action, _dispatch_task=dispatch_task) != identity or (name != "list_customers" and (
                    self._probe.shop != admission_key[1] or self._customers.get(admission_key) is not admission)):
                raise GuardViolation("WooCommerce admission expired")
        async def recheck():
            # Retain the exact admission object: retire/rebind cannot resurrect
            # an old callback, even for the same numeric customer and run/shop.
            live()
            actor = identity.principal
            current = await self._service._authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
            required = ("woocommerce.customers.read" if name == "list_customers" else
                "woocommerce.write" if name == "update_order_status" else "woocommerce.read")
            if current is None or (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id
                    ) != (actor.client_id, actor.tenant_id, actor.subject_id) or current.principal.kind is not actor.kind or (
                    required not in actor.scopes or required not in current.principal.scopes):
                raise GuardViolation("WooCommerce customer authority expired")
            mode = await self._write_mode(action, identity) if name == "update_order_status" else None
            live()  # no await between the last live check and client.send
            return mode
        operations = {
            "my_orders": lambda connector: connector.my_orders(customer),
            "get_order": lambda connector: connector.get_order(args["order_id"], customer),
            "get_customer": lambda connector: connector.get_customer(customer),
            "list_customers": lambda connector: connector.list_customers(args["page"], args["per_page"]),
            "update_order_status": lambda connector: connector.update_order_status(args["order_id"], args["status"], customer),
        }
        before_write = None
        if name == "update_order_status":
            available = self._write_calls.get(dispatch_task) is not action
            self._write_calls[dispatch_task] = action  # consume before any wait
            mode = await self._write_mode(action, identity)
            if not available:
                mode = "observe"
            async def before_write():
                nonlocal available
                await recheck()
                allowed = available and await self._write_mode(action, identity) == "first"
                live()
                available = False
                return allowed
            if mode == "observe":
                async def observe(connector):
                    found = await connector.lookup_status(args["order_id"], args["status"], customer)
                    if isinstance(found, LookupFound):
                        return ToolOutcome.success(receipt=found.receipt, model_result=dict(found.receipt))
                    return ToolOutcome.uncertain(model_result={"error": "woocommerce_outcome_unknown"})
                operations[name] = observe
        return await self._with_connector(operations[name], writing=name == "update_order_status", recheck=recheck,
            before_write=before_write, capture=capture)

    def _completion(self, action, identity, task):
        # Only a dispatch-bound READ of a bound quality spec has a completion; the customer-bound
        # reads, the write, probes and direct host calls never do.
        bound = self._captures
        return None if bound is None or not hasattr(bound, "completion") else bound.completion(action, identity, task)

    async def _write_mode(self, action, identity):
        """Read existing dispatch evidence, never create a connector claim/journal.

        One initial token is redeemed by dispatch; its namespace task owns entry.
        Events alone are not a concurrency lock. Every later/recovered attempt
        is observation only, even when a crash happened before the first PUT.
        """
        async with self._service._kernel.host.units(scope_of(identity.principal)) as uow:
            run = await uow.runs.get(identity.run_id)
            operation = await OperationRepository(uow.session, uow.scope).get(action.prepared.op_id)
            expected = action.prepared
            now = self._service._kernel.clock()
            if (run.principal != identity.principal or run.session_id != identity.session_id
                    or run.root_run_id != identity.root_run_id or run.parent_run_id != identity.parent_run_id
                    or run.policy_revision != identity.policy_revision
                    or run.generation != identity.generation or run.status is not RunStatus.RUNNING
                    or run.lease_expires_at is None or run.lease_expires_at <= now or run.deadline <= now
                    or operation.run_id != identity.run_id or operation.status is not OperationStatus.ADMITTED
                    or operation.tool != "update_order_status" or operation.tool != expected.tool
                    or expected.call_key[0] != identity.run_id or operation.tool_version != expected.tool_version
                    or operation.digest != expected.digest or operation.args != expected.args
                    or operation.preconditions != expected.preconditions or operation.resource_key != expected.resource_key
                    or operation.effect != expected.effect or operation.idempotency_key != action.idempotency_key
                    or operation.tool_call_id != expected.call_key[1] or operation.generation > identity.generation):
                raise GuardViolation("WooCommerce operation binding changed")
            segment = (await uow.session.execute(select(tables.run_segments.c.segment_id).where(
                *in_scope(tables.run_segments, uow.scope), tables.run_segments.c.run_id == run.run_id,
                tables.run_segments.c.generation == identity.generation,
                tables.run_segments.c.segment_id == identity.segment_id,
                tables.run_segments.c.ended_at.is_(None)))).scalar_one_or_none()
            attempts = (await uow.session.execute(select(tables.outbox_events.c.payload).where(
                *in_scope(tables.outbox_events, uow.scope), tables.outbox_events.c.run_id == run.run_id,
                tables.outbox_events.c.op_id == operation.op_id, tables.outbox_events.c.type == "operation.attempt")
                .order_by(tables.outbox_events.c.seq))).scalars().all()
            if (segment is None or not attempts or attempts[-1].get("generation") != identity.generation
                    or any(payload.get("tool") != operation.tool or payload.get("purpose", "tool") != "tool"
                           for payload in attempts)):
                raise GuardViolation("WooCommerce attempt binding changed")
            first = len(attempts) == 1 and operation.generation == identity.generation and not run.cancel_requested
            return "first" if first else "observe"

    async def save_credentials(self, key_value, secret_value, *, expected_key_revision, expected_secret_revision):
        # Saving cannot assert verification. The existing service records the
        # actual probe after both writes; failure leaves honest unverified rows.
        for ref, value, expected in ((self._probe.destination.auth.key, key_value, expected_key_revision),
                (self._probe.destination.auth.secret, secret_value, expected_secret_revision)):
            await self._service.put(self._owner, ref.secret, PutCredential(value=value,
                kind="http", expected_revision=expected))
        return await self._service.probe(self._owner, self._probe.ref.secret)

    async def _with_connector(self, operation, *, writing=False, recheck=None, before_write=None, capture=None):
        service, actor, declared = self._service, self._owner, self._probe
        retained = []
        def refused():
            return (ToolOutcome.uncertain if writing else ToolOutcome.no_effect_failure)(
                model_result={"error": "woocommerce_request_unavailable"})
        async def perform():
            try:
                # P82: this call is bound to the pair as stored when it begins; a change after this read is refused below.
                async with service._kernel.host.units(scope_of(actor)) as pin_uow:
                    probe = await pin_current(pin_uow, actor, declared)
                if capture is not None:
                    capture.pinned = probe
                
                # Same policy-first, sorted group and compare-before-decrypt guarantee;
                # external key I/O precedes locks; send AND close stay inside custody.
                prepared = {}
                for ref, version in sorted(probe.credential_versions, key=lambda pair: pair[0].secret):
                    resolver = service._resolver(actor, ref.secret, revision=version)
                    candidate = await resolver._prepare(ref)
                    if not isinstance(candidate, tuple):
                        return refused()
                    prepared[ref.secret] = resolver, candidate
                async with service._kernel.host.units(scope_of(actor)) as uow:
                    # 04.96: the run row and policy come before every credential row, as in SQL.
                    run = None if capture is None else await capture.enter(uow)
                    current, matches = await locked_http_rows(service, uow, actor, probe)
                    # The key's test is only a test of THIS pair: its proof names the exact revisions of both values (a
                    # secret entered alone leaves the key's `last_test` "ok", which no longer says anything about it).
                    if (not matches or current[probe.ref.secret]["last_test"] != "ok"
                            or current[probe.ref.secret]["success_proof"] != _success_proof(probe)):
                        return refused()
                    fields = ("client_id", "tenant_id", "ref", "owner_subject_id", "revision",
                        "key_id", "kind", "destination", "nonce", "ciphertext")
                    for ref, (_, (observed, _)) in prepared.items():
                        if any(current[ref][name] != observed[name] for name in fields):
                            return refused()
                    if recheck is not None:
                        await recheck()
                    values = {}
                    for ref, (resolver, (observed, key)) in prepared.items():
                        value = resolver._decrypt(observed, key)
                        if not isinstance(value, Secret):
                            return refused()
                        values[ref] = value
                    async def secret(ref):
                        return values[ref.secret]
                    factory = service._http_client_factory or create_web_client
                    async with factory(max_response_bytes=probe.max_response_bytes) as client:
                        connector = WooCommerceConnector(_CheckedClient(client, recheck) if recheck is not None else client,
                            probe.destination, secret=secret,
                            timeout_s=probe.timeout_s, api_path=probe.path[:-len("/system_status")], before_write=before_write)
                        result = await operation(connector)
                        # The kit sanitizes decoded strings. A provider can also
                        # reflect a numeric credential as a JSON number; refuse
                        # that result whole rather than exposing a scalar echo.
                        secret_values = {value.reveal() for value in values.values()}
                        pending = [result.model_result, result.receipt]
                        while pending:
                            value = pending.pop()
                            if isinstance(value, Mapping):
                                pending.extend(value.values())
                            elif isinstance(value, (list, tuple)):
                                pending.extend(value)
                            elif type(value) in (int, float, bool) and str(value) in secret_values:
                                return refused()
                        if capture is not None and result.kind == OutcomeKind.SUCCESS:
                            # Inside the same custody unit: a failed sample refuses the whole read.
                            reference = await capture.completed(uow, run, result, secret_values)
                            if reference is not None:
                                retained.append((result, reference))
                    return result
            except Exception:
                return refused()
        result = await _bounded_http(perform, declared.timeout_s)
        if not isinstance(result, ToolOutcome):
            return refused()
        if retained and retained[0][0] is result:  # advertised only after the unit committed
            result = result.model_copy(update={"model_result": {**result.model_result, "quality_source": retained[0][1]}})
        return result

    async def search_products(self, query):
        return await self._with_connector(lambda connector: connector.search_products(query))
