"""W7a: the host side of connector recipes (finding B1-02; (1), (2); design section 8.3, section 12.7).

`RecipeTools.bind` gives each connector tool of an assembled spec its real body: at every call the owner's stored
credentials are read host-side (`CredentialService._resolver`, the same custody a database login has: current
authority, `credentials.write`, the row's owner) and one request goes through the HTTP kit (`adapters/http/recipe.call`).
The key, and an OAuth2 token, live only inside that call; the kit redacts them from every answer.

WR1: a connector write runs only after dispatch admitted it under the client's approval (compose
gives it the deployment's `connector.write` reviewer). Its body sends once; an error after the request may have left is
`uncertain`, never "nothing was sent" (I7). In a self-test world (`fake_writes`) a write goes to the fake of the client's
API built from the connector's declaration (`recipe.fake_transport`), never the live system: no client, key or token of
the live API is touched for it.

`recipe_for` finds the recipe that declares a credential ref, for the key's test: a generated module in the client root
that the person owns and that names the ref (the newest, when a connector was proposed again). The same lookup serves
the credential card's Test in Studio, the brain's test_connection and the served agent's test that Go live runs. A recipe whose every
read needs a value has no such test: the brain's first try of a read with an example value is the check (hosts/brain_trials.py).

This is the key helper of recipes use it now; brain-written code is to use it too (W7b).
"""
from __future__ import annotations

import asyncio
import collections
import logging
import weakref

from agentogami.adapters.http import recipe
from agentogami.adapters.http.connector import TokenCache
from agentogami.adapters.http.web import create_web_client
from agentogami.connector_recipes import IDENTIFIERS_LIMITED_MESSAGE, LOOKUP_LIMITED_MESSAGE, NOT_FOUND_SINGLE_MESSAGE, same_value
from agentogami.contracts import (SecretErrorKind, SecretRef, SecretUnavailable, SpecRejected,
                                ToolOutcome)
from agentogami.hosts.designed_delegation import parent_name

_log = logging.getLogger(__name__)
MAX_RESPONSE_BYTES = 1_048_576   # = create_web_client's default (NET-NEW 1 MiB there): a bounded JSON answer
# RF-27 / a verified lookup's failed tries (a factor that does not match, a record that does not exist), counted in a
# sliding window before any request. PROPOSED: three wrong tries is what a person mistyping needs; the limit one lookup shares
# among all visitors stops a guesser who takes a fresh anonymous session for every try (the widget's own per-address limit bounds how
# fast sessions come). Website visitors only: the client's team and API keys look up as much as their work needs.
LOOKUP_WINDOW_S = 3600.0
LOOKUP_REFUSALS_KEPT = 256   # NET-NEW (batch 4): the limit refusals a process keeps in memory, newest first out; each is also logged
LOOKUP_FAILURES_PER_VISITOR = 3
LOOKUP_FAILURES_PER_AGENT = 30
# PROPOSED: different identifiers one website visitor may ask about in the window. Order numbers often run in sequence, so a
# guesser may hit somebody's record every time and never fail; a customer asks about a few of his own, as often as he likes. It slows
# such a walk; one who opens a fresh session for every ten is bounded only by the sessions one address may open.
LOOKUP_IDENTIFIERS_PER_VISITOR = 10
NOT_FOUND_MESSAGE = ('No record matches both values the visitor gave. Say only that: never guess, and never say whether the '
                     'record exists.')


def _failure(error, message):
    return ToolOutcome.no_effect_failure(model_result={'error': error, 'message': message})


