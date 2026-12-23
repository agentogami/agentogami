"""§8: which client credentials a served agent needs, and the app's release of them (design/go-live-d353.md §8.1).

`needs_of` reads an export's own files, the same way on both sides of the spool (the app on the ZIP it wrote, the deployer on
the folder it serves): the shop's key pair (`deploy/<env>.woocommerce.yaml`, kind `http`) and each kept query's database login
(decoded from its approved `src/agentogami_kept_*` source by the SQL kit's own grammar, `adapters/sql/kept.py:_source_read`,
with the revision, destination and owner the approval pinned), and W7a's connector recipes (`src/agentogami_conn_*`, decoded by
`adapters/http/recipe.read_declaration`: each credential ref, the host its value is sent to, and the connector's owner). The
report's inventory must agree with the files. A ref named for two uses, an SSH route and more than one owner are refused by
name.

`seal_credentials` is the app's release (C1): for the current human owner only, through the 04.86 custody
(`CredentialService._resolver(...)._resolve_scoped`: current authority, `credentials.write`, the row lock and the exact
revision), sealing each value inside that scope with no await (`golive_seal.Sealer.add` is synchronous). The brain has no route
here. Refusals name the credential, never a value.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from typing import Any

import yaml

__all__ = ['CredentialRefused', 'CredentialRetry', 'Need', 'needs_of', 'needs_of_zip', 'seal_credentials']

KEPT_PREFIX = 'agentogami_kept_'
CONNECTOR_PREFIX = 'agentogami_conn_'   # = adapters/http/recipe.PREFIX
MCP_PREFIX = 'agentogami_mcp_'          # = client_mcp.PREFIX (item C: a connected MCP server's key)
TOOL_PREFIX = 'agentogami_tool_'        # = custom_tools.PREFIX (WR2: a write tool's keys)
MAX_MEMBER_BYTES = 1 << 20


class CredentialRefused(ValueError):
    """A named reason a serve cannot carry its credentials (one line, ref names only)."""


class CredentialRetry(Exception):
    """A credential changed while it was being released; the next read tries again."""


@dataclass(frozen=True)
class Need:
    ref: str
    kind: str                         # 'http' (the shop, a connector) | 'postgresql' | 'mysql' (a kept query's login) | 'none'
    purpose: str                      # 'shop' | 'query' | 'connector' (W7a) | 'custom tool' (WR2)
    host: str                         # where the served agent sends it (public, or on the operator's reach list)
    revision: int | None = None       # the revision a kept query's approval pinned; None: the current one (the shop)
    destination: dict | None = None   # a login's typed destination; the served row must carry the same
    owner: tuple[str, str, str] | None = None   # (client, tenant, subject) a kept query was approved under
    test: bool = True                 # the served agent tests it (the shop's key ref; each login)
    open_query: bool = False          # an approved query on this login has no tenant filter: the owner's mark must still stand
    free_sql: bool = False            # A free-SQL access reads this login; the deployer marks the served agent's copy
    also: tuple[str, ...] = ()        # W7a review (2): other hosts the served agent reaches with what this value buys (an
                                      # OAuth2 connector's token goes to its API's host): held to the same rule
    origin: str | None = None         # A connector key's destination (`connector_recipes.origin_of`), which its card bound
    version: str | None = None        # The connector's recipe version (a key stored before goes only to the one it passed)
    relayed: bool = False             # A sign-in (kind `mcp_oauth`): nothing is sealed or stored; the served agent asks the
                                      # platform for each token (hosts/mcp_token_relay.py), so only its host and owner count here
    keyless: bool = False             # A connection without a login (`ref` is its module's name): no value exists. It is listed for
                                      # its host (the address rule, the operator's networks) and its owner: the served agent runs as
                                      # that person's client, or its host refuses the connection as another client's at start

    @property
    def carries_a_value(self) -> bool:
        """Whether a stored value is sealed for it, sent with the request and stored in the served agent's own vault."""
        return not (self.relayed or self.keyless)

    @property
    def hosts(self) -> tuple[str, ...]:
        return (self.host, *self.also)

    @property
    def label(self) -> str:
        return (f'the connection to {self.host}' if self.keyless else
                f'the sign-in {self.ref} of a connected MCP server' if self.relayed else
                f'the shop credential {self.ref}' if self.purpose == 'shop' else
                f'the API key {self.ref}' if self.purpose in ('connector', 'custom tool') else
                f'the key {self.ref} of a connected MCP server' if self.purpose == 'mcp' else f'the database login {self.ref}')


