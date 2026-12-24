"""Item C (design 10.5, 8.3): the host side of an MCP server a client connected.

`ClientMcp.bind(declaration)` gives compose what it needs to reach one such server and nothing more: the owner's custody as
the key resolver (the key is read at every request and never kept: `http_recipes.secret_of`, the key helper of (2)),
the guard that decides where the server may be (our platform: public addresses only; a client's own delivered host, by the
operator's container flag, its private network too), and in a self-test the stand-in that takes the place of every write.
"""
from __future__ import annotations

import json
import os
import time
from collections.abc import Mapping
from dataclasses import replace
from typing import Any

from agentogami.adapters.mcp import McpGuard
from agentogami.contracts import EffectClass, Secret, SecretErrorKind, SecretUnavailable

ENV_FLAG = 'AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK'
STAND_IN_ANSWER = 'Self-test: the call was recorded by a stand-in; nothing was sent to the connected server.'


def private_network_allowed(environ: Mapping[str, str] | None = None, *, platform: bool) -> bool:
    """Whether MCP servers may be on a private network: only a client's own delivered host, and only when its operator set
    the container flag. `platform` is true for our own hosts (the brain's host, which has the product layer); Go live's
    containers get the flag forced off by the deployer. A spec, the brain and the client never decide it."""
    return (not platform) and (os.environ if environ is None else environ).get(ENV_FLAG) == '1'


class _Custody:
    """A `SecretResolver` over the owner's stored credentials, read and decrypted at each use (no cache).

    C2: for a server that is signed in to (`declaration` with `auth.kind` `oauth`) the value is the grant's access token,
    renewed before it expires (`mcp_oauth.Grants`, single flight); a grant that is gone is `NeedsSignIn`, which the adapter
    turns into "sign in again". Without a declaration, or for a key, it is the owner's stored `http` key."""

    def __init__(self, credentials, authority, owner, *, declaration=None, allow_private=False, client_factory=None,
                 clock=time.time, relay=None):
        self._credentials, self._authority, self._owner = credentials, authority, owner
        self._declaration, self._allow_private = declaration, allow_private
        self._client_factory, self._clock = client_factory, clock
        # A Go live agent's sign-in tokens come from the platform (`hosts/mcp_token_relay.TokenRelay`); None: from custody here
        self._relay = relay

    def for_declaration(self, declaration, *, allow_private, client_factory=None):
        return _Custody(self._credentials, self._authority, self._owner, declaration=declaration, allow_private=allow_private,
                        client_factory=client_factory or self._client_factory, clock=self._clock, relay=self._relay)

    def _signed_in(self) -> bool:
        from agentogami import client_mcp
        return self._declaration is not None and client_mcp.auth_of(self._declaration)[0] == 'oauth'

    def _grants(self, principal):
        from agentogami import client_mcp
        from agentogami.adapters.http.mcp_guard import mcp_client_factory
        from agentogami.hosts import mcp_oauth
        declaration, ref = self._declaration, client_mcp.ref_of(self._declaration)
        factory = self._client_factory or mcp_client_factory(allow_private_network=self._allow_private, limit=mcp_oauth.RESPONSE_LIMIT)
        return mcp_oauth.Grants(mcp_oauth.ServiceVault(self._credentials, principal, ref), ref=ref, url=declaration['url'],
                                scope=declaration['auth'].get('scope'), client_factory=factory, allow_private=self._allow_private,
                                clock=self._clock, key=self._owner)

    async def resolve(self, ref):
        current = await self._authority.current(*self._owner)
        if current is None:
            # the person whose key this is has no access here any more: nothing is sent
            raise SecretUnavailable(ref.secret, SecretErrorKind.NOT_CONFIGURED)
        if self._signed_in():
            if self._relay is not None:
                # A Go live agent holds no grant: the platform answers with this one server's token (in memory only)
                from agentogami import client_mcp
                return await self._relay.token(client_mcp.module_name(self._declaration))
            return await self._grants(current.principal).access_token()
        from agentogami.hosts.http_recipes import mcp_use, secret_of
        # The key goes only to the server address its card bound it to (no declaration: no bound key at all)
        use = None if self._declaration is None else mcp_use(self._declaration)
        return await secret_of(self._credentials, current.principal, use=use)(ref)

    async def lease(self, rejected: str | None = None):
        """The platform's side of a Go live agent's ask (`hosts/mcp_token_platform.py`): (the access token, the time it expires or
        None, whether that time is this token's: False when another process renewed the grant in between), through the same grant and the same one-refresh-at-a-time lock as the platform's own runs with this server.
        `rejected` is the sha256 of a token the server refused: when it is still the grant's, the grant is renewed first (once)."""
        import hashlib
        from agentogami.hosts import mcp_oauth
        current = await self._authority.current(*self._owner)
        if current is None:
            raise SecretUnavailable(self._declaration['auth']['ref'], SecretErrorKind.NOT_CONFIGURED)
        grants = self._grants(current.principal)
        if rejected is not None:
            grant = mcp_oauth.parse((await grants._vault.get())[1])
            access = None if grant is None else grant.get('access')
            if isinstance(access, str) and hashlib.sha256(access.encode('utf-8')).hexdigest() == rejected:
                await grants.rejected(Secret(access))
        token = await grants.access_token()
        grant = mcp_oauth.parse((await grants._vault.get())[1])
        known = grant is not None and grant.get('access') == token.reveal()
        return token, grant.get('expires_at') if known else None, known

    async def rejected(self, secret):
        """The server answered 401 to this token (`mcp_oauth.Grants.rejected`); only a sign-in has anything to do about it."""
        if not self._signed_in():
            return
        if self._relay is not None:
            from agentogami import client_mcp
            self._relay.rejected(client_mcp.module_name(self._declaration), secret)
            return
        current = await self._authority.current(*self._owner)
        if current is not None:
            await self._grants(current.principal).rejected(secret)