class LookupLimits:
    """What bounds a website visitor's verified lookups on this host, a connector's and a saved query's alike: his own failed tries,
    the failed tries all visitors share on one lookup, and how many different identifiers he asks about. In memory, per process."""

    def __init__(self, clock=None):
        import time
        self._clock = clock or time.monotonic
        self._failures = {}         # RF-27: a visitor, or the lookup all of them share -> the times of failed lookups
        self._identifiers = {}      # (visitor, connector or login, tool) -> {identifier: when it was first asked}
        self._turns = weakref.WeakValueDictionary()
        # RF-27: (client, subject, tool) of each lookup refused by a limit (logged too); the newest LOOKUP_REFUSALS_KEPT only
        self.refusals = collections.deque(maxlen=LOOKUP_REFUSALS_KEPT)

    async def look(self, principal, source, name, identifier, ask, limited):
        """The answer of `ask()`, which returns (True found, False not found, None could not be checked; the answer), or
        `limited(the limit's message)` when one is met: then nothing is asked. `identifier` is the one value of a lookup by one
        identifier, else None. Staff, members of the team and API keys are neither refused nor counted. A try holds its place in the
        counts from before it is sent until it finds a record, and one visitor's tries take turns, so tries sent side by side meet the
        same limits as one after another, and side by side questions about real records are all answered."""
        from agentogami.hosts.delivery_widget import website_visitor
        if principal is not None and not website_visitor(principal):
            return (await ask())[1]
        account = (getattr(principal, 'client_id', None), getattr(principal, 'tenant_id', None))
        visitor = (*account, getattr(principal, 'subject_id', None))
        shared = (*account, source, name)
        async with self._turns.setdefault(visitor, asyncio.Lock()):
            message = (LOOKUP_LIMITED_MESSAGE if len(self._window(visitor)) >= LOOKUP_FAILURES_PER_VISITOR
                       or len(self._window(shared)) >= LOOKUP_FAILURES_PER_AGENT else
                       IDENTIFIERS_LIMITED_MESSAGE if identifier is not None and not self._new((visitor, source, name), identifier) else None)
            if message is not None:
                self.refusals.append((visitor[0], visitor[2], name))
                _log.warning('verified lookup refused by its limit: tool %s', name)
                return limited(message)
            now, found = self._clock(), None
            for key in (visitor, shared):
                self._failures.setdefault(key, []).append(now)
            try:
                found, answer = await ask()
                return answer
            finally:
                if found is not False:   # a record, or no answer to learn from: not a failed try
                    for key in (visitor, shared):
                        if now in self._failures.get(key, ()):
                            self._failures[key].remove(now)

    def _window(self, key):
        cutoff = self._clock() - LOOKUP_WINDOW_S
        self._failures = {held: live for held, times in self._failures.items() if (live := [moment for moment in times if moment > cutoff])}
        return self._failures.setdefault(key, [])

    def _new(self, key, given):
        """Counts `given`; False when the visitor asked about his full number of different ones in the window."""
        now = self._clock()
        self._identifiers = {held: live for held, asked in self._identifiers.items()
                             if (live := {value: at for value, at in asked.items() if at > now - LOOKUP_WINDOW_S})}
        asked = self._identifiers.setdefault(key, {})
        if given.casefold() not in asked and len(asked) >= LOOKUP_IDENTIFIERS_PER_VISITOR:
            return False
        asked.setdefault(given.casefold(), now)
        return True