def _mapping(text: str | None, where: str) -> dict:
    try:
        value = yaml.safe_load(text) if text is not None else None
    except yaml.YAMLError:
        value = None
    if not isinstance(value, dict):
        raise CredentialRefused(f'{where} of the export is not readable')
    return value


def needs_of(read: Callable[[str], str | None], names: Iterable[str]) -> tuple[Need, ...]:
    """The credentials the export's files name. `read(member)` is a member's text or None; `names` lists the members."""
    from agentogami.hosts.woocommerce_wiring import WooCommerceFile
    names = list(names)
    agent = _mapping(read('agent.yaml'), 'agent.yaml')
    try:
        report = json.loads(read('export-report.json') or '{}')
    except ValueError:
        raise CredentialRefused('export-report.json of the export is not readable') from None
    inventory = (report.get('inventory') or {}) if isinstance(report, dict) else {}
    inventory = inventory if isinstance(inventory, dict) else {}
    found: dict[str, Need] = {}

    def add(need: Need) -> None:
        held = found.get(need.ref)
        if held is not None and held != need:
            # two queries on one login: it is open if either is; anything else that differs is two uses
            need = replace(need, open_query=held.open_query or need.open_query, free_sql=held.free_sql or need.free_sql)
            if need != replace(held, open_query=need.open_query, free_sql=need.free_sql):
                raise CredentialRefused(f'the credential {need.ref} is named for two different uses')
        found[need.ref] = need

    shops = sorted(name for name in names if name.startswith('deploy/') and name.endswith('.woocommerce.yaml')
                   and name.count('/') == 1)
    capabilities = agent.get('capabilities') or {}
    if 'woocommerce' in capabilities and not shops:
        raise CredentialRefused('the agent selects the shop, but its export has no shop binding')
    bindings = set()
    for name in shops:
        raw = _mapping(read(name), name)
        try:
            shop = WooCommerceFile.model_validate({**raw, 'account': 'operator', 'user': 'operator'})
        except Exception:
            raise CredentialRefused(f'{name} of the export is not a usable shop binding') from None
        if set(raw) - {'shop', 'key', 'secret', 'customer_facing', 'timeout_s', 'max_response_bytes'}:
            raise CredentialRefused(f'{name} of the export names more than the shop and its references')
        bindings.add((shop.shop, shop.key, shop.secret))
    if len(bindings) > 1:
        raise CredentialRefused('the shop bindings of the export disagree')
    for shop_url, key, secret in bindings:
        from urllib.parse import urlsplit
        host = urlsplit(shop_url).hostname or ''
        add(Need(key, 'http', 'shop', host, test=True))
        add(Need(secret, 'http', 'shop', host, test=False))
    from agentogami.adapters.sql.kept import _source_read
    modules = [module for module in ((agent.get('tools') or {}).get('modules') or ()) if str(module).startswith(KEPT_PREFIX)]
    for module in modules:
        source = read(f'src/{module}/__init__.py')
        try:
            tool = _source_read(module, source or '')
            binding, query = tool.fn._agentogami_kept_query
        except (ValueError, TypeError, AttributeError, KeyError, SyntaxError):
            raise CredentialRefused(f'the kept query {module} of the export is not its approved source') from None
        if binding.ssh is not None:
            raise CredentialRefused('a database reached through an SSH route cannot go live yet; use the export')
        add(Need(binding.credential.secret, binding.destination.driver, 'query', binding.destination.host,
                 revision=int(binding.credential_version), destination=asdict(binding.destination),
                 owner=(binding.client_id, binding.tenant_id, binding.subject_id), test=True,
                 open_query=not query.tenant_scoped, free_sql=hasattr(query, 'tables')))
    import httpx
    from agentogami.adapters.http.recipe import destinations_of, hosts_of, read_declaration, version as recipe_version
    connectors = [module for module in ((agent.get('tools') or {}).get('modules') or ())
                  if str(module).startswith(CONNECTOR_PREFIX)]
    for module in connectors:
        try:
            declaration = read_declaration(module, read(f'src/{module}/__init__.py') or '')
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise CredentialRefused(f'the connector {module} of the export is not its generated source') from None
        owner = declaration['owner']
        api = httpx.URL(declaration['base_url']).host   # an OAuth2 value goes to the token host, its token to the API
        try:
            origins = destinations_of(declaration)
        except ValueError:
            raise CredentialRefused(f'the connector {module} of the export sends its key to an address that cannot be checked') from None
        if declaration['auth'] is None:
            add(Need(module, 'none', 'connector', api, test=False, keyless=True,
                     owner=(owner['client_id'], owner['tenant_id'], owner['subject_id'])))
        for ref, host in hosts_of(declaration).items():
            add(Need(ref, 'http', 'connector', host, owner=(owner['client_id'], owner['tenant_id'], owner['subject_id']),
                     also=() if host == api else (api,), origin=origins[ref], version=recipe_version(declaration)))
    # Item C: an MCP server the client connected names one key (or none), sent only to that server's host
    from agentogami.client_mcp import host_of as mcp_host, read_declaration as read_mcp, ref_of as mcp_ref
    mcp_modules = [module for module in ((agent.get('tools') or {}).get('modules') or ()) if str(module).startswith(MCP_PREFIX)]
    relay_files = [name for name in names if name.startswith('deploy/') and name.endswith('.mcp.yaml') and name.count('/') == 1]
    signin_relay = bool(relay_files) and all(_relay_file(read(name)) for name in relay_files)
    for module in mcp_modules:
        try:
            declaration = read_mcp(module, read(f'src/{module}/__init__.py') or '')
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise CredentialRefused(f'the MCP server {module} of the export is not its generated source') from None
        owner = declaration['owner']
        if declaration['auth']['kind'] == 'oauth':
            # C2: a sign-in's refresh token rotates, so a copy in the live agent's vault and the platform's own would use each
            # other up. Nothing of the grant travels: an export of this platform's Go live says `relay: platform`
            # (`deploy/<env>.mcp.yaml`), and the served agent asks the platform for each token (hosts/mcp_token_relay.py).
            if not signin_relay:
                raise CredentialRefused(f'the MCP server {declaration["name"]} is signed in to with OAuth, and this export does not '
                                        'let the platform give the live agent its sign-in: press Go live again to send a new '
                                        'export, or connect the server with a key (bearer or header) instead')
            add(Need(mcp_ref(declaration), 'mcp_oauth', 'mcp', mcp_host(declaration), test=False, relayed=True,
                     owner=(owner['client_id'], owner['tenant_id'], owner['subject_id'])))
            continue
        if declaration['auth']['kind'] == 'none':
            add(Need(module, 'none', 'mcp', mcp_host(declaration), test=False, keyless=True,
                     owner=(owner['client_id'], owner['tenant_id'], owner['subject_id'])))
            continue
        from agentogami.hosts.http_recipes import mcp_use
        origins, identity = mcp_use(declaration)    # The server's address its key's card bound it to
        if not isinstance(origins, dict):
            raise CredentialRefused(f'the MCP server {module} of the export has an address that cannot be checked')
        add(Need(mcp_ref(declaration), 'http', 'mcp', mcp_host(declaration), test=False,
                 owner=(owner['client_id'], owner['tenant_id'], owner['subject_id']),
                 origin=origins[mcp_ref(declaration)], version=identity))
    # WR2: a custom tool that declares it writes names credential refs for its code (`secret(ref)`); they are sealed like a
    # connector's, with the person who owns them, but nothing tests them (a custom tool has no probe) and its egress hosts
    # are where the served agent sends what they buy
    from agentogami.custom_tools import read_declaration as read_tool, refs_of as tool_refs
    tools = [module for module in ((agent.get('tools') or {}).get('modules') or ()) if str(module).startswith(TOOL_PREFIX)]
    for module in tools:
        try:
            declaration = read_tool(module, read(f'src/{module}/__init__.py') or '')
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise CredentialRefused(f'the custom tool {module} of the export is not its generated source') from None
        owner, hosts = declaration.get('owner'), declaration['egress']
        for ref in tool_refs(declaration):
            add(Need(ref, 'http', 'custom tool', hosts[0], test=False, also=tuple(hosts[1:]),
                     owner=(owner['client_id'], owner['tenant_id'], owner['subject_id']),
                     origin='tool:' + module, version=module))   # The exact code its key's card was shown for
    owners = {need.owner for need in found.values() if need.owner is not None}
    if len(owners) > 1:
        raise CredentialRefused('the kept queries or connectors of this agent were approved by different people')
    woo = inventory.get('woocommerce')
    woo = woo if isinstance(woo, dict) or woo is None else {'credential_refs': ['?']}
    if (bool(woo) != bool(bindings) or (woo and sorted(woo.get('credential_refs') or ())
                                         != sorted(ref for _, *refs in bindings for ref in refs))
            or sorted(item.get('module') for item in inventory.get('queries') or () if isinstance(item, dict))
            != sorted(modules)
            or sorted(item.get('module') for item in inventory.get('http_connectors') or () if isinstance(item, dict))
            != sorted(connectors)
            or sorted(item.get('module') for item in inventory.get('client_mcp') or () if isinstance(item, dict))
            != sorted(mcp_modules)
            or sorted(item.get('module') for item in inventory.get('custom_tools') or () if isinstance(item, dict))
            != sorted(tools)):
        raise CredentialRefused('the export\'s report and its files disagree about its connections')
    return tuple(found[ref] for ref in sorted(found))