def guard_for(guard: McpGuard, declaration, secrets) -> McpGuard:
    """`guard` with what the server's declaration says about its key: the header it goes in, and the hook that tells a sign-in
    that its token was refused. Only the host's code calls this, from a declaration it read as data."""
    from agentogami import client_mcp
    kind, header = client_mcp.auth_of(declaration)
    return replace(guard, header=header, on_unauthorized=secrets.rejected if kind == 'oauth' and hasattr(secrets, 'rejected') else None)


class _Bound:
    def __init__(self, owner, credentials, authority, guard, client_mcp, declaration=None):
        self.secrets = _Custody(credentials, authority, owner, relay=client_mcp._token_relay)
        if declaration is not None:
            self.secrets = self.secrets.for_declaration(declaration, allow_private=guard.allow_private_network,
                                                        client_factory=client_mcp._oauth_client_factory)
            self.secrets._clock = client_mcp._clock
            guard = guard_for(guard, declaration, self.secrets)
        self.guard = guard
        self._owner = owner
        self._client_mcp = client_mcp

    def principal_check(self, ctx) -> bool:
        """Whether the RUN may use this server (its owner's key): the same deployment client and account always; on our own
        platform (`same_subject`) the same person too. The module is a file anyone could name in their own spec, so ownership
        is checked at every use, from the run's own principal (review S3). No principal: no."""
        principal = getattr(getattr(getattr(ctx, 'deps', None), 'identity', None), 'principal', None)
        if principal is None:
            return False
        client_id, tenant_id, subject_id = self._owner
        return (principal.client_id == client_id and principal.tenant_id == tenant_id
                and (not self._client_mcp._same_subject or principal.subject_id == subject_id))

    def stand_in(self, server_id: str, allow) -> dict | None:
        if not self._client_mcp._fake_writes:
            return None
        effects = self._client_mcp.fake_effects

        def fake(raw):
            def answer(args):
                effects.append((server_id, raw, dict(args)))
                return STAND_IN_ANSWER
            return answer
        return {raw: fake(raw) for raw, entry in allow.items() if entry.effect is not EffectClass.READ}

    def callback(self, toolset):
        if not self._client_mcp._fake_writes:
            return toolset.call_tool

        async def call(name, tool_args, ctx, tool):
            return await toolset.call_tool(name, tool_args, ctx, tool)
        call._agentogami_client_mcp = {'fake_writes': True}    # the self-test's eligibility check reads this (quality_starter)
        return call