class RecipeTools:
    """The connector tools of the specs this host assembles. One token cache per process (OAuth2). `owner` (a self-test
    world's) admits only that person's connectors; so does `spec_owner` (our platform's: a spec's name -> the (tenant, subject)
    who owns its workspace, as for the MCP servers, hosts/client_mcp.py): a connector module is a file anyone could name in
    their own spec, and its key is its owner's. A delivered host has neither."""

    def __init__(self, credentials, *, authority, env, client_factory=None, owner=None, spec_owner=None, fake_writes=False,
                 clock=None, limits=None):
        self.credentials, self.authority, self.env = credentials, authority, env
        self._factory = client_factory
        self._only = owner
        self._spec_owner = spec_owner
        self._fake_writes = fake_writes is True   # WR1: a self-test world's writes reach only the fake of the API
        self.fake_effects = []                     # what the fake received (the world's own record; tests read it)
        self.tokens = TokenCache()
        self.limits = limits or LookupLimits(clock)   # shared with the saved queries' lookups of the same host

    @property
    def lookup_refusals(self):
        return self.limits.refusals

    def bind(self, ref, bindings):
        """`bindings` with each connector tool's inert body replaced; the declaration (its ToolSpec) is unchanged."""
        bodies, result = {}, []
        for tool in bindings:
            marker = getattr(getattr(tool, 'fn', None), '_agentogami_http_recipe', None)
            if marker is None:
                result.append(tool)
                continue
            declaration, name = marker
            key = recipe.version(declaration)
            if key not in bodies:
                found = recipe.decode(declaration)     # the kit's own constructors check it again
                if found.owner[0] != ref.client_id:
                    raise SpecRejected({'refusals': [f'tools.modules.{found.name}.owner: a connector of another client '
                                                     'cannot be part of this agent']})
                if self._only is not None and found.owner != self._only:
                    raise SpecRejected({'refusals': ['a self-test uses only connectors of the person it tests for']})
                if self._spec_owner is not None and found.owner[1:] != self._spec_owner(parent_name(ref.name)):
                    raise SpecRejected({'refusals': [f'tools.modules.{found.name}.owner: the connector belongs to another person, so it cannot be part '
                                                     'of this agent']})
                bodies[key] = {item.spec.name: item for item in recipe.tools_of(declaration, self._call_for(found))}
            # WR1 review 1: the host's own declaration of the same content-addressed source (spec, body and, for a write,
            # its lost-response fixture bound to both), never the module's
            result.append(bodies[key][name])
        return tuple(result)

    def _call_for(self, found):
        async def body(action, context, name):
            tool = found.tool(name)
            principal = _run_principal(action) if any(tool.get(mark) for mark in ('visitor', 'lookup', 'public')) else None
            return await self.call(found, name, dict(action.prepared.args), principal=principal)
        return body

    def _visitor_args(self, found, name, args, principal):
        """RF-27 / (args, None) with a visitor-bound read's argument filled from the run's signed visitor, or (None,
        the refusal before any request). Every other read is unchanged."""
        tool = found.tool(name)
        bound = tool.get('visitor')
        if not bound:
            return args, None
        from agentogami.hosts.delivery_widget import SIGN_IN_NEEDED_MESSAGE, bind_visitor
        kind = next(param['type'] for param in tool['params'] if param['name'] == bound)
        filled, refused = bind_visitor(bound, int if kind == 'integer' else str, principal, args)
        if refused == 'sign_in_needed':
            return None, _failure('sign_in_needed', SIGN_IN_NEEDED_MESSAGE)
        if refused is not None:
            return None, _failure(refused, 'The visitor\'s id is filled in by the platform, never given as an argument, '
                                  'so nothing was sent.')
        return filled, None

    async def _lookup(self, found, name, args, principal, send):
        """RF-27 / a verified lookup. A visitor's failed tries are counted first (`LookupLimits`: no request past a limit); the API is
        asked by the other factors; the answer is shown only when it is one record whose own `field` equals the visitor's factor
        (trimmed, case folded). "Not yours" and "not found" are the same answer. A lookup by one identifier (`single`) asks the API by
        it and shows the one record that carries that value, whatever else the API answered; a blank value asks nothing. Fields the
        tool does not keep are cut after the check."""
        tool = found.tool(name)
        lookup = tool['lookup']
        single = lookup.get('single') is True
        given = args.get(lookup['param'])
        missing = _failure('not_found', NOT_FOUND_SINGLE_MESSAGE.format(param=lookup['param']) if single else NOT_FOUND_MESSAGE)
        if single:
            text = '' if given is None else str(given).strip()
            if not text:
                return missing
            sent = {**args, lookup['param']: text if isinstance(given, str) else given}
        else:
            sent = {key: value for key, value in args.items() if key != lookup['param']}

        async def ask():
            outcome = await send(sent)
            result = outcome.model_result if isinstance(outcome.model_result, dict) else {}
            status = result.get('status')
            if outcome.kind.value == 'success':
                record = matched(tool, result.get('body'), given)
                if record is None:
                    return False, missing
                return True, ToolOutcome.success(model_result={'status': status, 'body': recipe.kept(tool, record)})
            if isinstance(status, int) and 400 <= status < 500:
                return False, missing
            return None, _failure('lookup_unavailable', 'The lookup could not be checked right now, so nothing is shown. Tell '
                                  'the visitor to try again later.')
        return await self.limits.look(principal, found.name, name, text if single else None, ask,
                                      lambda message: _failure('lookup_limited', message))

    def _client(self):
        factory = self._factory or create_web_client
        return factory(max_response_bytes=MAX_RESPONSE_BYTES)

    async def _owner(self, found):
        current = await self.authority.current(*found.owner)
        return None if current is None else current.principal

    async def call(self, found, name, args, *, principal=None):
        writing = not recipe.is_read(found.tool(name))
        if writing and self._fake_writes:
            return await self._fake_call(found, name, args)
        tool = found.tool(name)
        if tool.get('public') or (tool.get('lookup') or {}).get('single'):
            # nothing else in the call says whose visitor this is, so the run's own identity must be the connector's account
            if principal is None or (principal.client_id, principal.tenant_id) != found.owner[:2]:
                _log.warning('a read was refused: the visitor is not of the account the connector belongs to (tool %s)', name)
                return _failure('connector_unavailable', 'This connector belongs to another account, so nothing was sent.')
        args, refused = self._visitor_args(found, name, args, principal)
        if refused is not None:
            return refused
        if tool.get('lookup'):
            return await self._lookup(found, name, args, principal, lambda sent: self._send(found, name, sent, whole=True))
        return await self._send(found, name, args)

    async def _send(self, found, name, args, *, whole=False):
        writing = not recipe.is_read(found.tool(name))
        started = False
        try:
            owner = await self._owner(found)
            if owner is None:
                return _failure('connector_unavailable', 'The person whose key this connector uses has no access '
                                'here any more, so nothing was sent.')
            refused = await destination_refusal(self.credentials, owner, found)
            if refused is not None:   # Nothing is sent to an address the client's card did not bind the key to
                return _failure(DESTINATION_CHANGED, refused)
            async with self._client() as client:
                started = True
                return await recipe.call(found, name, args, client=client, secret=secret_of(self.credentials, owner, found),
                                         env=self.env, tokens=self.tokens, whole=whole)
        except Exception:   # noqa: BLE001 - a host error's text could hold a request detail; the model gets a plain one
            if writing and started:
                # I7: the kit classifies every answer itself, so an error here came after the request may have left
                return ToolOutcome.uncertain(model_result={'error': 'outcome_unknown', 'message': 'The request may or '
                    'may not have changed data in the client\'s system. It is not sent again: tell the client to check.'})
            return _failure('connector_unavailable', 'The connector could not send the request, so nothing was sent.')

    async def _fake_call(self, found, name, args):
        """WR1: a self-test's write, sent to the fake of the client's API built from the connector's declaration. No key
        is resolved and no live client is made: the fake needs neither, and nothing reaches the client's system."""
        from dataclasses import replace
        import httpx
        offline = replace(found, contract=replace(found.contract, auth=None))
        transport = recipe.fake_transport(found, effects=self.fake_effects)
        async with httpx.AsyncClient(transport=transport, trust_env=False) as client:
            outcome = await recipe.call(offline, name, args, client=client, secret=None, env=self.env)
        if outcome.kind.value == 'success':
            return ToolOutcome.success(receipt=outcome.receipt, model_result={**outcome.model_result, 'note':
                'Self-test: sent to a stand-in of the client\'s API built from its description; nothing changed in '
                'their system.'})
        return outcome