def _relay_file(text: str | None) -> bool:
    try:
        return text is not None and yaml.safe_load(text) == {'relay': 'platform'}   # = hosts/client_mcp.TOKEN_RELAY
    except yaml.YAMLError:
        return False


def needs_of_zip(data: bytes) -> tuple[Need, ...]:
    import io
    import zipfile
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        members = {info.filename: info for info in archive.infolist()}

        def read(name: str) -> str | None:
            info = members.get(name)
            if info is None or info.file_size > MAX_MEMBER_BYTES:
                return None
            return archive.read(info).decode('utf-8', 'replace')
        return needs_of(read, members)


async def seal_credentials(credentials: Any, actor: Any, needs: Iterable[Need], sealer: Any) -> None:
    """Release each needed value of `actor`'s own vault into `sealer` (C1). Raises `CredentialRefused` (named) or
    `CredentialRetry` (a value changed mid-release)."""
    from agentogami.contracts import NotFound, PrincipalKind, SecretRef, SecretUnavailable
    from agentogami.hosts import credential_rows as rows
    from agentogami.kernel.policy import scope_of
    if getattr(actor, 'kind', None) is not PrincipalKind.USER:
        raise CredentialRefused('Only the person can send credentials to a live agent.')
    for need in needs:
        if need.owner is not None and need.owner != (actor.client_id, actor.tenant_id, actor.subject_id):
            raise CredentialRefused(f'{need.label} was approved for another person')
        if need.keyless:
            continue
        if need.relayed:
            # Nothing is sealed: the platform answers the live agent's asks from this grant, so it must be signed in now
            from agentogami.hosts import mcp_oauth
            try:
                grant = mcp_oauth.parse((await credentials.grant_get(actor, need.ref))[1])
            except NotFound:
                raise CredentialRefused(f'{need.label} belongs to another person on this server, or your account cannot '
                                        'use credentials here') from None
            if grant is None or grant['status'] != 'ready' or not grant.get('access'):
                raise CredentialRefused(f'{need.label} is not signed in: click Sign in on its card, then press Go live')
            continue
        try:
            async with credentials._kernel.host.units(scope_of(actor)) as uow:
                await credentials._authorize(uow, actor)      # the current human, with credentials.write
                row = await rows.owned(uow, need.ref, actor)
        except NotFound:
            raise CredentialRefused(f'{need.label} belongs to another person on this server, or your account cannot '
                                    'use credentials here') from None
        if row is None:
            raise CredentialRefused(f'{need.label} is not entered in Studio yet; enter it on its card, then press Go live')
        if row['kind'] != need.kind:
            raise CredentialRefused(f'{need.label} in Studio is another kind of credential than this agent uses')
        if need.revision is not None and (row['revision'] != need.revision or row['destination'] != need.destination):
            raise CredentialRefused(f'{need.label} changed after this version was built; build the agent again, '
                                    'then press Go live')
        if need.kind == 'http' and need.purpose in ('connector', 'mcp', 'custom tool'):
            # A key goes live only where the client's card bound it (a connector or an MCP server to exactly its origin,
            # a custom tool to exactly its code), never to another use
            from agentogami.hosts.http_recipes import release_refusal
            if release_refusal(row, need.ref, {need.ref: need.origin}, need.version):
                raise CredentialRefused(f'{need.label} was entered for another address than the one this version sends it to; '
                                        'the client enters it again on its card, then press Go live')
        if need.open_query and row['dedicated'] is not True:
            raise CredentialRefused(f'{need.label} is no longer marked as belonging only to this client, and a query this version '
                                    'runs on it reads the whole database; tick the box on its card again, or build the agent '
                                    'again with a tenant column, then press Go live')
        resolver = credentials._resolver(actor, need.ref, revision=row['revision'])
        try:
            async with resolver._resolve_scoped(SecretRef(secret=need.ref)) as value:
                sealer.add(need.ref, need.kind, value.reveal())    # no await while the value is out of the vault
        except (SecretUnavailable, NotFound):
            raise CredentialRetry(need.ref) from None