class ClientMcp:
    """One per host. `owner` (a self-test world's) admits only that person's servers."""

    def __init__(self, credentials, *, authority, allow_private_network: bool = False, owner=None, fake_writes: bool = False,
                 same_subject: bool = False, spec_owner=None, accounts=None, oauth_client_factory=None, clock=time.time,
                 token_relay=None):
        self._credentials, self._authority = credentials, authority
        self._token_relay = token_relay    # A Go live agent's: its sign-in tokens come from the platform (hosts/mcp_token_relay.py)
        self._oauth_client_factory, self._clock = oauth_client_factory, clock    # tests: the sign-in server's transport and time
        self._spec_owner = spec_owner     # platform: spec name -> the (tenant, subject) who owns that workspace, or None
        self._accounts = None if accounts is None else frozenset(accounts)   # delivered: the accounts of its own deployment
        self._same_subject = same_subject is True    # our own platform: only the person who connected a server runs with it
        self.allow_private_network = allow_private_network is True
        self._only = owner
        self._fake_writes = fake_writes is True    # WR1: a self-test world's writes reach only the stand-in
        self.fake_effects: list[tuple[str, str, dict[str, Any]]] = []

    def admits_spec(self, spec, declaration: Mapping[str, Any]) -> bool:
        """Whether this spec may list this module at all (compose, before any connection): the module's owner must be the
        spec's own. A self-test world admits only its owner's servers (`bind`). On our platform the spec is a workspace's and the
        person must match; a delivered host's spec belongs to the accounts of its own deployment. A host that cannot say who
        owns the spec admits nothing."""
        owner = declaration['owner']
        if self._only is not None:
            return (owner['client_id'], owner['tenant_id'], owner['subject_id']) == tuple(self._only)
        if self._spec_owner is not None:
            who = self._spec_owner(spec.name)
            return who is not None and tuple(who) == (owner['tenant_id'], owner['subject_id'])
        return self._accounts is not None and owner['tenant_id'] in self._accounts

    def bind(self, declaration: Mapping[str, Any]) -> _Bound:
        owner = (declaration['owner']['client_id'], declaration['owner']['tenant_id'], declaration['owner']['subject_id'])
        if self._only is not None and owner != self._only:
            from agentogami.contracts import SpecRejected
            raise SpecRejected({'refusals': ['a self-test uses only MCP servers of the person it tests for']})
        return _Bound(owner, self._credentials, self._authority, McpGuard(allow_private_network=self.allow_private_network), self,
                      declaration)


# ---- the brain's half: connect a server, list and classify its tools, test its key (item C) ------------------------------------

# TEST SEAM ONLY. On our own platform the brain connects public https servers and nothing else; a journey test whose server is
# on loopback sets this to True. Nothing a spec, the brain, the client or the environment says reaches it.
PLATFORM_ALLOW_PRIVATE = False


def platform_guard() -> McpGuard:
    return McpGuard(allow_private_network=PLATFORM_ALLOW_PRIVATE)


# NET-NEW: what the brain reads of each tool's (untrusted) description and parameter names. It chooses by them which tools only read,
# so a description is shown up to 600 characters and the names up to 120, and an ellipsis says that something was cut; a long listing
# shares 16,000 for the descriptions, at least 160 for each tool.
DISCOVERED_DESCRIPTION_CHARS = 600
DISCOVERED_DESCRIPTION_FLOOR = 160
DISCOVERED_LISTING_CHARS = 16_000
DISCOVERED_PARAMETERS_CHARS = 120
# A tool that was cut is named as a read only after its longer text was read: the description as the agent's own model reads it
# (descriptions.MAX_DESCRIPTION_CHARS) and the parameter names up to 600 characters; one answer holds 16,000 bytes of them.
LONGER_DESCRIPTION_CHARS = 1_200
LONGER_PARAMETERS_CHARS = 600
# A listing over this many bytes may reach the brain as a stored result with a preview, so nothing in it counts as read whole
# (propose_connector's `max_result_tokens` is 40,000 bytes with the note around the list).
READ_WHOLE_BYTES = 32_000