def _run_principal(action):
    """RF-27 / the principal of the run whose dispatch authorized exactly this call (the run's immutable identity, as
    the kept queries and the shop read it), or None, which a read tied to the visitor treats as not signed in."""
    from agentogami.kernel.dispatch.capability import authorized_action
    from agentogami.kernel.dispatch.namespaces import namespace_context
    authority, call = namespace_context()
    identity = getattr(getattr(authority, 'deps', None), 'identity', None)
    if (authority is None or call is None or identity is None or authorized_action() is not action
            or action.prepared.call_key[0] != identity.run_id or action.generation != identity.generation):
        return None
    return identity.principal


def matched(tool, body, given):
    """What a verified lookup's tool may show of the API's whole answer: the one record whose own field is `given`, or None."""
    lookup = tool['lookup']
    if lookup.get('single') is True:
        return _exact_record(body, lookup['field'], given)
    record = _one_record(body)
    return record if record is not None and same_value(_field(record, lookup['field']), given) else None


def carries(tool, body):
    """Whether any record of the API's answer has the lookup's own field; None for an answer with no record to look in."""
    records = [body] if isinstance(body, dict) else [item for item in body if isinstance(item, dict)] if isinstance(body, list) else []

    def held(value, parts):
        if isinstance(value, list):
            return any(held(item, parts) for item in value)
        return not parts or (isinstance(value, dict) and parts[0] in value and held(value[parts[0]], parts[1:]))
    return held(records, tool['lookup']['field'].split('.')) if records else None


