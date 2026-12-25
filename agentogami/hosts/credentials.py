"""04.86 / authenticated write-only credential custody.

Policy's shared transaction lock then the owned ref's row lock last through
COMMIT. identities are immutable until restart; this does not promise a
lock on a future mutable external identity provider.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import asdict, fields, is_dataclass
import hashlib
import json
import re
from types import MappingProxyType

from sqlalchemy.exc import IntegrityError

from agentogami.adapters.secrets.sealed_pg import seal_from
from agentogami.connector_recipes import CONNECTOR_WRITE_SCOPE
from agentogami.contracts import GuardViolation, NotFound, PolicySpec, PrincipalKind, Secret, SecretRef, SecretUnavailable
from agentogami.hosts import credential_rows as rows
from agentogami.hosts.delivery_limits import RateLimiter
from agentogami.hosts.credential_http import HttpCredentialProbe, locked_http_rows, pin_current, probe_http
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.scopes import scopes_for


GRANT_UPDATE_S = 45.0   # NET-NEW: the row lock is held through one refresh (20 s, mcp_oauth.TIMEOUT_S) and the writes around it


# The references of a sign-in grant (client_mcp: `mcp_<name>_oauth`) belong to the sign-in routes alone
GRANT_REF = re.compile(r"^mcp_[a-z][a-z0-9_]{0,31}_oauth$")


class ReservedRef(GuardViolation):
    """The reference is a sign-in's (or the stored row is one): no key, no route and no helper's link may write it."""


TESTS_PER_MINUTE = 10   # per person: the free calls to a host the person chose (credential_routes.admit_test)


class KindClosed(GuardViolation):
    """The value is for a mail account or an SSH host, and this person holds `credentials.write` alone (a customer: the deploy file's
    `invite_grant`). That right connects an API, an MCP server and a database. A mail account also sends (the agent's emails and
    the live notices, some with no card per message), so it asks for the right to change things too, or for the client's staff."""


def check_kind(body, effective, staff):
    beyond = body.kind in ("smtp", "ssh") or isinstance(body.destination, dict) and body.destination.get("ssh") is not None
    if beyond and not staff and CONNECTOR_WRITE_SCOPE not in effective:
        raise KindClosed("this account cannot connect a mail account or an SSH host")


def check_not_grant(ref, row=None):
    if GRANT_REF.fullmatch(ref) or (row is not None and row["kind"] == "mcp_oauth"):
        raise ReservedRef("this reference holds a sign-in")
    if PASTED_REF.fullmatch(ref) or (row is not None and row["kind"] == PASTED_KIND):
        raise PastedRef("this reference holds a pasted key")


# A key the person pasted into a chat, held for them until their own click uses it for a connection or deletes it. Its row
# is kind `pasted` under a `pasted_<16 hex>` reference that run admission chose (hosts/pasted_keys.py). No resolver releases
# that kind (`_resolver`), no route or helper link writes such a reference (`check_not_grant`), and the ordinary list leaves it out.
PASTED_KIND = "pasted"
PASTED_REF = re.compile(r"^pasted_[0-9a-f]{16}$")


class LoginNeeded(ValueError):
    """A save without a login that the stored one cannot fill: only a database's change of schema keeps it."""


class PastedRef(ReservedRef):
    """The reference is a pasted key's: only run admission writes it, and only its owner's Use or Delete ends it."""


class DestinationMoved(GuardViolation):
    """The destination a key's card showed is not the one the connector naming the key sends it to now (or the card named
    one where no connector does): the value is not stored, and the card is read again."""


class HelperEntered(GuardViolation):
    """The credential's value was entered by a helper's link, not by its owner: the owner does not mark it."""


# What a read with an example value can say against a key or its address (adapters/http/recipe.key_error); a server's own fault says nothing
_READ_FAILURES = frozenset({'key_refused', 'token_refused', 'no_answer', 'address_not_public'})


def _success_proof(identity):
    """Private v1 receipt of the complete trusted probe, never plaintext or rows.

    Include dataclass tags: auth variants and exact typed success predicates
    must not alias. Only fixed probe declarations/bindings enter this digest.
    """
    def encode(value):
        if is_dataclass(value):
            return {'type': type(value).__qualname__,
                    'fields': {field.name: getattr(value, field.name) for field in fields(value)}}
        if isinstance(value, SecretRef):
            return value.model_dump(mode='json')
        raise TypeError('unsupported credential proof identity')
    canonical = json.dumps(['credential-success-v1', identity], default=encode,
                           sort_keys=True, separators=(',', ':'), allow_nan=False)
    return hashlib.sha256(canonical.encode('utf-8')).hexdigest()