def _described(definition, chars: int, parameter_chars: int) -> tuple[dict, bool]:
    """({'description', 'parameters'}, whether that is all of it): the server's own words of one tool, cleaned and cut."""
    from agentogami.adapters.mcp.descriptions import MAX_DESCRIPTION_CHARS, shown_description
    text = definition.get('description') or ''
    whole = len(text) <= min(chars, MAX_DESCRIPTION_CHARS)
    given = (definition.get('input_schema') or {}).get('properties')
    names, left = [], parameter_chars
    for name in given if isinstance(given, dict) else ():
        name = shown_description(str(name)) or ''
        if len(name) > left:
            names.append('\u2026')
            whole = False
            break
        names.append(name)
        left -= len(name)
    return {'description': text if len(text) <= chars else text[:chars - 1] + '\u2026', 'parameters': names}, whole


def _size(tools: list[dict]) -> int:
    return len(json.dumps(tools, ensure_ascii=False).encode('utf-8'))


def _longer(definitions, pins, tools) -> dict:
    """The answer to a name whose words were cut: the longer text of each such tool, as many as one answer holds (at least one; the
    rest at the next call), with `read_whole` for the draft to keep, so saying the names again is enough."""
    shown = []
    for tool in tools:
        item = {'name': tool, **_described(definitions.get(tool) or {}, LONGER_DESCRIPTION_CHARS, LONGER_PARAMETERS_CHARS)[0]}
        if shown and _size([*shown, item]) > DISCOVERED_LISTING_CHARS:
            break
        shown.append(item)
    return {'ok': False, 'tools': shown, 'read_whole': {item['name']: pins[item['name']] for item in shown},
            'error': ('The listing had cut the words of these tools, so no name was taken yet. Here is the longer text of each: read it, '
                      'then call mcp_discover again with every list whole, and in reads only the ones that change nothing. Where a text still '
                      'ends in an ellipsis there is more that nobody showed you: when you cannot tell, it is not a read.')}


def _owner_of(principal) -> tuple[str, str, str]:
    return (principal.client_id, principal.tenant_id, principal.subject_id)


def _declarations(client_root, owner):
    """[(mtime_ns, module, declaration)] of the MCP server modules of `owner` in `client_root` (inert reads, no import)."""
    from pathlib import Path
    from agentogami import client_mcp
    from agentogami.kernel.compose.kept_queries import _module_text
    source = Path(client_root).absolute() / 'src' if client_root is not None else None
    found = []
    try:
        folders = sorted(source.glob(client_mcp.PREFIX + '*')) if source is not None and source.is_dir() else []
    except OSError:
        return found
    for folder in folders:
        try:
            declaration = client_mcp.read_declaration(folder.name, _module_text(client_root, folder.name))
            if _owner_of_declaration(declaration) == tuple(owner):
                found.append(((folder / '__init__.py').stat().st_mtime_ns, folder.name, declaration))
        except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
            continue
    return found


def _owner_of_declaration(declaration):
    return tuple(declaration['owner'][key] for key in ('client_id', 'tenant_id', 'subject_id'))


def find(client_root, owner, *, name=None, ref=None):
    """(module, declaration) of the newest server module of `owner` with this server name or this key ref, or None."""
    from agentogami import client_mcp
    hits = [(stamp, module, declaration) for stamp, module, declaration in _declarations(client_root, owner)
            if (name is None or declaration['name'] == name) and (ref is None or client_mcp.ref_of(declaration) == ref)]
    if not hits:
        return None
    _, module, declaration = max(hits, key=lambda item: item[:2])
    return module, declaration