def field_names(body, limit=40):
    """The names of an answer's fields on its first two levels, nested ones with dots; names of a field's form only, never a value."""
    from agentogami.connector_recipes import field_path
    names = {}

    def walk(value, before):
        for item in value if isinstance(value, list) else [value]:
            for key, inner in item.items() if isinstance(item, dict) else ():
                if field_path(path := '.'.join((*before, str(key)))) and '.' not in str(key):
                    if isinstance(inner, (dict, list)) and not before:
                        walk(inner, (str(key),))
                    names.setdefault(path)
    walk(body, ())
    return list(names)[:limit]


def _one_record(body):
    """A lookup's answer is one record: a JSON object, or a list holding exactly one (row cap 1); anything else is none."""
    if isinstance(body, list) and len(body) == 1:
        body = body[0]
    return body if isinstance(body, dict) else None


def _exact_record(body, path, given):
    """The one record of `body` whose own `path` is `given`, or None (no such record, or more than one). The record is the object
    that holds the field; of what surrounds it only the way to it is left, and a list on that way is searched and cut to it: a
    careless API that answers with its whole list, or with other records beside this one, shows a visitor one entry of it, and nothing
    says how many others there are."""
    found = _matching([body] if isinstance(body, dict) else body, path.split('.'), given)
    return found[0][0] if len(found) == 1 else None


def _matching(value, parts, given):
    """What is left of `value` around each match, one item per match."""
    if isinstance(value, list):
        return [[left] for item in value if isinstance(item, dict) for left in _matching(item, parts, given)]
    if not isinstance(value, dict) or parts[0] not in value:
        return []
    if len(parts) == 1:
        return [value] if same_value(value[parts[0]], given) else []
    return [{parts[0]: left} for left in _matching(value[parts[0]], parts[1:], given)]


def _field(record, path):
    for part in path.split('.'):
        if not isinstance(record, dict) or part not in record:
            return None
        record = record[part]
    return record


# Why a stored key is not sent (a fixed word for the brain, the card and Go live's credential test; never a value or a host)
DESTINATION_CHANGED = 'destination_changed'
DESTINATION_WORDS = ('The key {ref} was entered for another address than the one this connector sends to now, so it was not '
                     'sent. The client sees both addresses on the key\'s card and enters the key again there for the new one.')