def _card(row, *, entered=False):
    """The metadata of one credential. `entered` (05.56) adds who put the current value there and when
    (`entered_by`, `entered_at`; None for a value stored before 0036): the client's list shows it, the designer's
    and the blueprint's projections do not need it."""
    names = ('ref', 'kind', 'revision', 'key_id', 'verified_read_only_at', 'last_test', 'last_tested_at', 'dedicated', 'dedicated_mark',
             *(('entered_by', 'entered_at') if entered else ()))
    return {**{name: (row[name].isoformat() if hasattr(row[name], 'isoformat') else row[name])
               for name in names}, 'destination': _card_destination(row)}


def _card_destination(row):
    """Only the approved typed nonsecret destination, never custody fields."""
    if row["kind"] == "smtp" and row["destination"] is not None:
        # The mail account's server, sender and allowed recipients (credential_routes.check_smtp_destination)
        from agentogami.hosts.credential_routes import SMTP_FIELDS
        return {key: value for key, value in dict(row["destination"]).items() if key in SMTP_FIELDS}
    if row["kind"] == "http":
        # What an API key is bound to (what its card showed when the value was entered); None when not bound
        destination = row["destination"]
        return dict(destination) if isinstance(destination, dict) and set(destination) in ({"origin"}, {"tool", "hosts"}) else None
    if row["kind"] not in {"postgresql", "mysql"}:
        return None
    from agentogami.adapters.sql import SqlDestination, SqlSshRoute
    fields = dict(row["destination"])
    ssh = fields.pop("ssh", None)
    result = asdict(SqlDestination(**fields))
    if ssh is not None:
        route = SqlSshRoute.from_metadata(ssh)
        result["ssh"] = {**asdict(route), "credential": route.credential.secret}
    return result


def _smtp_proof(row):
    """What a mail account's login test is a test OF: its revision and the destination it logged in to."""
    return 'smtp-login:' + hashlib.sha256(json.dumps([row['revision'], row['destination']], sort_keys=True,
                                                      separators=(',', ':')).encode('utf-8')).hexdigest()


def client_mcp_identity(declaration):
    from agentogami.client_mcp import identity_of
    return identity_of(declaration)