def _declared(client_root, owner, name, module):
    """The declaration of `module`, the one the workspace's own draft holds, when it is `owner`'s server `name`; else None. Never
    looked up by the name alone: the same person's other agent may have a server of that name at another address."""
    from agentogami import client_mcp
    from agentogami.kernel.compose.kept_queries import _module_text
    try:
        declaration = client_mcp.read_declaration(module, _module_text(client_root, module))
    except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
        return None
    return declaration if declaration['name'] == name and _owner_of_declaration(declaration) == tuple(owner) else None


def modules_of(client_root, owner, name):
    """Every module staged for this server name by `owner`, oldest first (the spec lists only the newest)."""
    return [module for _, module, declaration in sorted(_declarations(client_root, owner), key=lambda item: item[:2])
            if declaration['name'] == name]


def _write(client_root, declaration):
    import os
    from pathlib import Path
    from agentogami import client_mcp
    from agentogami.kernel.compose.kept_queries import _module_text
    from agentogami.kernel.compose.skill_pins import _source_directory
    root = Path(client_root).absolute()
    module, source = client_mcp.module_name(declaration), client_mcp.source_of(declaration)
    folder = root / 'src' / module
    if (root / 'src').exists():
        _source_directory(root / 'src')     # the reviewed no-link walk, as connector staging uses
    else:
        (root / 'src').mkdir()
    if folder.exists():
        if _module_text(root, module) != source:
            raise ValueError('a module with this content already exists and differs; ask the operator to look at the server')
    else:
        folder.mkdir()
        with open(folder / '__init__.py', 'x', encoding='utf-8', newline='\n') as stream:
            stream.write(source)
            stream.flush()
            os.fsync(stream.fileno())
    return module


def _naming_refusal(before, pins, not_read, vouched, reads, public, runs) -> str | None:
    """Why a listing's `reads`, `public` and `runs` cannot be taken, in plain words, or None. `before`: the entries of the listing the brain
    read last: a tool is named by the definition that was read, never blind and never after the server changed it."""
    from agentogami.client_mcp import unusable_names
    for tool in dict.fromkeys((*reads, *public, *runs)):
        if tool not in pins:
            usable = sorted(set(pins) - set(unusable_names(pins)))      # never a server's sentence among the platform's own words
            return f'the server has no tool named {tool[:120]!r}; its tools are: ' + ', '.join(usable[:40])
        if tool not in before:
            return ('list the tools first (propose_connector source mcp_discover without reads, public or runs), read what each one does, '
                    'then name them')
        if before[tool].get('schema') != pins[tool]:
            return (f'the server changed its tool {tool!r} since you read its listing; list the tools again without reads, public or '
                    'runs, read them, then name them')
        if tool in runs:
            if tool in vouched or tool in reads:
                return f'{tool!r} only reads, so it runs without asking already: runs is for the tools that change something'
            continue
        if tool in not_read:
            return (f'the server itself says that {tool!r} is not a read, so it asks the client on each call; leave it out of reads')
    for tool in public:
        if tool not in vouched and tool not in reads:
            return (f'{tool!r} is in public but not in reads: only a tool that reads can be public. Name it in reads too if it '
                    'only fetches or searches; leave it out if it changes anything')
    return None