class DestinationRefused(SecretUnavailable):
    """The key helper refused a key bound elsewhere (`release_refusal`); a caller may name it (`DESTINATION_WORDS`)."""


def binding_of(destination) -> str | None:
    """What an `http` key's typed destination binds it to, as one comparable string: the origin of a connector or an
    MCP server, or `tool:<module>` for a custom tool (whose code runs with the key, so the key is bound to that exact code)."""
    if not isinstance(destination, dict):
        return None
    if isinstance(destination.get('origin'), str):
        return destination['origin']
    return 'tool:' + destination['tool'] if isinstance(destination.get('tool'), str) else None


def bound_origin(row) -> str | None:
    """What an `http` key is bound to (its typed destination, entered with the value on the client's card), or None for a
    key stored before or entered when nothing named it."""
    return binding_of(row.get('destination') if row is not None else None)


def release_refusal(row, ref: str, destinations, version) -> str | None:
    """None when `row` (an `http` credential) may be sent where its caller sends it, else `DESTINATION_CHANGED`. Pure.

    `destinations` is the calling connector's {ref: origin} (`connector_recipes.destinations_of`) and `version` its recipe
    version; both None for a caller that is not a connector recipe (an MCP server's key, a custom tool's). A bound key goes only
    to a connector that sends it to exactly its origin, and to no other caller. A key with no recorded destination (stored before
    or before any connector named it) goes only to the exact connector version its stored passing test names (the one the
    client tested it with on its card); anything else needs the client again, so nothing the model stages can redirect it."""
    bound = bound_origin(row)
    if bound is not None:
        return None if destinations is not None and destinations.get(ref) == bound else DESTINATION_CHANGED
    if destinations is None:
        return None
    from agentogami.hosts.credentials import _success_proof
    tested = row.get('last_test') == 'ok' and row.get('success_proof') == _success_proof(['http-recipe', version])
    return None if tested else DESTINATION_CHANGED


def mcp_use(declaration):
    """({ref: origin}, identity) of a client MCP server's key: the server's address, and the identity its key test records."""
    from agentogami import client_mcp
    from agentogami.hosts.credentials import client_mcp_identity
    try:
        return {client_mcp.ref_of(declaration): recipe.origin_of(declaration['url'])}, client_mcp_identity(declaration)
    except ValueError:
        return _UNCHECKABLE, None


def tool_use(declaration):
    """({ref: 'tool:<module>'}, module) of a custom tool's keys: its code runs with them and its network is not limited to
    the hosts it declares, so a key goes only to the exact code version the client's card was shown for."""
    from agentogami import custom_tools
    module = custom_tools.module_name(declaration)
    return {ref: 'tool:' + module for ref in custom_tools.refs_of(declaration)}, module