class CredentialService:
    def __init__(self, kernel, authority, *, _probe_driver=None, _http_probes=(), _http_client_factory=None):
        self._kernel, self._authority = kernel, authority
        self._config = kernel.client.deploy.credentials
        self._probe_driver = _probe_driver
        self.test_limit = RateLimiter(window_seconds=60.0, max_requests=TESTS_PER_MINUTE)   # credential_routes.admit_test
        # A mail account card is tested through the SMTP seam of the kernel's own mail binder (the public dialler in
        # production; a test's fake SMTP server), so the Test button and the agent reach the same server the same way
        self._smtp_session = getattr(getattr(getattr(kernel, 'composer', None), '_email', None), 'open_session', None)
        registry = {}
        for probe in _http_probes:
            if not isinstance(probe, HttpCredentialProbe) or probe.key in registry:
                raise ValueError("HTTP probes must be unique trusted declarations")
            registry[probe.key] = probe
        self._http_probes = MappingProxyType(registry)
        self._http_client_factory = _http_client_factory

    async def _authorize(self, uow, actor):
        revision = await current_revision(uow)
        current = await self._authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
        if (self._config is None or actor.client_id != self._kernel.host.settings.client_id
                or actor.kind != PrincipalKind.USER or current is None
                or current.principal.kind != PrincipalKind.USER or current.principal.client_id != actor.client_id
                or current.principal.tenant_id != actor.tenant_id or current.principal.subject_id != actor.subject_id
                or revision is None):
            raise NotFound("no credential authority")
        effective = scopes_for(actor.scopes & current.principal.scopes, current.roles,
                               PolicySpec.model_validate(revision.content))
        if "credentials.write" not in effective:
            raise NotFound("no credential authority")
        return effective, current.client_staff

    async def list(self, actor):
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            found = await rows.listing(uow, actor)
        return [_card(row, entered=True) for row in found if row["kind"] != PASTED_KIND]

    # ---- keys pasted into a chat ------------------------------------------------------------------------------------

    async def store_pasted(self, actor, ref, value):
        """Seal `value`, a key the actor pasted into a chat, as their pending key `ref` (kind `pasted`, revision 0). A replay of
        the same message (the same request key, so the same `ref`) finds the row and stores nothing more. Raises NotFound with
        no credential authority here, as `put` does; the caller then drops the key instead."""
        if not PASTED_REF.fullmatch(ref):
            raise GuardViolation("not a pasted key reference")
        try:
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._authorize(uow, actor)
                row = await rows.owned(uow, ref, actor, lock=True)
                if row is not None:
                    return
                config = self._config
                now = self._kernel.clock()
                sealed = {"client_id": actor.client_id, "tenant_id": actor.tenant_id, "ref": ref,
                    "owner_subject_id": actor.subject_id, "key_id": config.active_key_id, "revision": 0,
                    "kind": PASTED_KIND, "destination": None}
                nonce, ciphertext = await seal_from(self._kernel.host.secrets, config.keys[config.active_key_id], value, sealed)
                await rows.insert_sealed(uow, {**sealed, "nonce": nonce, "ciphertext": ciphertext, "created_by": actor.subject_id,
                    "created_at": now, "entered_by": actor.subject_id, "entered_at": now, "verified_read_only_at": None,
                    "last_test": None, "probe_generation": 0, "last_tested_at": None})
        except IntegrityError:
            return   # the same message's replay stored it first

    async def pasted(self, actor):
        """The actor's pending pasted keys, metadata only: the reference and when it was stored."""
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            found = await rows.listing(uow, actor)
        return [{"ref": row["ref"], "revision": row["revision"], "stored_at": row["created_at"].isoformat()}
                for row in found if row["kind"] == PASTED_KIND]

    async def _pasted_row(self, uow, actor, ref):
        await self._authorize(uow, actor)
        row = await rows.owned(uow, ref, actor, lock=True) if PASTED_REF.fullmatch(ref) else None
        await self._authorize(uow, actor)
        if row is None or row["kind"] != PASTED_KIND:
            raise NotFound("no pasted key")
        return row

    async def use_pasted(self, actor, ref, target, expected_revision):
        """The owner's click "use it for <connection>": the pending key `ref` becomes the value of their key `target` (an API key,
        kind `http`, bound by `put` to the connector that names it, exactly as if they had typed it on that card), and the pending
        row ends. Only a pending key moves this way, never an ordinary key (that would copy a key to where its card never sent it);
        `target` is never a sign-in or another pending key (`check_not_grant`)."""
        from agentogami.hosts.credential_routes import PutCredential
        check_not_grant(target)
        keys = await self._grant_keys()
        async with self._kernel.host.units(scope_of(actor)) as uow:
            row = await self._pasted_row(uow, actor, ref)
            value = self._grant_text(row, keys)
        await self.put(actor, target, PutCredential(value=value, kind="http", expected_revision=expected_revision))
        await self.delete_pasted(actor, ref)

    async def delete_pasted(self, actor, ref):
        """The owner's click "delete it": the pending key `ref` is gone. Nothing else can be deleted this way."""
        async with self._kernel.host.units(scope_of(actor)) as uow:
            row = await self._pasted_row(uow, actor, ref)
            await rows.delete_pasted(uow, row)

    async def stored_destination(self, actor, ref):
        """The destination the actor stored for `ref` as its card shows it (`_card_destination`), or None: nothing stored,
        none recorded, or no credential authority here (a host with no credential keys, a person without the scope). Metadata
        only; never a value."""
        try:
            listed = await self.list(actor)
        except NotFound:
            return None
        return next((row["destination"] for row in listed if row["ref"] == ref), None)

    async def current_tests(self, actor, refs):
        """Metadata-only current-success projection; never resolve, decrypt or probe.

        Reuse custody's policy-first sorted dependency locks. Each root has its
        own UOW so overlapping groups cannot invert the established lock order.
        Legacy success without a receipt remains unverified after restart.
        """
        from agentogami.adapters.sql import SqlBinding
        from agentogami.hosts import http_recipes
        from agentogami.hosts.credential_sql import locked_sql_rows
        root = getattr(getattr(self._kernel, 'client', None), 'root', None)
        cards = []
        for ref in sorted(set(refs)):
            # W7a review (6): the connector recipe that tests this key now (read before any lock, a file read)
            recipe = await asyncio.to_thread(http_recipes.recipe_for, root, actor, ref)
            mcp = None
            if recipe is None:
                # Item C: the key of an MCP server the person connected is tested by listing its tools (see `probe`)
                from types import SimpleNamespace
                from agentogami.hosts import client_mcp
                mcp = await asyncio.to_thread(client_mcp.find, root, (actor.client_id, actor.tenant_id, actor.subject_id), ref=ref)
                if mcp is not None:
                    recipe = SimpleNamespace(version=client_mcp_identity(mcp[1]))
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._authorize(uow, actor)
                row = await rows.owned(uow, ref, actor)
                if row is None:
                    continue
                if row['kind'] == 'mcp_oauth':
                    cards.append(await self._grant_card(row, mcp))
                    continue
                identity, matches = None, False
                if row['kind'] in {'postgresql', 'mysql'}:
                    identity = SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                        SecretRef(secret=ref), row['revision'], row['destination'])
                    if identity.ssh is not None:
                        group, matches = await locked_sql_rows(self, uow, actor, identity)
                        current = group[ref]
                    else:
                        current = await rows.owned(uow, ref, actor, lock=True)
                        matches = (current is not None and current['revision'] == row['revision']
                                   and current['kind'] == row['kind'] and current['destination'] == row['destination'])
                elif row['kind'] == 'smtp':
                    # A mail account's pass is its login test on this exact revision and destination
                    current = await rows.owned(uow, ref, actor, lock=True)
                    matches = (current is not None and current['kind'] == 'smtp' and current['revision'] == row['revision']
                               and current['destination'] == row['destination'])
                    identity = ['http-recipe', _smtp_proof(row)]
                else:
                    identity = self._http_probes.get((actor.client_id, actor.tenant_id, actor.subject_id, ref))
                    if row['kind'] == 'http' and identity is not None:
                        identity = await pin_current(uow, actor, identity)   # P82: the proof is of the pair as stored now
                        group, matches = await locked_http_rows(self, uow, actor, identity)
                        current = group[ref]
                    else:
                        current = await rows.owned(uow, ref, actor, lock=True)
                        # W7a: a connector recipe's probe recorded its proof on this exact revision (a new value clears it,
                        # credential_rows.replace), naming the recipe it ran: a pass is current only for the recipe that
                        # tests this key now (review (6): a newer connector naming the key needs its own test).
                        matches = (row['kind'] == 'http' and recipe is not None and current is not None
                                   and current['revision'] == row['revision'] and current['kind'] == 'http')
                        identity = ['http-recipe', recipe.version] if recipe is not None else None
                await self._authorize(uow, actor)  # after all row-lock waits
                if current is not None:
                    ok = (matches and current['last_test'] == 'ok' and current['last_tested_at'] is not None
                          and current['success_proof'] == _success_proof(identity)
                          and (current['kind'] in ('http', 'smtp') or current['verified_read_only_at'] is not None))
                    cards.append({**_card(current), 'current_success': bool(ok)})
        return cards

    async def put(self, actor, ref, body, *, entry=None):
        """Seal and store one value for the actor's own ref. `entry` (05.56) is a helper's link: `entry.by` is who entered
        the value and `entry.consume(uow, now)` marks the link used INSIDE this transaction (it raises when the link is no
        longer live), so a link is spent if and only if its value was saved. Without it the actor entered the value. A body
        without a value keeps the stored database login for the new schema (`_kept_value`)."""
        conflict = False
        if body.kind == "http":
            body = await self._bound(actor, ref, body)
        keys = await self._grant_keys() if body.value is None else None
        try:
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._authorize(uow, actor)
                row = await rows.owned(uow, ref, actor, lock=True)
                check_kind(body, *await self._authorize(uow, actor))  # after any row-lock wait
                check_not_grant(ref, row)
                expected = None if row is None else row["revision"]
                if body.expected_revision != expected:
                    raise GuardViolation("credential revision changed")
                entered_at = self._kernel.clock()
                if entry is not None:
                    await entry.consume(uow, entered_at)
                entered_by = actor.subject_id if entry is None else entry.by
                value = body.value
                if value is None:
                    value = self._kept_value(row, body, keys)
                    entered_by, entered_at = row["entered_by"], row["entered_at"]   # the login is who entered it, and when
                config = self._config
                sealed = {"client_id": actor.client_id, "tenant_id": actor.tenant_id, "ref": ref,
                    "owner_subject_id": actor.subject_id, "key_id": config.active_key_id,
                    "revision": 0 if row is None else row["revision"] + 1,
                    "kind": body.kind, "destination": body.destination}
                nonce, ciphertext = await seal_from(self._kernel.host.secrets,
                    config.keys[config.active_key_id], value, sealed)
                async def recheck():
                    await self._authorize(uow, actor)
                    current = await rows.owned(uow, ref, actor, lock=True)
                    if current is None or current["revision"] != (0 if row is None else row["revision"] + 1):
                        raise GuardViolation("credential revision changed")
                uow.before_commit(recheck)
                if row is None:
                    await rows.insert_sealed(uow, {**sealed, "revision": 0, "nonce": nonce,
                        "ciphertext": ciphertext, "created_by": actor.subject_id,
                        "created_at": entered_at, "entered_by": entered_by, "entered_at": entered_at,
                        "verified_read_only_at": None, "last_test": None,
                        "probe_generation": 0, "last_tested_at": None})
                else:
                    await rows.replace(uow, row, kind=body.kind, key_id=config.active_key_id,
                        nonce=nonce, ciphertext=ciphertext, destination=body.destination,
                        entered_by=entered_by, entered_at=entered_at)
        except IntegrityError:
            conflict = True
        if conflict:
            raise GuardViolation("credential revision changed")

    def _kept_value(self, row, body, keys):
        """The stored database login, for a save that changes the schema of its address and nothing else: the password
        goes only where it was already sent. Any other change (and an unchanged address) asks for the login again."""
        old = dict(row["destination"] or {}) if row is not None and row["kind"] == body.kind else {}
        new = dict(body.destination)
        if not old or old.pop("schema", None) == new.pop("schema", None) or old != new:
            raise LoginNeeded("enter the login again")
        return self._grant_text(row, keys)

    async def _bound(self, actor, ref, body):
        """An API key is bound, with its value and in the sealed record, to the origin the connector naming it sends it to
        (`http_recipes.recipe_for`, the same lookup its test uses): the card showed that origin, and a body that names another
        one (the connector was staged again in between) is refused, nothing stored. A key no connector names stays unbound."""
        from agentogami.hosts import http_recipes
        root = getattr(getattr(self._kernel, 'client', None), 'root', None)
        try:   # Or the client MCP server, or the custom tool, that names the key (`http_recipes.card_destination`)
            current = await asyncio.to_thread(http_recipes.card_destination, root, actor, ref)
        except ValueError:
            raise DestinationMoved("the connector's destination cannot be checked") from None
        if body.destination is not None and body.destination != current:
            raise DestinationMoved("the connector's destination changed")
        return body if current is None else body.model_copy(update={"destination": current})

    # ---- item C2: a sign-in grant of an MCP server, kind `mcp_oauth` ---------------------------------------------
    # The grant is one JSON text that the sign-in routes and the refresh write; no route of the client, no connector and no
    # key helper (`http_recipes.secret_of` releases `http` only) can read or write it. Same sealing, owner and authority as
    # `put`. The text is never returned to a caller that is not the MCP sign-in code.

    async def _grant_keys(self):
        config = self._config
        if config is None:
            raise NotFound("no credential authority")
        return {key_id: await self._kernel.host.secrets.resolve(ref) for key_id, ref in config.keys.items()}

    def _grant_text(self, row, keys):
        from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
        value = SealedSecretResolver._decrypt(row, keys.get(row["key_id"]))
        if not isinstance(value, Secret):
            raise SecretUnavailable(row["ref"], value)
        return value.reveal()

    async def _grant_card(self, row, mcp):
        """What the build card and the designer's facts read of a sign-in: an `http` credential whose test passed exactly while
        the grant is ready for the server's current address and scope. Never the grant's text."""
        from agentogami.hosts import mcp_oauth
        ready = False
        try:
            grant = mcp_oauth.parse(self._grant_text(row, await self._grant_keys()))
            declaration = None if mcp is None else mcp[1]
            ready = (grant is not None and grant["status"] == "ready" and declaration is not None
                     and grant["url"] == declaration["url"] and grant.get("scope") == declaration["auth"].get("scope"))
        except (SecretUnavailable, NotFound):
            pass
        return {**_card(row), "kind": "http", "destination": None, "current_success": ready,
                "last_test": "ok" if ready else "needs_sign_in"}

    async def grant_get(self, actor, ref):
        """(revision, text) of the actor's own grant, or (None, None) when there is none; no lock. NotFound for a ref that is
        another person's or not a grant."""
        keys = await self._grant_keys()
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor)
        if row is None:
            return None, None
        if row["kind"] != "mcp_oauth":
            raise NotFound("no owned grant")
        return row["revision"], self._grant_text(row, keys)

    async def grant_update(self, actor, ref, change):
        """Run `change(revision, text)` under the grant's row lock and write what it returns: `change` gives `(result, new_text)`
        and `new_text` None writes nothing. It may await a network call (the refresh); an error it raises writes nothing. The
        write is a new revision, sealed with the active key; the policy and the owner are checked again before the commit."""
        keys = await self._grant_keys()
        config = self._config
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor, lock=True)
            await self._authorize(uow, actor)  # after any row-lock wait
            if row is not None and row["kind"] != "mcp_oauth":
                raise NotFound("no owned grant")
            result, text = await asyncio.wait_for(
                change(None if row is None else row["revision"], None if row is None else self._grant_text(row, keys)), GRANT_UPDATE_S)
            if text is None:
                return result
            entered_at = self._kernel.clock()
            sealed = {"client_id": actor.client_id, "tenant_id": actor.tenant_id, "ref": ref, "owner_subject_id": actor.subject_id,
                      "key_id": config.active_key_id, "revision": 0 if row is None else row["revision"] + 1, "kind": "mcp_oauth",
                      "destination": None}
            nonce, ciphertext = await seal_from(self._kernel.host.secrets, config.keys[config.active_key_id], text, sealed)

            async def recheck():
                await self._authorize(uow, actor)
            uow.before_commit(recheck)
            if row is None:
                await rows.insert_sealed(uow, {**sealed, "revision": 0, "nonce": nonce, "ciphertext": ciphertext,
                    "created_by": actor.subject_id, "created_at": entered_at, "entered_by": actor.subject_id,
                    "entered_at": entered_at, "verified_read_only_at": None, "last_test": None, "probe_generation": 0,
                    "last_tested_at": None})
            else:
                await rows.replace(uow, row, kind="mcp_oauth", key_id=config.active_key_id, nonce=nonce, ciphertext=ciphertext,
                    destination=None, entered_by=actor.subject_id, entered_at=entered_at)
        return result

    async def set_dedicated(self, actor, ref, dedicated, *, expected_revision, expected_mark):
        """The owner marks (or unmarks) a database "this database belongs only to this client". Only the authenticated
        owner's own database credential, at the revision and the count of marks they saw; the brain has no route here. A login a
        helper entered (05.56) is not marked: the owner's word is for a credential they entered themselves. The value, the
        revision and the test are untouched, so a pinned query keeps working; the next build and Go live read the mark again."""
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor, lock=True)
            await self._authorize(uow, actor)  # after any row-lock wait
            if row is None or row["kind"] not in {"postgresql", "mysql"}:
                raise NotFound("no owned database credential")
            if row["entered_by"] not in (None, actor.subject_id):   # None: stored before 0036, when only the owner could store
                raise HelperEntered("a helper entered this login; enter it yourself to mark it")
            if row["revision"] != expected_revision:
                raise GuardViolation("credential revision changed")
            await rows.mark_dedicated(uow, row, dedicated, expected_mark)
            async def recheck():
                await self._authorize(uow, actor)
            uow.before_commit(recheck)

    def _resolver(self, actor, ref, *, revision=None, generation=None, _custody=None, _recheck=None):
        """Private per-invocation binding; never installed in Host/Composer."""
        async def read_owned(requested):
            if requested.secret != ref:
                raise NotFound("no owned credential")
            async with self._kernel.host.units(scope_of(actor)) as uow:
                await self._authorize(uow, actor)
                row = await rows.owned(uow, ref, actor)
                if row is not None and revision is not None and row["revision"] != revision:
                    raise NotFound("credential revision changed")
                if row is not None and row["kind"] == PASTED_KIND:
                    raise NotFound("no owned credential")   # A pending pasted key is released to nothing
                return row

        @asynccontextmanager
        async def release_scope(requested, observed, binding):
            custody = (lambda: self._kernel.host.units(scope_of(actor))) if _custody is None else _custody
            async with custody() as uow:
                await self._authorize(uow, actor)  # policy lock precedes credential lock
                current = await rows.owned(uow, ref, actor, lock=True)
                await self._authorize(uow, actor)  # after the row-lock wait
                fields = ("client_id", "tenant_id", "ref", "owner_subject_id", "revision",
                          "key_id", "kind", "destination", "nonce", "ciphertext")
                if (requested.secret != ref or current is None or current["kind"] == PASTED_KIND
                        or any(current[name] != observed[name] for name in fields)
                        or (revision is not None and current["revision"] != revision)
                        or (generation is not None and current["probe_generation"] != generation)):
                    raise NotFound("credential revision changed")
                if binding is not None:
                    from agentogami.adapters.sql import SqlBinding
                    if (current["kind"] not in {"postgresql", "mysql"} or binding != SqlBinding.from_metadata(
                            actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret=ref),
                            str(current["revision"]), current["destination"])):
                        raise NotFound("credential binding changed")
                if _recheck is not None:
                    await _recheck(uow)
                yield  # held through plaintext release and bounded SQL helper I/O

        keys = {} if self._config is None else self._config.keys
        from agentogami.hosts.credential_sql import SqlCredentialResolver
        return SqlCredentialResolver(read_owned, keys, self._kernel.host.secrets, _release_scope=release_scope,
            service=self, actor=actor, ref=ref, revision=revision, generation=generation,
            custody=_custody, recheck=_recheck)

    def _probe_root_of(self, actor, ref):
        """The ref of the key whose registered probe also reads `ref`, when `ref` is the companion (a WooCommerce shop's
        consumer secret): one probe pins and sends both values, so the companion has no test of its own and is tested WITH its
        key. None for a ref that has a probe of its own or is in no probe."""
        owner = (actor.client_id, actor.tenant_id, actor.subject_id)
        if (*owner, ref) in self._http_probes:   # a ref with a probe of its own is tested by it, whatever other probes also read it
            return None
        for probe in self._http_probes.values():
            if probe.key[:3] == owner and probe.ref.secret != ref and any(item.secret == ref for item, _ in probe.credential_versions):
                return probe.ref.secret
        return None

    async def _checked_by_a_read(self, uow, actor, row, recipe):
        """The key's test for a connector whose every read needs a value: there is no request the platform could send by itself, so
        nothing is sent and the answer is what the last try of a read with an example found (`read_checked`), else that the key is
        saved and not checked yet. A press on the card's button never takes that check back."""
        from agentogami.adapters.http.recipe import KEY_NOT_CHECKED
        if row['last_test'] == 'ok' and row['success_proof'] == _success_proof(['http-recipe', recipe.version]):
            return {"ok": True, "error": None, "sent": False}
        if row['last_test'] in _READ_FAILURES:
            return {"ok": False, "error": row['last_test'], "sent": False}
        if row['last_test'] != KEY_NOT_CHECKED:
            await self._record_check(uow, actor, row, KEY_NOT_CHECKED, None)
        return {"ok": False, "error": KEY_NOT_CHECKED, "sent": False}

    async def _record_check(self, uow, actor, row, outcome, proof):
        async def recheck():
            await self._authorize(uow, actor)
        uow.before_commit(recheck)
        await rows.tested(uow, await rows.begin_probe(uow, row), tested_at=self._kernel.clock(), verified_at=None,
                          outcome=outcome, success_proof=proof)

    async def read_checked(self, actor, ref, *, revision, recipe, error):
        """Records what a try of one read with an example value said about the key it was sent with (`recipe.key_error`: None, or
        the kind of the failure): that read is the key's check when `recipe` has no read without a value. Only a decided answer is kept,
        for exactly the revision that was tried; an address that does not answer today takes no earlier pass back."""
        proof = _success_proof(['http-recipe', recipe.version])
        if recipe.probe is not None or (error is not None and error not in _READ_FAILURES):
            return
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor, lock=True)
            await self._authorize(uow, actor)
            if row is None or row['kind'] != 'http' or row['revision'] != revision:
                return
            passed = row['last_test'] == 'ok' and row['success_proof'] == proof
            if (passed and error in (None, 'no_answer', 'address_not_public')) or (error is not None and row['last_test'] == error):
                return
            await self._record_check(uow, actor, row, error or 'ok', None if error else proof)

    async def probe(self, actor, ref, *, expected_revision=None, free_sql=False):
        from agentogami.adapters.sql import MySQLDriver, PostgresDriver, SqlBinding, SqlHelper
        root = self._probe_root_of(actor, ref)
        if root is not None:
            # The key's revision is not the companion's, so the caller's `expected_revision` does not carry over; the probe
            # pins the exact revisions of both values itself.
            return await self.probe(actor, root)
        from agentogami.hosts import http_recipes
        # W7a: the connector recipe that names this key now (a file read, before any lock)
        named = await asyncio.to_thread(http_recipes.recipe_for, getattr(getattr(self._kernel, 'client', None), 'root', None), actor, ref)
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor, lock=True)
            await self._authorize(uow, actor)
            if row is None or (expected_revision is not None and row["revision"] != expected_revision):
                raise NotFound("no owned credential")
            http_probe = self._http_probes.get((actor.client_id, actor.tenant_id, actor.subject_id, ref))
            if row["kind"] == "http" and http_probe is None and named is not None and named.probe is None:
                return await self._checked_by_a_read(uow, actor, row, named)
            row = await rows.begin_probe(uow, row)
            if row["kind"] == "http" and http_probe is not None:
                # P82: this test is bound to the pair as it is stored NOW (a card entered after the app started is tested at
                # its own revision); an entry that lands before the final check below still ends it as credential_changed.
                http_probe = await pin_current(uow, actor, http_probe)
            async def recheck_start():
                await self._authorize(uow, actor)
            uow.before_commit(recheck_start)
        result = {"ok": False, "error": "probe_unsupported"}
        recipe = None
        if row["kind"] == "http" and http_probe is not None:
            result = await probe_http(self, actor, row, http_probe)
        elif row["kind"] == "http":
            # W7a: a connector recipe the person owns that declares this key tests it with its probe
            recipe = named
            if recipe is not None:
                result = await http_recipes.probe(self, actor, ref, recipe, client_factory=self._http_client_factory)
            else:
                # Item C: a key of an MCP server the person connected is tested by listing the server's tools
                from types import SimpleNamespace
                from agentogami.hosts import client_mcp
                found = await asyncio.to_thread(client_mcp.find, getattr(getattr(self._kernel, 'client', None), 'root', None),
                                                (actor.client_id, actor.tenant_id, actor.subject_id), ref=ref)
                if found is not None:
                    recipe = SimpleNamespace(version=client_mcp_identity(found[1]))
                    result = await client_mcp.probe(self, actor, ref, found,
                                                    platform=getattr(self._kernel, '_products', None) is not None)
        if row["kind"] == "smtp":
            # A mail account is tested by logging in to its server and quitting; no message is sent
            from types import SimpleNamespace as _Proof
            from agentogami.hosts.email import probe_card
            result = await probe_card(self, actor, ref, row, open_session=self._smtp_session)
            recipe = _Proof(version=_smtp_proof(row))
        if row["kind"] in {"postgresql", "mysql"}:
            binding = SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret=ref),
                str(row["revision"]), row["destination"])
            async def authorize(current_actor, current_binding, action):
                async with self._kernel.host.units(scope_of(current_actor)) as uow:
                    await self._authorize(uow, current_actor)
                    current = await rows.owned(uow, ref, current_actor)
                    return (current is not None and current["revision"] == row["revision"]
                        and current["destination"] == row["destination"]
                        and current["probe_generation"] == row["probe_generation"] and action == "probe"
                        and current_binding == binding)
            async def no_rows(*args):
                return False
            driver = ((PostgresDriver() if row["kind"] == "postgresql" else MySQLDriver())
                      if self._probe_driver is None else self._probe_driver)
            if free_sql and row["kind"] == "postgresql":
                # A login a free-SQL access reads may not read past its grants (pg_read_server_files,
                # pg_read_all_data); the same probe, on a copy of the driver with the stricter check
                import copy
                driver = copy.copy(driver)
                driver.strict_grants = True
            helper = SqlHelper(binding=binding,
                secrets=self._resolver(actor, ref, revision=row["revision"], generation=row["probe_generation"]),
                driver=driver,
                authorize_metadata=authorize, authorize_rows=no_rows)
            outcome = await helper.probe(actor)
            result = {"ok": outcome.ok, "error": outcome.error}
            if getattr(outcome, "tables", None) is not None:
                result["tables"] = outcome.tables   # what was checked: the login reads this many tables of the schema
            from agentogami.adapters.sql import connection_failure
            if connection_failure(outcome.error) is not None:
                # The stage that failed, in one plain sentence for the card and the brain (no secret, no address)
                result["message"] = connection_failure(outcome.error)
        async with self._kernel.host.units(scope_of(actor)) as uow:
            await self._authorize(uow, actor)
            if row["kind"] in {"postgresql", "mysql"} and binding.ssh is not None:
                from agentogami.hosts.credential_sql import locked_sql_rows
                current_refs, matches = await locked_sql_rows(self, uow, actor, binding)
                current = current_refs[ref]
                if not matches:
                    result = {"ok": False, "error": "credential_changed"}
            elif row["kind"] == "http" and http_probe is not None:
                current_refs, matches = await locked_http_rows(self, uow, actor, http_probe)
                current = current_refs[ref]
                if not matches:
                    # Complete THIS captured probe as failed under current
                    # authority. Common root version/destination/generation
                    # checks and rows.tested CAS below still protect newer work.
                    result = {"ok": False, "error": "credential_changed"}
            else:
                current = await rows.owned(uow, ref, actor, lock=True)
            await self._authorize(uow, actor)
            if current is None or current["revision"] != row["revision"] or current["destination"] != row["destination"]:
                return {"ok": False, "error": "credential_changed"}
            if current["probe_generation"] != row["probe_generation"]:
                return {"ok": False, "error": "probe_superseded"}
            async def recheck():
                await self._authorize(uow, actor)
            uow.before_commit(recheck)
            tested_at = self._kernel.clock()
            accepted = await rows.tested(uow, row, tested_at=tested_at,
                verified_at=tested_at if result["ok"] and row["kind"] in {"postgresql", "mysql"} else None,
                outcome="ok" if result["ok"] else result["error"],
                success_proof=_success_proof(['http-recipe', recipe.version] if recipe is not None
                                             else http_probe if row['kind'] == 'http' else binding)
                    if result['ok'] else None)
            if not accepted:
                return {"ok": False, "error": "probe_superseded"}
        return result