def stage(bound, name, url, auth_kind='bearer', header=None, scope=None):
    """The host's half of `propose_connector source=mcp`: the server the client named, as a generated module owned by the
    authenticated person of `bound`. Our platform only: https, a public address (the guard checks again at each connection).
    `auth_kind` (C2): `bearer` (the default), `header` (the key goes in the header `header`), `none` (the server asks for no
    login) or `oauth` (a sign-in, optionally for `scope`); the key or the sign-in is entered on the client's card, never here.
    Returns {'module', 'name', 'ref' (None without a login), 'host', 'url', 'auth'}; raises ValueError in plain words."""
    from pathlib import Path
    from agentogami import client_mcp
    from agentogami.adapters.http.mcp_guard import checked_mcp_url
    from agentogami.adapters.http.web import WebRequestRefused
    principal, root = bound.principal, Path(bound.client.root).absolute()
    owner = {'client_id': principal.client_id, 'tenant_id': principal.tenant_id, 'subject_id': principal.subject_id}
    if not isinstance(url, str) or not (url.startswith('https://') or (PLATFORM_ALLOW_PRIVATE and url.startswith('http://'))):
        raise ValueError('the address of an MCP server must start with https:// (the key travels to it)')
    try:
        checked_mcp_url(url, PLATFORM_ALLOW_PRIVATE)
    except WebRequestRefused:
        raise ValueError('that address is not a public MCP server: it must be reachable on the internet, have no password or '
                         'key in it and no query string. Ask the client for the server\'s public address.') from None
    try:
        declaration = client_mcp.declaration_of(name=name, url=url, owner=owner, auth_kind=auth_kind, header=header, scope=scope)
    except ValueError:
        raise ValueError('the server\'s name must be a short lowercase word (letters, digits, single underscores), its '
                         'address a plain https address with no query string or password, a header name a plain word the platform '
                         'does not use itself, and a scope plain words separated by spaces') from None
    others = {d['name'] for _, _, d in _declarations(root, _owner_of(principal)) if d['name'] != name}
    if len(others) >= client_mcp.MAX_SERVERS:
        raise ValueError(f'at most {client_mcp.MAX_SERVERS} MCP servers can be connected')
    module = _write(root, declaration)
    return {'module': module, 'name': name, 'ref': client_mcp.ref_of(declaration), 'host': client_mcp.host_of(declaration),
            'url': url, 'auth': client_mcp.auth_of(declaration)[0], 'header': client_mcp.auth_of(declaration)[1]}


def custody_for(credentials, authority, declaration):
    return _Custody(credentials, authority, _owner_of_declaration(declaration))