def secret_of(credentials, owner, found=None, *, use=None):
    """The kit's `secret(ref)` over `owner`'s stored credentials, read and decrypted at each use (no cache).

    Only an `http` credential is released (W7a review (1)): a database login, an ssh key or any other kind stays with its
    own trusted helper, whatever ref a connector names, the way the shop's custody refuses any other
    kind (credential_http.locked_http_rows). The release is pinned to the revision whose kind was read, so a value replaced
    in between (a new revision, maybe of another kind) is refused by the custody's own revision check. `found` is the
    connector recipe that sends it (None: another caller) and the key goes only where `release_refusal` allows. `use` is the
    ({ref: binding}, version) of an MCP server or a custom tool (`mcp_use`, `tool_use`) in place of a connector."""
    destinations, version = use if use is not None else (_destinations(found), None if found is None else found.version)

    async def secret(ref: SecretRef):
        prepared = await credentials._resolver(owner, ref.secret)._prepare(ref)
        if not isinstance(prepared, tuple) or prepared[0]['kind'] != 'http':
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        refused = DESTINATION_CHANGED if destinations is _UNCHECKABLE else release_refusal(prepared[0], ref.secret, destinations, version)
        if refused is not None:
            _log.warning('a key was not sent: %s for ref %s (connector %s)', refused, ref.secret,
                         None if found is None else recipe.module_name(found.declaration))
            raise DestinationRefused(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        return await credentials._resolver(owner, ref.secret, revision=prepared[0]['revision']).resolve(ref)
    return secret


async def destination_refusal(credentials, owner, found=None, *, use=None, refs=None) -> str | None:
    """The named refusal for a call before anything is sent (the brain's try, a built agent's call, the key's test):
    `DESTINATION_WORDS` for the first ref that `release_refusal` refuses, else None. `found` is a connector recipe; or
    `use` and `refs` for an MCP server or a custom tool. A ref with no stored key is not this check's (the call reports it)."""
    destinations, version = use if use is not None else (_destinations(found), found.version)
    for ref in (refs if refs is not None else recipe.refs_of(found.declaration)):
        try:
            prepared = await credentials._resolver(owner, ref)._prepare(SecretRef(secret=ref))
        except Exception:   # noqa: BLE001 - a key that cannot be read is the call's own failure, reported as before
            continue
        if isinstance(prepared, tuple) and prepared[0]['kind'] == 'http' and (destinations is _UNCHECKABLE or release_refusal(
                prepared[0], ref, destinations, version) is not None):
            return DESTINATION_WORDS.format(ref=ref)
    return None


def card_destination(client_root, actor, ref):
    """The typed destination an `http` key card shows and storing binds, from what names `ref` now (blocking): a
    connector's origin, else a client MCP server's origin, else a custom tool's module and the hosts it declares; None when
    nothing names it. Raises ValueError for an address that cannot be normalised (nothing is bound to it)."""
    found = recipe_for(client_root, actor, ref)
    if found is not None:
        return {'origin': recipe.destinations_of(found.declaration)[ref]}
    from agentogami import client_mcp
    from agentogami.hosts import client_mcp as host_mcp, custom_tools as host_tools
    owner = (actor.client_id, actor.tenant_id, actor.subject_id)
    server = None if client_root is None else host_mcp.find(client_root, owner, ref=ref)
    if server is not None and client_mcp.auth_of(server[1])[0] != 'oauth':
        return {'origin': recipe.origin_of(server[1]['url'])}
    tool = host_tools.tool_for(client_root, actor, ref)
    if tool is not None:
        module, declaration = tool
        return {'tool': module, 'hosts': list(declaration['egress'])}
    return None


_UNCHECKABLE = object()   # A connector whose destination cannot be normalised: its keys are never sent


def _destinations(found):
    """{ref: origin} of a connector recipe, None for another caller, `_UNCHECKABLE` when its address cannot be normalised."""
    if found is None:
        return None
    try:
        return recipe.destinations_of(found.declaration)
    except ValueError:
        return _UNCHECKABLE


def recipe_for(client_root, actor, ref):
    """The recipe (adapters/http/recipe.Recipe) whose auth names `ref` and whose owner is `actor`, from the generated
    connector modules of `client_root`; the newest when several do; None when none does."""
    from pathlib import Path
    from agentogami.kernel.compose.kept_queries import _module_text
    if client_root is None:
        return None
    source = Path(client_root).absolute() / 'src'
    owner = (actor.client_id, actor.tenant_id, actor.subject_id)
    found = []
    try:
        candidates = sorted(source.glob(recipe.PREFIX + '*')) if source.is_dir() else []
    except OSError:
        return None
    for folder in candidates:
        try:
            declaration = recipe.read_declaration(folder.name, _module_text(client_root, folder.name))
            decoded = recipe.decode(declaration)
            if decoded.owner == owner and ref in recipe.refs_of(declaration):
                found.append(((folder / '__init__.py').stat().st_mtime_ns, folder.name, decoded))
        except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
            continue
    return max(found, key=lambda item: item[:2])[2] if found else None


def _environment(credentials):
    deploy = getattr(getattr(credentials._kernel, 'client', None), 'deploy', None)
    return getattr(deploy, 'environment', 'prod')


async def probe(credentials, actor, ref, found, *, client_factory=None):
    """The recipe's key test with `actor`'s stored values: {'ok', 'error'} (a word, never the answer)."""
    try:
        if await destination_refusal(credentials, actor, found) is not None:
            return {'ok': False, 'error': DESTINATION_CHANGED}   # The key's test sends it nowhere its card did not bind it
        factory = client_factory or create_web_client
        async with factory(max_response_bytes=MAX_RESPONSE_BYTES) as client:
            return await recipe.probe(found, client=client, secret=secret_of(credentials, actor, found),
                                      env=_environment(credentials))
    except Exception:   # noqa: BLE001
        return {'ok': False, 'error': 'http_probe_failed'}


def stage(bound, name, draft, *, operations=None, probe=None, auth=None, public=None, keep=None, lookup=None,
          runs=None):
    """W7a: the host's half of `propose_connector`: the draft as a connector declaration owned by the authenticated
    person of `bound` (the designer's build destination), written as its generated module in the client root.
    Returns what the brain needs: {'module', 'refs', 'tools', 'probe', 'hosts'}. Raises recipe.RecipeRefused (plain
    words for the brain). The module is content-addressed, so writing it again is the same file."""
    import os
    from pathlib import Path
    from agentogami.kernel.compose.kept_queries import _module_text
    from agentogami.kernel.compose.skill_pins import _source_directory
    principal, root = bound.principal, Path(bound.client.root).absolute()
    owner = {'client_id': principal.client_id, 'tenant_id': principal.tenant_id, 'subject_id': principal.subject_id}
    if probe is None:
        # the first selected read that takes no argument tests the key (`is_read`: a GET is safe by HTTP's own rules)
        trial = recipe.declaration_of(draft, name=name, owner=owner, operations=operations, auth=auth, public=public or (), keep=keep,
                                      lookup=lookup, runs=runs)
        probe = next((tool['name'] for tool in trial['tools']
                      if recipe.is_read(tool) and not any(p['required'] for p in tool['params'])), None)
    declaration = recipe.declaration_of(draft, name=name, owner=owner, operations=operations, probe=probe, auth=auth,
                                        public=public or (), keep=keep, lookup=lookup, runs=runs)
    module, source = recipe.module_name(declaration), recipe.source_of(declaration)
    folder = root / 'src' / module
    if (root / 'src').exists():
        _source_directory(root / 'src')     # the reviewed no-link walk, as kept-query staging uses
    else:
        (root / 'src').mkdir()
    if folder.exists():
        if _module_text(root, module) != source:
            raise recipe.RecipeRefused('a connector module with this content already exists and differs; ask the '
                                       'operator to look at the server')
    else:
        folder.mkdir()
        path = folder / '__init__.py'
        with open(path, 'x', encoding='utf-8', newline='\n') as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
    return {'module': module, 'refs': list(recipe.refs_of(declaration)), 'hosts': recipe.hosts_of(declaration),
            'tools': [tool['name'] for tool in declaration['tools']], 'probe': probe,
            'writes': [tool['name'] for tool in declaration['tools'] if not recipe.is_read(tool)],
            'runs': {tool['name']: tool['runs'] for tool in declaration['tools'] if tool.get('runs')},   # the client's answers on them
            'visitor_reads': recipe.visitor_reads(declaration),   # RF-27: who on a public door may call each read
            'kept': {tool['name']: tool['keep'] for tool in declaration['tools'] if tool.get('keep')},
            'auth': None if declaration['auth'] is None else declaration['auth']['kind']}