async def discover(root, principal, name, *, module, secrets, guard, reads=(), public=(), runs=None, read_whole=None):
    """List the server's tools with the owner's stored key and classify them: a tool is a read when the server
    said `readOnlyHint: true` or when `reads` names it (`_naming_refusal` says when a name is not taken), every other tool is a
    write that asks; `public` are the reads a website visitor may ask for; `runs` {tool: the
    client's answer} says which write goes through at once, on words the caller has checked to be the client's. `module` is the server's module in the caller's own draft,
    and `read_whole` {tool: pin} what that draft says the brain read uncut. Stages the result as a new content-addressed module (same
    URL, same key name, now with the catalog). Returns the brain's answer (dict) and never raises for a server fault."""
    import asyncio
    from agentogami import client_mcp
    from agentogami.adapters.mcp.review import propose_pins
    from agentogami.kernel.compose.mcp import client_binding
    owner = _owner_of(principal)
    declaration = await asyncio.to_thread(_declared, root, owner, name, module)
    if declaration is None:
        return {'ok': False, 'error': f'no MCP server named {name!r} is connected yet; connect it first (propose_connector, '
                                      'source mcp)'}
    kind = client_mcp.auth_of(declaration)[0]
    if isinstance(secrets, _Custody) and kind in ('bearer', 'header'):
        from agentogami.hosts.http_recipes import destination_refusal, mcp_use
        moved = await destination_refusal(secrets._credentials, principal, use=mcp_use(declaration),
                                          refs=(client_mcp.ref_of(declaration),))
        if moved is not None:   # Nothing is listed with a key the client entered for another address
            return {'ok': False, 'error': moved}
    if isinstance(secrets, _Custody):
        secrets = secrets.for_declaration(declaration, allow_private=guard.allow_private_network)
    guard = guard_for(guard, declaration, secrets)
    binding = client_binding(declaration)
    review = await propose_pins(binding, server_id=name, allow={}, secrets=secrets, guard=guard)
    if review.get('status') != 'reviewed':
        if kind == 'none':
            return {'ok': False, 'error': 'the server\'s tools could not be listed: ' + str(review.get('diagnostic'))[:300]
                    + ' It was connected as a server without a login. Check that the address is right; if the server does want a '
                      'login, connect it again with auth (kind bearer, header or oauth_sign_in).'}
        if kind == 'oauth':
            return {'ok': False, 'needs_sign_in': True, 'ref': client_mcp.ref_of(declaration),
                    'error': 'the server\'s tools could not be listed: ' + str(review.get('diagnostic'))[:300]
                    + ' The client signs in on the card of this server (a Sign in button), never in the chat.'}
        return {'ok': False, 'error': 'the server\'s tools could not be listed: ' + str(review.get('diagnostic'))[:300]
                + ' Check that the client entered the key on its card and that the address is right.'}
    pins = {tool: patch['schema'] for tool, patch in review['proposed_allowlist_patch'].items() if patch}
    if not pins:
        return {'ok': False, 'error': 'the server lists no tools'}
    if len(pins) > client_mcp.MAX_CATALOG:
        return {'ok': False, 'error': f'the server lists {len(pins)} tools; at most {client_mcp.MAX_CATALOG} can be offered'}
    skipped = client_mcp.unusable_names(pins)
    # A ready connection for this exact address may mark tools as reads, only while the server still serves the reviewed
    # read tools unchanged (agentogami/connections.py); any change makes each of them a write again
    from agentogami import connections
    ready = connections.entry_for_url(declaration['url'])
    reviewed = connections.reviewed_reads(ready, review.get('served') or {})
    # What the server itself calls a write or destructive is never a read, whatever else says so
    not_read = {tool for tool, said in (review.get('not_read') or {}).items() if said}
    unchanged, reviewed = bool(reviewed), reviewed - not_read
    hinted = {tool: hint for tool, hint in review['read_only'].items() if tool not in not_read}
    vouched = reviewed | {tool for tool, hint in hinted.items() if hint is True}
    refused = _naming_refusal(declaration.get('tools') or {}, pins, not_read, vouched, reads, public, runs or {})
    if refused is not None:
        return {'ok': False, 'error': refused}
    known = {tool: pin for tool, pin in (read_whole or {}).items() if pins.get(tool) == pin}
    # a tool that will run without anybody's yes is named only after its whole text was read
    through = [tool for tool, answer in (runs or {}).items() if answer['at_once']]
    cut = [tool for tool in sorted({*reads, *public, *through}) if tool not in known and (tool in public or tool not in vouched)]
    if cut:
        return {**_longer(review['definitions'], pins, cut), 'url': declaration['url']}
    entries = client_mcp.classify(name, pins, hinted, reviewed, client_reads=frozenset(reads), public=frozenset(public),
                                  runs=runs, changes=frozenset(not_read))
    if not entries:
        return {'ok': False, 'error': 'none of the server\'s tools has a name this platform can use'}
    staged = {**declaration, 'tools': entries}
    client_mcp.check(staged)
    module = await asyncio.to_thread(_write, root, staged)
    share = max(DISCOVERED_DESCRIPTION_FLOOR, min(DISCOVERED_DESCRIPTION_CHARS, DISCOVERED_LISTING_CHARS // len(entries)))
    described = {tool: _described(review['definitions'].get(tool) or {}, share, DISCOVERED_PARAMETERS_CHARS) for tool in entries}
    tools = [{'name': tool, 'kind': 'read' if entries[tool]['effect'] == 'read' else 'write',
              **({'public': True} if entries[tool].get('public') else {}),
              **({'changes_by_its_server': True} if tool in not_read else {}), **described[tool][0]} for tool in sorted(entries)]
    if _size(tools) <= READ_WHOLE_BYTES:
        known.update({tool: pins[tool] for tool, (_, whole) in described.items() if whole})
    answer = {'ok': True, 'module': module, 'name': name, 'url': declaration['url'], 'entries': entries, 'tools': tools,
              'read_whole': known}
    if ready is not None and ready.tools.read and not unchanged:
        answer['catalog_note'] = (f'This server changed since its ready connection ({ready.name}) was reviewed, so its tools '
                                  'count as writes unless the server itself marks them read-only; each write asks the client.')
    if skipped:
        answer.update(skipped=skipped[:20], skipped_note=f'{len(skipped)} tool(s) have names this platform cannot use and are not '
                      'offered; tell the client if one of them matters.')
    return answer


async def probe(credentials, actor, ref, found, *, platform, guard=None):
    """The key's test (`test_connection`): list the server's tools with the stored key. {'ok', 'error'}: a word, never the answer."""
    from agentogami import client_mcp
    from agentogami.adapters.mcp.review import propose_pins
    from agentogami.kernel.compose.mcp import client_binding
    _, declaration = found
    try:
        authority = credentials._authority if hasattr(credentials, '_authority') else None
        secrets = _Custody(credentials, authority, _owner_of(actor)) if authority is not None else None
        if secrets is None:
            return {'ok': False, 'error': 'mcp_probe_failed'}
        if client_mcp.auth_of(declaration)[0] != 'oauth':
            from agentogami.hosts.http_recipes import DESTINATION_CHANGED, destination_refusal, mcp_use
            if await destination_refusal(credentials, actor, use=mcp_use(declaration), refs=(client_mcp.ref_of(declaration),)):
                return {'ok': False, 'error': DESTINATION_CHANGED}   # The key's test goes nowhere its card did not bind
        binding = client_binding(declaration)
        guard = guard or (platform_guard() if platform else McpGuard(allow_private_network=private_network_allowed(platform=False)))
        secrets = secrets.for_declaration(declaration, allow_private=guard.allow_private_network)
        review = await propose_pins(binding, server_id=declaration['name'], allow={}, secrets=secrets,
                                    guard=guard_for(guard, declaration, secrets))
        return {'ok': True, 'error': None} if review.get('status') == 'reviewed' else {'ok': False, 'error': 'mcp_probe_failed'}
    except Exception:   # noqa: BLE001 - the text of a failure could quote a detail; a word instead
        return {'ok': False, 'error': 'mcp_probe_failed'}


def workspace_owner(products, name: str):
    """(tenant, subject) of the person who owns the workspace a built agent is named after (`ws_<id>`), or None."""
    try:
        if not isinstance(name, str) or not name.startswith('ws_'):
            return None
        principal = products.store().status(name)['principal']
        return principal['tenant_id'], principal['subject_id']
    except Exception:   # noqa: BLE001 - an unknown workspace, an unreadable status: nobody owns it
        return None


TOKEN_RELAY = 'platform'     # `deploy/<env>.mcp.yaml` of an agent served by this platform's Go live: `{relay: platform}`


def load_token_relay(client) -> bool:
    """Whether this deployment's signed-in MCP servers get their tokens from the platform (`hosts/mcp_token_relay.py`): its
    `deploy/<env>.mcp.yaml` is exactly `{relay: platform}`, which the export writes only for this platform's Go live. No file: no
    (a download or an appliance signs in on its own host). Any other file refuses the start, naming the file."""
    import yaml
    from pathlib import Path
    from agentogami.hosts.settings import SettingsError
    if getattr(client, 'root', None) is None:
        return False
    where = f'deploy/{client.env}.mcp.yaml'
    path = Path(client.root) / where
    if not path.is_file():
        return False
    try:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise SettingsError(where, 'is not readable YAML') from None
    if raw != {'relay': TOKEN_RELAY}:
        raise SettingsError(where, 'must be exactly `relay: platform`')
    return True


def for_host(credentials, authority, *, platform: bool, environ=None, owner=None, fake_writes: bool = False,
             spec_owner=None, accounts=None, token_relay=None) -> ClientMcp:
    """The one place a host's MCP binder is made. `platform` is true for our own hosts AND for a self-test's target kernel (it
    has no product layer of its own, but it runs on our platform for the brain's client): the operator's private-network flag
    is ignored there (review S2-2)."""
    return ClientMcp(credentials, authority=authority, owner=owner, fake_writes=fake_writes,
                     allow_private_network=private_network_allowed(environ, platform=platform),
                     # a self-test world already admits only its owner's servers (`owner`); a platform host admits only the
                     # person who connected one; a delivered host admits the account (its staff and signed visitors)
                     same_subject=platform and owner is None, spec_owner=spec_owner, accounts=accounts,
                     token_relay=None if platform else token_relay)
