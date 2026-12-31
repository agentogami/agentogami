"""05.44 export on template v2 (release §4/5, design §12.3, I11).

Exports one committed BuildSpec snapshot, owned by the caller, as a checked client project. What can leave the
workspace, and nothing else: the committed spec as agent.yaml; the provider routes and connector bindings it
needs, as references (a `SecretRef` name, never a value); approved skill packages with their pins (scripts
only to an internal agent that selects the execution capability); approved fixed query sources; the owner's
ingested knowledge texts (client_export_knowledge.py); and, only on an explicit request for an internal
export, registered domain tool sources (client_export_tools.py). No proposal compilation, arbitrary module
loading or secret resolution. The plaintext tree exists only in the workspace's own export staging.
W7a: a connector recipe's generated module (`src/agentogami_conn_<sha256>`) leaves exactly as a kept query's
does: its exact canonical source, re-verified against its name, and its credentials as reference names only.
W7b (amending for them): a custom tool's generated module (`src/agentogami_tool_<sha256>`, the code the
brain wrote and the engine tested) leaves the same way, to customer and internal agents alike; the delivered host runs it
in its own process (hosts/custom_tools.py). The older explicit `domain_tools` request below ships only 04.95 registrations'
source files and is no longer how a custom tool reaches a delivered agent.
"""
from __future__ import annotations

import asyncio
import io
import json
import re
import unicodedata
import zipfile
from functools import partial
from ipaddress import ip_address
from urllib.parse import urlsplit

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from sqlalchemy.exc import SQLAlchemyError

from agentogami.buildspec_compile import MappingReport
from agentogami.contracts import AgentSpec, EffectClass, GuardViolation, NotFound, SecretRef, SpecRejected, _text_leak
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.check import check_client, render_json
from agentogami.hosts.client_export_knowledge import (KnowledgeExportRefused, current_digest, local_indexes,
    read_owned_index, render_index)
from agentogami.hosts.client_export_tools import read_registered_tools
from agentogami.hosts.committed_build import read_committed_build
from agentogami.hosts.new import create_client, package_name
from agentogami.hosts.workspace_binding import finish_thread
from agentogami.capabilities.skills.proposal import SKILL_DIRS
from agentogami.hosts.skill_packages import SkillPackageStore
from agentogami.hosts.kept_queries import verify_kept_sources
from agentogami.hosts.model_words import model_words
from agentogami.kernel.compose.load import load_deploy, names_a_file
from agentogami.kernel.compose.skill_pins import _MAX_FILES, _portable
from agentogami.kernel.dispatch.attachments import MAX_FILE_SIZE


# The part of the agent a refusal is about, for a person's sentence (Go live's `refusal_cause`); None: another part of the package
EXPORT_PARTS = ('model', 'connection', 'knowledge', 'skill', 'tool')


class ExportRefused(ValueError):
    """A fixed operator diagnostic; never raw filesystem or submitted content. `part`: one of `EXPORT_PARTS`, or None."""

    def __init__(self, message, *, part=None):
        super().__init__(message)
        self.part = part if part in EXPORT_PARTS else None


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n'


EVAL_CASES = 'evals/cases.json'


# The capabilities a project export can carry. `retrieval` is the search side of the 04.84 store and `memory` is
# configuration only (the rag_quality card requires it; what it remembers about people is runtime state in the agent's own
# Postgres (`cap_memory`) and is never exported);
# `woocommerce` (D7) is the shop connector: its binding leaves as the shop's address and two credential REF NAMES, never a
# value, and the audience rules are the spec's own (a customer agent gets the customer tools, an internal one the staff
# list). The others are internal-only: `knowledge` adds pages to the tenant's shared index, `exec`/`tasks` run
# generated code. `trg` (W11b) is the agent's schedules: the delivered host runs their scheduler; it is
# internal-only, since a customer-facing agent's create_schedule has no reviewer under the designing policy.
# `delegation` (W11c) is a designed agent's sub-agents: agent.yaml carries them, the delivered host pins them.
# `web` (W) is page reading and search, for both audiences: the deploy files carry nothing for it (the descriptor's own
# secret names are its defaults), and the client's own WaterCrawl key is optional (`WATERCRAWL_KEY_VARIABLE`): without it a page
# is read by our own fetcher and a search says it is not set up. The platform's key and its search price never leave the platform.
# `code_sandbox` (S2 / ) is the agent's own private code sandbox, a sidecar container beside it in every door: internal only.
# `handoff` (RF-53): the agent hands a conversation to the client's staff, a card they take or close; every door.
# `email`: for this platform's Go live (`email_relay`) the platform sends for the served agent, so its project says
# `relay: platform`. a download carries no relay and no file at all: the host that serves it sends from the mail account
# the client enters there (the appliance names its owner, `hosts/appliance.py`); until then the agent says the account is not
# connected. Neither form carries an account, a server or a password: the spec names the card by reference only.
_CAPABILITIES = frozenset({'retrieval', 'memory', 'woocommerce', 'knowledge', 'exec', 'tasks', 'trg', 'delegation', 'web',
                           'code_sandbox', 'handoff', 'email'})
WATERCRAWL_KEY_VARIABLE = variable_for(SecretRef(secret='WATERCRAWL_API_KEY'))
_INTERNAL_ONLY = frozenset({'knowledge', 'exec', 'tasks', 'trg', 'code_sandbox'})


def _supported_mapping(manifest, deploy=None):
    """The immutable compiler report also owns declarations outside AgentSpec."""
    for entry in MappingReport.model_validate(manifest['mapping']).entries:
        if _connector_location(entry, deploy):
            continue  # the server's URL equals the trusted deployment binding that is exported (references only)
        unsupported = entry.to.startswith(('deploy:', 'principal:')) or (
            entry.to == 'report' and entry.value is not None and entry.value is not False
            and (entry.key, entry.value) != ('sandbox.tier', 'none'))
        if unsupported:
            # Fixed schema fields only; never echo untrusted mapping text/values.
            field = entry.key.split('.')[0]
            if field not in {'dials', 'skills_user_root', 'store_path', 'memory_path',
                    'tenant', 'ask_user', 'mcp', 'rag', 'sandbox', 'subagents'}:
                field = 'mapping'
            raise ExportRefused(field + ': compiled deployment/report declaration is not supported in this export slice')


def _connector_location(entry, deploy):
    """`deploy:mcp.<server>.url` is a report of where the server is; only the deployment's binding decides it."""
    if deploy is None or not entry.to.startswith('deploy:mcp.') or not entry.to.endswith('.url'):
        return False
    bound = deploy.mcp.get(entry.to[len('deploy:mcp.'):-len('.url')])
    return bound is not None and bound.url is not None and bound.url == entry.value


def connector_sources(client_root, modules, owner=None):
    """W7a: {module: exact source} of the connector recipes a spec lists, read inertly from the designing deployment's
    client root and verified against their content-addressed names (adapters/http/recipe.read_declaration). With `owner`, only
    that person's own, as `client_mcp_sources`."""
    from agentogami.adapters.http.recipe import PREFIX, read_declaration
    from agentogami.kernel.compose.kept_queries import _module_text
    found = {}
    for module in modules:
        if module.startswith(PREFIX):
            try:
                text = _module_text(client_root, module)
                declaration = read_declaration(module, text)
            except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
                raise ExportRefused(f'tools.modules: connector {module} is not its exact generated source', part='tool') from None
            if owner is not None and tuple(declaration['owner'][key] for key in ('client_id', 'tenant_id', 'subject_id')) != tuple(owner):
                raise ExportRefused(f'tools.modules: connector {module} belongs to another person', part='tool')
            found[module] = text
    return found


def client_mcp_sources(client_root, modules, owner=None):
    """Item C: {module: exact source} of the MCP server modules a spec lists (a server the client connected), read
    inertly from the designing deployment's client root and verified against their content-addressed names."""
    from agentogami.client_mcp import PREFIX, read_declaration
    from agentogami.kernel.compose.kept_queries import _module_text
    found = {}
    for module in modules:
        if module.startswith(PREFIX):
            try:
                text = _module_text(client_root, module)
                declaration = read_declaration(module, text)
            except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
                raise ExportRefused(f'tools.modules: MCP server {module} is not its exact generated source', part='tool') from None
            if owner is not None and tuple(declaration['owner'][key] for key in ('client_id', 'tenant_id', 'subject_id')) != tuple(owner):
                # the module is a file anyone could name in their own spec: only its owner exports it
                raise ExportRefused(f'tools.modules: MCP server {module} belongs to another person', part='tool')
            found[module] = text
    return found


def _client_mcp_records(servers):
    """[(module, declaration)] of verified MCP server sources, or ExportRefused. Two modules for one server name are refused:
    which URL would the key go to?"""
    from agentogami.client_mcp import read_declaration
    records = []
    for module, source in sorted(servers.items()):
        try:
            records.append((module, read_declaration(module, source)))
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise ExportRefused(f'tools.modules: MCP server {module} is not its exact generated source', part='tool') from None
    if len({declaration['name'] for _, declaration in records}) != len(records):
        raise ExportRefused('tools.modules: two connected MCP servers have the same name', part='tool')
    return records


def custom_tool_sources(client_root, modules):
    """W7b: {module: exact source} of the custom tools a spec lists, read inertly from the designing deployment's client
    root and verified against their content-addressed names (agentogami/custom_tools.read_declaration)."""
    from agentogami.custom_tools import PREFIX, read_declaration
    from agentogami.kernel.compose.kept_queries import _module_text
    found = {}
    for module in modules:
        if module.startswith(PREFIX):
            try:
                text = _module_text(client_root, module)
                read_declaration(module, text)
            except (ValueError, OSError, TypeError, SyntaxError, RecursionError):
                raise ExportRefused(f'tools.modules: custom tool {module} is not its exact generated source', part='tool') from None
            found[module] = text
    return found


def _custom_tool_records(tools):
    """[(module, declaration)] of verified custom tool sources, or ExportRefused naming the module."""
    from agentogami.custom_tools import read_declaration
    records = []
    for module, source in sorted(tools.items()):
        try:
            records.append((module, read_declaration(module, source)))
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise ExportRefused(f'tools.modules: custom tool {module} is not its exact generated source', part='tool') from None
    return records


def _connector_records(connectors):
    """[(module, declaration)] of verified connector sources, or ExportRefused naming the module."""
    from agentogami.adapters.http.recipe import read_declaration
    records = []
    for module, source in sorted(connectors.items()):
        try:
            records.append((module, read_declaration(module, source)))
        except (ValueError, TypeError, SyntaxError, RecursionError):
            raise ExportRefused(f'tools.modules: connector {module} is not its exact generated source', part='tool') from None
    return records


def _kept_refs(kept_queries):
    """Credential names a fixed query binds (its database login and any SSH route): references, never values."""
    names = set()
    for record in kept_queries:
        binding = record['declaration']['binding']
        names.add(binding['credential'])
        if binding.get('ssh') is not None:
            names.add(binding['ssh']['credential'])
    return names


class ClientExport:
    def __init__(self, kernel, products):
        self.kernel, self.products = kernel, products

    def _capture(self, principal, wid, tools=(), expected=None):
        store = self.products.owned(principal, wid)
        with store.writer(wid):
            self.products.owned(principal, wid)
            status = store.status(wid)
            binding, ref, manifest = read_committed_build(store, wid, principal, status,
                client_root=self.kernel.client.root, refused=ExportRefused)
            if expected is not None and ref != expected:
                # B3-08: the caller (Go live, the download) holds a request that names `expected`; the build committed under
                # this lock is the one that counts, and an export of another build is never filed under that request.
                raise ExportRefused('workspace build changed before export; retry')
            binding['skill_packages'] = status.get('skill_packages')
            binding['scaffold_registry'] = status.get('scaffold_registry')
            keeper = SkillPackageStore(store)
            packages = keeper.skill_packages(wid)
            # The skills the designer wrote are kept by pin, so this build's own pins find their
            # bytes however the skill was edited since; only the pins this build names are read, and bound to the capture
            named = {pin['hash'] for pin in manifest['spec'].get('skills') or () if isinstance(pin, dict)}
            have = {package['pin'] for package in packages}
            designed = keeper.designed_skill_packages(wid, named - have)
            binding['designed_skills'] = {pin: row for pin, row in (status.get('designed_skills') or {}).items() if pin in named}
            packages = (*packages, *designed)
            try:
                domain = read_registered_tools(store, wid, tools) if tools else {}
            except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
                raise ExportRefused('domain_tools: each tool must be registered, approved and not revoked', part='tool') from None
            return binding, ref, manifest, packages, domain

    def _current(self, principal, wid, captured, tools=()):
        if self._capture(principal, wid, tools) != captured:
            raise ExportRefused('workspace build or approved skills changed during export; retry')

    def _render(self, principal, wid, captured, spec, ref, manifest, packages, client, audience, channels,
                knowledge, tools, woocommerce=None, cases=None, email_relay=False, quality=None):
        store = self.products.owned(principal, wid)
        with store.export_staging(wid) as staging:  # refuses a preparing/retiring workspace first
            self._current(principal, wid, captured, tuple(tools))
            # M8: the delivered agent is named by what the person called it (05.24), not by Studio's internal id
            from agentogami.hosts.agent_home import _display_name
            # D9: the name a person gave; else the purpose line the build card showed (never the project slug `client`)
            named = _display_name(self.products, principal, wid, default='', derived=True)
            return render_project(spec, self.kernel.client.deploy, packages, client=client,
                audience=audience, channels=channels, spec_ref=ref, staging=staging,
                kept_queries=manifest.get('kept_queries', ()), knowledge=knowledge, domain_tools=captured[4],
                http_connectors=connector_sources(self.kernel.client.root, spec.tools.modules,
                                                  owner=(principal.client_id, principal.tenant_id, principal.subject_id)),
                custom_tools=custom_tool_sources(self.kernel.client.root, spec.tools.modules),
                client_mcp=client_mcp_sources(self.kernel.client.root, spec.tools.modules,
                                              owner=(principal.client_id, principal.tenant_id, principal.subject_id)),
                woocommerce=woocommerce, agent_name=exported_agent_name(named, client), display_name=named or None,
                tool_owner=tool_owner(getattr(self.kernel, '_spec_routes', None)),
                tool_scopes=tool_scopes(getattr(self.kernel, '_spec_routes', None)), email_relay=email_relay, quality=quality,
                cases=cases)

    async def _knowledge(self, principal, wid, spec, audience):
        """Snapshots of the owner's ingested sources for each locally served index, before any file is written."""
        indexes = local_indexes(spec, self.kernel.client.deploy)
        if not indexes or audience != spec.audience:
            return {}
        from agentogami.hosts.knowledge_scope import spec_source_ids
        listed = spec_source_ids(spec)   # Only what the delivered agent may read leaves the workspace
        try:
            return {index: await read_owned_index(self.kernel.host, principal, wid, index, listed=listed)
                    for index in indexes}
        except KnowledgeExportRefused as refused:
            raise ExportRefused(str(refused), part='knowledge') from None
        except (SQLAlchemyError, NotFound, GuardViolation):
            raise ExportRefused('knowledge: the owner\'s ingest records are unavailable', part='knowledge') from None

    async def _cases(self, principal, wid):
        """E1 (e2e golden bakery D10, run 2): the self-test cases the client approved, for `evals/cases.json`: the current set's
        approved cases (hosts/current_set_cases, the Quality tab's own reader), never the platform's safety pack, which is
        not the client's. A case marked sensitive (real records) or holding a secret-shaped text stays in the workspace and
        is counted. None before any approved set."""
        from agentogami.capabilities.quality.models import QualityScope
        from agentogami.hosts.current_set_cases import current_set, current_set_case_versions
        from agentogami.kernel.policy import scope_of
        scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                             subject_id=principal.subject_id)
        try:
            async with self.kernel.host.units(scope_of(principal)) as uow:
                approved = await current_set_case_versions(uow.session, scope)
                found = await current_set(uow.session, scope) if approved else None
        except (SQLAlchemyError, NotFound, GuardViolation, ValueError):
            raise ExportRefused('evals: the approved self-test cases are unavailable') from None
        if not approved or found is None:
            return None
        kept = [item['case'] for item in approved if item['case'].get('source') != 'safety'
                and item['case'].get('privacy') == 'normal' and _text_leak(_json(item['case']), prose=True) is None]
        return {'schema': 1, 'set_version': found[0].version_id, 'cases': kept,
                'left_out': len([item for item in approved if item['case'].get('source') != 'safety']) - len(kept)}

    def _woocommerce(self, spec):
        """The deployment's shop binding for a spec that selects `woocommerce` (the file's references, read once, before
        any output is created), else `None`. A deployment with no usable binding cannot export the capability."""
        if 'woocommerce' not in spec.capabilities:
            return None
        from agentogami.hosts.woocommerce_wiring import WooCommerceRefused, load_woocommerce
        try:
            found = load_woocommerce(self.kernel.client)
        except WooCommerceRefused:
            raise ExportRefused('woocommerce: the deployment\'s shop file is not usable', part='connection') from None
        if found is None:
            raise ExportRefused('woocommerce: the deployment has no shop binding to export', part='connection')
        return found

    async def _knowledge_unchanged(self, principal, wid, knowledge, spec):
        from agentogami.hosts.knowledge_scope import spec_source_ids
        listed = spec_source_ids(spec)
        try:
            for index, snapshot in knowledge.items():
                if await current_digest(self.kernel.host, principal, wid, index, listed=listed) != snapshot.digest:
                    raise ExportRefused('knowledge changed during export; retry')
        except (SQLAlchemyError, NotFound, GuardViolation):
            raise ExportRefused('knowledge: the owner\'s ingest records are unavailable', part='knowledge') from None

    async def export(self, principal, wid, *, client, audience, channels, domain_tools=(), expected=None, email_relay=False,
                     quality=None, main_model=None, confirmed=None):
        """The checked project zip of the committed build. `expected` (a SpecRef) is the build the caller's request names: the
        export refuses (a 'retry' refusal) when another build is committed under the workspace lock (B3-08). `email_relay` is
        true only for this platform's own Go live, which sends the served agent's email for it. `quality` is the
        quality gate the client's export passed (`DesignerFlow.export_gate`), written as `export-report.json`'s `quality`.
        `main_model` (Go live only) is the deploy row the owner chose for the agent's main role (`composer.with_main_model`, as a
        Studio run assembles it): agent.yaml names and the deploy files price that row. None: the build exactly as it was.
        `confirmed` (Go live only) is what the owner confirmed of the documents the agent carries whole: the package names the content
        it carries, or the export refuses (`golive_documents.with_confirmed`)."""
        package_name(client)  # refuse paths before any output is created
        tools = tuple(domain_tools)
        if tools and audience != 'internal':
            raise ExportRefused('domain_tools: generated code is excluded from customer exports', part='tool')
        try:
            captured = await asyncio.to_thread(self._capture, principal, wid, tools, expected)
            _, ref, manifest, packages, _ = captured
            _supported_mapping(manifest, self.kernel.client.deploy)
            routes = getattr(self.kernel, '_spec_routes', None)
            if routes is None:
                raise ExportRefused('kernel snapshot registry is unavailable')
            spec = await routes.composer._snapshot(ref)
            if spec != AgentSpec.model_validate(manifest['spec']):
                raise ExportRefused('registered spec differs from committed build provenance')
            if main_model is not None:
                from agentogami.kernel.compose.composer import with_main_model
                from agentogami.kernel.compose.composer import model_chains
                spec = with_main_model(spec, self.kernel.client.deploy, main_model, model_chains(self.kernel.client.spec))
            knowledge = await self._knowledge(principal, wid, spec, audience)
            if confirmed is not None:
                from agentogami.hosts.golive_documents import with_confirmed
                spec = await asyncio.to_thread(with_confirmed, spec, knowledge, confirmed)
            cases = await self._cases(principal, wid)
            woocommerce = self._woocommerce(spec)
            # One synchronous call under the owned OS writer: preparation waits for it,
            # a cancelled request cannot release it early, and the plaintext project
            # tree exists only in the workspace's own staging folder.
            render = partial(self._render, email_relay=email_relay, quality=quality)   # Only Go live's carries email
            data = await finish_thread(render, principal, wid, captured, spec, ref, manifest,
                packages, client, audience, channels, knowledge, tools, woocommerce, cases)
            # No lock crosses an await. The returned bytes are the exact captured
            # version; a changed owner/binding after any wait refuses publication.
            await asyncio.to_thread(self._current, principal, wid, captured, tools)
            await self._knowledge_unchanged(principal, wid, knowledge, spec)
            return data
        except ExportRefused:
            raise
        except (WorkspaceError, OSError, ValueError, KeyError, TypeError, SpecRejected):
            raise ExportRefused('committed build or approved skill package is unavailable or unsafe') from None


def _connectors(spec, deploy, client_servers=frozenset()):
    """The selected servers' trusted bindings, as deployment data (URLs and `SecretRef` names only). A server the client
    connected (item C) travels as its generated module, not as an operator binding."""
    mcp = {}
    for name in spec.mcp:
        if name in client_servers:
            continue
        bound = deploy.mcp.get(name)
        if bound is None:
            raise ExportRefused('mcp: required connector binding is unavailable for export', part='connection')
        if bound.stdio is not None:
            raise ExportRefused('mcp: stdio connectors are not exported in this slice', part='connection')
        mcp[name] = bound.model_dump(mode='json')
    return mcp


def _hosted_retrieval(spec, deploy):
    """The one hosted index the spec selects, with its reference-only binding; local indexes have none."""
    config = spec.capabilities.get('retrieval')
    hosted = deploy.capabilities.get('retrieval')
    if config is None or hosted is None or config['index'] not in hosted.indexes:
        return {}
    return {'retrieval': {'indexes': {config['index']: hosted.indexes[config['index']].model_dump(mode='json')}}}


def _skill_files(spec, packages, audience):
    skill_files = {}
    for pin in spec.skills:
        matches = [package for package in packages if package['pin'] == pin.hash]
        if len(matches) != 1 or not hasattr(pin, 'path'):
            raise ExportRefused('skills: every local pin requires one complete approved package', part='skill')
        _portable(pin.path)
        if not pin.path.startswith('skills/'):
            raise ExportRefused('skills: approved package destinations must be below skills/', part='skill')
        for relative, text in matches[0]['files'].items():
            # exec: a committed legacy or brain-written spec; code_sandbox: a built agent. The designer writes only the
            # latter; the export accepts both because it ships whatever committed spec it is given (see skill_pins.py).
            if relative.startswith('scripts/') and not (audience == 'internal'
                    and {'exec', 'code_sandbox'} & set(spec.capabilities)):
                raise ExportRefused('skills: scripts and execution ship only to an internal agent that selects the execution '
                                    'capability or the code sandbox', part='skill')
            if relative != 'SKILL.md' and relative.split('/')[0] not in SKILL_DIRS:
                raise ExportRefused('skills: a package holds SKILL.md and files under references/, templates/, assets/ '
                                    'and scripts/ only', part='skill')
            destination = pin.path + '/' + relative
            _portable(destination)
            if destination.casefold() in {name.casefold() for name in skill_files}:
                raise ExportRefused('skills: package destinations overlap', part='skill')
            skill_files[destination] = text
            if len(skill_files) > _MAX_FILES:
                raise ExportRefused('skills: export exceeds the approved package file limit', part='skill')
    return skill_files


def exported_agent_name(display, client):
    """The `name` of the exported agent.yaml (M8): the delivered agent's OpenAPI title, `/v1/models` id and chat page title
    when no widget title is set. Studio's own agent id (`ws_...`) is the committed spec's name, an internal id that a
    customer or an integrator must never see; the exported agent is named by what the person called it, as a name the spec
    allows (`[A-Za-z0-9._-]`, so lowercase words joined by '-'). A name with no such letters (a Persian name, say) takes the
    project name `client`, which `package_name` has already checked."""
    ascii_name = unicodedata.normalize('NFKD', display or '').encode('ascii', 'ignore').decode('ascii')
    slug = re.sub(r'[^a-z0-9]+', '-', ascii_name.lower()).strip('-')[:50].strip('-')
    return slug or client


def tool_owner(routes):
    """{tool name: capability id} of the designing deployment's own composed tools (the brain's), or None when there is no
    composed deployment to ask. Only `exported_policy` reads it."""
    try:
        return dict(routes.composer._assembled_tools(routes.default._spec_ref)[1])
    except (AttributeError, KeyError, TypeError):
        return None


def tool_scopes(routes):
    """{tool name: its scopes} of the designing deployment's own composed tools, or None (`visitor_scopes`)."""
    try:
        return {tool.name: frozenset(tool.scopes) for tool in routes.composer._assembled_tools(routes.default._spec_ref)[0]}
    except (AttributeError, KeyError, TypeError):
        return None


VISITOR_ROLE = 'visitor'
# The scopes of a person's own memory, which every kept non-visitor role of an agent with memory holds
MEMORY_SCOPES = ('memory.read', 'memory.write')
# The reviewer role of a rule the export derives for a capability's write: the client's staff, the role the designing
# deployment's policy names for every write it reviews (clients/brain/src/brain/kernel.py) and the served staff token holds.
REVIEWER_ROLE = 'client'


def capability_tools(spec) -> dict:
    """{tool name: (capability id, ToolSpec)} of the tools the spec's own capabilities declare they build
    (`declared_tools` of the shipped descriptor, read without any host handle), for this spec's audience. A capability that
    declares nothing adds nothing."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.kernel.compose.capabilities import load_capability
    found = {}
    for capability, config in sorted(spec.capabilities.items()):
        declare = getattr(load_capability(CATALOG, capability), 'declared_tools', None) if capability in CATALOG else None
        if callable(declare):
            for tool in declare(config, customer_facing=spec.audience != 'internal'):
                found[tool.name] = (capability, tool)
    return found


def connector_visitor_reads(connector_records) -> bool:
    """RF-27 / whether any connector of the build has a read a website visitor may call (a visitor-bound read, a verified
    lookup or a public read), which takes `visitor.read`."""
    from agentogami.connector_recipes import visitor_reads
    return any(found['bound'] or found['lookup'] or found['public'] for found in (visitor_reads(declaration) for _, declaration in connector_records))


def mcp_visitor_reads(spec) -> bool:
    """Whether a connected MCP server gives this agent a read the client approved for every website visitor (`public` in the
    server's declaration, `agentogami/client_mcp.py`), which a visitor calls with `visitor.read`."""
    from agentogami.client_mcp import VISITOR_READ_SCOPE
    return any(entry.effect is EffectClass.READ and VISITOR_READ_SCOPE in entry.scopes
               for server in spec.mcp.values() for entry in server.allow.values())


def served_grants(spec) -> frozenset:
    """The scopes the served agent grants its every caller for the built agent's own capabilities, whatever the designing
    deployment granted anyone: the designing deployment's tool map cannot name these tools, so no person's grant there holds
    them by itself. RF-53: the hand-off (a visitor may ask for a person; only the client's staff take it, its rule).
    A self-test and a Try chat hold the same (`test_world.world_authority`), so they offer what the served agent offers."""
    granted = set()
    if 'handoff' in spec.capabilities:
        from agentogami.capabilities.handoff.descriptor import HANDOFF_SCOPE
        granted.add(HANDOFF_SCOPE)
    if mcp_visitor_reads(spec):
        granted.add('visitor.read')   # a public read of a connected MCP server: anyone the agent serves may ask for it
    return frozenset(granted)


def visitor_scopes(spec, owner, scopes, kept_queries=(), *, connector_writes=False, connector_visitor_reads=False):
    """The scopes a public-widget visitor of this customer agent holds: exactly those of the tools the approved build
    gives the customer audience (the tools its selected capabilities contribute, `owner`: tool -> capability, `scopes`: tool
    -> scopes), capped by what a widget may ever grant (`delivery.WIDGET_SCOPES`), and never `tools.read`: the only tools
    that need it are a kept query and other reads scoped to the whole account, not to the visitor, so a visitor could read
    another customer's rows. A visitor's own records stay bound by the signed identity where a tool needs it (the shop's
    customer tools); writes keep their approvals (`exported_policy` does not touch them). None when there is no composed
    deployment to ask. a kept query bound to the signed visitor (`query.visitor`), a lookup (`query.lookup`) or public (`query.public`) adds
    `visitor.read`, the one database scope a visitor may hold; any other kept query stays staff and internal only."""
    if owner is None or scopes is None:
        return None
    built = capability_tools(spec)     # The built agent's own capability tools, which the designing deployment may not have
    owner = {**owner, **{name: capability for name, (capability, _) in built.items()}}
    scopes = {**scopes, **{name: tuple(tool.scopes) for name, (_, tool) in built.items()}}
    from agentogami.hosts.delivery import WIDGET_SCOPES
    held = {scope for tool, capability in owner.items()
            if capability in spec.capabilities and capability not in _INTERNAL_ONLY for scope in scopes.get(tool, ())}
    if (any('visitor' in query or 'lookup' in query or query.get('public') is True for query in (record['declaration']['query'] for record in kept_queries))
            or connector_visitor_reads):
        held.add('visitor.read')   # RF-27: a connector read a visitor may call takes the same one scope
    held |= served_grants(spec)
    if connector_writes:
        # WR1 review 1 (the shop pattern): a visitor may ask for a connector write; client staff approve each call
        # on its card (not_requester forced for a customer agent). Not tied to the visitor's own records ('s rule).
        from agentogami.connector_recipes import CONNECTOR_WRITE_SCOPE
        held.add(CONNECTOR_WRITE_SCOPE)
    return sorted((held & WIDGET_SCOPES) - {'tools.read'})


def own_tool_names(spec, client_root=None, *, project=False) -> frozenset:
    """The names of the tools the spec's own `tools.modules` declare (a designed or registered tool, a kept query, a connector's
    or a custom tool's operations), read the way compose reads them (`gather_bindings` at `client_root`, as the composer's validate
    does). `project`: `client_root` is a rendered project not on the path, made importable for the read the way `agentogami check`
    does. A module that does not import names nothing here; validate refuses it by name."""
    from agentogami.kernel.compose.tools import gather_bindings
    if not spec.tools.modules:
        return frozenset()
    if not project:
        return frozenset(binding.spec.name for binding in gather_bindings(spec.tools.modules, _client_root=client_root)[0])
    from agentogami.hosts.check import _client_importable
    with _client_importable(client_root, spec.tools.modules):
        return frozenset(binding.spec.name for binding in gather_bindings(spec.tools.modules, _client_root=client_root)[0])


def exported_policy(spec, owner, *, audience=None, visitor=None, connector_writes=False, own_tools=frozenset()):
    """The policy a delivered agent carries: the rules for ITS OWN tools (e2e golden bakery, D5).

    The committed spec carries the designing deployment's policy (the kernel registers one policy per deployment, so a build
    in that host cannot differ), and its approvals are about the deployment's tools: the brain's `brain.build_agent`,
    `create_task`, `approve_scaffold_tool` ... A delivered FAQ bot shipped them all, with a client role of scopes it has no tool
    for. An approval rule is about one tool, and the only tools of the deployment a delivered agent also has are those its
    selected capabilities contribute (`owner`: tool name -> capability id), so only those stay. Roles are a ceiling
    the reviewers of the kept approvals must be in, so they stay with the approvals and go when none stays (an empty `roles`
    narrows nothing). The denial limit and the controls stay. With no `owner` nothing is removed.

    A customer agent whose roles stay gets a separate `visitor` role (`visitor_scopes`), so a public-widget visitor
    holds exactly its tools' scopes instead of nothing (a principal that names no listed role has no scope). The
    approvals are unchanged: the visitor is never a reviewer.

    WR1: an agent with a connector write (`connector_writes`) keeps the `connector.write` rule, its writes' one reviewer
    rule (agentogami/connector_recipes.py), and with it the roles; without it every write of the delivered agent is denied."""
    from agentogami.connector_recipes import CONNECTOR_WRITE_RULE
    policy = spec.policy.model_dump(mode='json')
    if owner is None:
        return policy
    from agentogami.capabilities.handoff.descriptor import HANDOFF_TOOL
    from agentogami.kernel.compose.validation import needs_reviewer_rule
    # (N1, live uc01): `owner` is the DESIGNING deployment's map, and the brain has no shop, so the shop's write lost its rule
    # here and the served host refused the agent at start. The built agent's own capability tools come from their descriptors.
    built = capability_tools(spec)
    owner = {**owner, **{name: capability for name, (capability, _) in built.items()}}
    policy['approvals'] = {tool: rule for tool, rule in policy['approvals'].items()
                           if owner.get(tool) in spec.capabilities or (connector_writes and tool == CONNECTOR_WRITE_RULE)
                           or tool in own_tools   # A tool of the agent's own modules (a designed write) keeps its rule
                           or (tool == HANDOFF_TOOL and 'handoff' in spec.capabilities)}   # RF-53: its one reviewer rule
    for name, (_, tool) in sorted(built.items()):
        if needs_reviewer_rule(tool) and name not in policy['approvals']:
            # A capability's write always waits for the client's team (the Inbox, a staff rule may approve it);
            # never approval-free by default. A customer never approves their own call.
            policy['approvals'][name] = {'reviewers': {'role': REVIEWER_ROLE,
                                                       'not_requester': (audience or spec.audience) != 'internal'}}
    if not policy['approvals']:
        policy['roles'] = {}
    if 'memory' in spec.capabilities:
        # An agent designed with memory offers it to the people it serves, with or without an approval rule. A kept role
        # is the designing ceiling (the brain's `client` role), which names no memory scope, so its staff held no memory tool
        # whenever a rule kept the roles. Only these two, only for a spec with memory; the visitor's role is added below as given.
        for role, scopes in policy['roles'].items():
            if role != VISITOR_ROLE:
                policy['roles'][role] = [*scopes, *(scope for scope in MEMORY_SCOPES if scope not in scopes)]
    if audience == 'customer' and visitor is not None and policy['roles']:
        policy['roles'][VISITOR_ROLE] = list(visitor)
    return policy


def _internal_host(host):
    """A gateway address only the designing stack can reach: no dot (a Compose service name), a loopback or private address,
    or a local-only suffix."""
    if not host or '.' not in host or host == 'localhost' or host.endswith(('.local', '.internal', '.lan', '.localdomain')):
        return True
    try:
        address = ip_address(host)
    except ValueError:
        return False
    return address.is_private or address.is_loopback or address.is_link_local


def deliverable_base_url(provider, url, template_url):
    """The `base_url` a delivered agent's deploy file names (e2e golden bakery, D10). The designing deployment reaches its
    gateway by an internal address (`http://gwproxy:9000/api/anthropic`), which means nothing to the client. An internal address
    becomes the template's public address for the same provider when it has one, else a placeholder the operator replaces
    (`.invalid` never resolves), keeping the path that selects the wire."""
    parts = urlsplit(url)
    if not _internal_host(parts.hostname):
        return url
    return template_url or f'https://set-the-{provider}-gateway-address.invalid{parts.path}'


_CAPABILITY_WORDS = {'retrieval': 'search of its knowledge', 'memory': 'memory', 'woocommerce': 'the shop connector',
                     'knowledge': 'knowledge ingest', 'exec': 'code execution', 'tasks': 'tasks', 'trg': 'schedules',
                     'code_sandbox': 'a private code sandbox (a container of its own, with no internet and no keys)',
                     'email': 'email from the client\'s own mail account',
                     'delegation': 'sub-agents for separate lookups',
                     'handoff': 'hand-off to a person on your team'}


# What Studio's design stage does with a client's words, said once in the README and in the text DevOps
# uses for contracts. It names no service.
# Decided (owner, card `al-model-route-questions`, 2026-11-19; Q5): the design stage stays on agentogami's own model services and
# the sentence below says so; moving it to the client's route is a later decision, before the first contract that promises residency
# for the design stage.
MODEL_ROUTE_DISCLOSURE = ("While the agent is designed and tested in agentogami Studio, your documents and test messages are processed by "
                          "agentogami's own model services; the deployed agent uses the model route named below.")


def model_route_inventory(spec) -> dict:
    """Per role, the model in words, the kind of route and its region. Phase 1 has only the gateway (`null` region);
    the export carries no route of its own, so the line says what the export itself would use if run as it is."""
    return {role: {'model': model_words(item.model), 'kind': 'gateway', 'region': None} for role, item in spec.models.items()}


def _readable(display, client):
    """The name the README and the report show: the agent's display name as a person reads it, else the project name."""
    return ' '.join((display or '').split()) or client


def _readme(*, title, spec, audience, tools, knowledge, base_urls, woocommerce, cases=0, web=False, signin=(), mail=None):
    """The delivered project's README: this agent, what it holds and how to run it locally (no CI, no hosting)."""
    profile = ('`assist`: it reads and answers; it cannot change anything' if spec.profile.value == 'assist' else
               f'`{spec.profile.value}`: it can change things with its tools, each change through approval, or at once where its client said so')
    parts = [f'- Tools: {", ".join(tools)}' if tools else '- Tools: none (it answers from its instructions' + (
        ' and its knowledge)' if knowledge else ')')]
    if knowledge:
        parts.append('- Knowledge: ' + ', '.join(f'`knowledge/{index}/` ({sources} source(s), {chunks} chunk(s), texts only)'
                                                 for index, sources, chunks in knowledge))
    steps = ['Copy `.env.example` to `.env`, fill every value (the secrets never live in a file of this project), and load it '
             'into your shell.']
    if base_urls:
        steps.append('Set `base_url` of ' + ', '.join(f'`{name}`' for name in base_urls) + ' in `deploy/dev.yaml` and '
                     '`deploy/prod.yaml`: the address of the model gateway you use (the designing stack\'s own was not exported).')
    steps.append('`agentogami check --env dev` prints one line per finding and exits 0 when the composition is sound.')
    if knowledge:
        steps.append('`agentogami knowledge load --env dev` embeds the knowledge texts through this project\'s own embedding '
                     'route and stores them. `agentogami package ... --up` (below) does it for you.')
    steps.append('`agentogami package --wheel agentogami-<release>-py3-none-any.whl --ui-dist <built chat page> --up` builds the '
                 'container, starts it with its database on `127.0.0.1` and runs one smoke chat'
                 + (' after loading the knowledge' if knowledge else '') + '; `RUNBOOK.md` in its output says how to install it '
                 'on the client\'s own host.')
    if web:
        steps.append(f'Web search is optional: to turn it on, give `{WATERCRAWL_KEY_VARIABLE}` your own WaterCrawl API key '
                     '(watercrawl.dev, or your own server with `AGENTOGAMI_SECRET_WATERCRAWL_BASE_URL`); leave it empty and the agent '
                     'still reads web pages, and says plainly that search is not set up. A search costs you WaterCrawl credits.')
    if signin:
        steps.append('Sign in to ' + ', '.join(f'`{name}`' for name in signin) + ' (a connected MCP server that asks for a sign-in; '
                     'the sign-in itself is not exported): set `AGENTOGAMI_PUBLIC_ORIGIN` to the address people reach this host at '
                     '(`https://host[:port]`), start it, and use the Sign in button of the server\'s card once. If this host has no '
                     'such address, connect the server with a key instead (bearer, or in a header).')
    if woocommerce:
        steps.append('Add the account and user that own the shop credentials to `deploy/dev.woocommerce.yaml` and '
                     '`deploy/prod.woocommerce.yaml`.')
    if mail:
        steps.append(f'Email goes out from your own mail account, entered on the host that runs the agent under the reference '
                     f'`{mail}`: in the appliance, on its console (RUNBOOK.md, "Connection keys"); on a host of your own, '
                     'add `deploy/<env>.email.yaml` naming the `account` and `user` who enter it. Until then the agent says '
                     'plainly that its mail account is not connected, and sends nothing.')
    numbered = '\n'.join(f'{number}. {step}' for number, step in enumerate(steps, 1))
    return f"""# {title}

An agent built with agentogami for {'your customers' if audience == 'customer' else 'your staff'}. Profile: {profile}.

## What it holds

- Instructions: inline in `agent.yaml` (`instructions`); edit them there.
- Model: {', '.join(f'`{role}` is {model_words(item.model)}' for role, item in spec.models.items())}
{chr(10).join(parts)}
- Limits: {spec.limits.per_run.model_requests} model requests and {spec.limits.per_run.tool_calls} tool calls a run, USD {spec.budget.per_run} a run.
- Model route: agentogami's test model service; served by Go live, it runs on that server's managed model services with no named region, unless the server's operator assigns it a direct provider account and region.

| Path | What it is |
| --- | --- |
| `agent.yaml` | The agent: profile, model, instructions, tools, limits |
| `deploy/dev.yaml`, `deploy/prod.yaml` | Where it runs: the model provider and the database, by secret reference only |
| `.env.example` | The names of the secrets to give values to |
| `export-report.json` | What was exported, what was not, and what the operator must still do |
{'| `knowledge/` | The knowledge texts the agent answers from |' + chr(10) if knowledge else ''}{
'| `' + EVAL_CASES + '` | The ' + str(cases) + ' self-test case(s) you approved: each question and what a right answer does. '
'Re-check the agent against them after a change |' + chr(10) if cases else ''}
## Model route

{MODEL_ROUTE_DISCLOSURE}

{chr(10).join(f'- `{role}`: {item["model"]}, agentogami\'s test model service (no region)' for role, item in model_route_inventory(spec).items())}

## Run it

{numbered}

Nothing here is hosted for you, and nothing runs in CI: you run it on your own host.
"""


def _pyproject(created, template, has_src, title):
    """The delivered project's `pyproject.toml` (D7): the template's name, version and its one agentogami pin (which
    `agentogami package` reads to check the wheel it is given), without the template's CI notes and pin-bump workflow, its test
    group, or a source folder the project does not have."""
    project = template[template.index('[project]'):template.index('# Test tooling')].rstrip() + '\n'
    project = re.sub(r'(?m)^description = .*$', 'description = ' + json.dumps(title, ensure_ascii=False), project)
    find = '[tool.setuptools.packages.find]\nwhere = ["src"]\n' if has_src else '[tool.setuptools]\npackages = []\n'
    return ('# pyproject.toml: this delivered agent and the one agentogami release it runs on. `agentogami package` reads the pin\n'
            '# below and checks the wheel it is given against it; the SDKs agentogami runs on are pinned by that release.\n'
            '[build-system]\nrequires = ["setuptools==84.0.0"]\nbuild-backend = "setuptools.build_meta"\n\n'
            + project + '\n' + find)


def _trim_template(root, created, keep):
    """Remove what `create_client` wrote that a delivered agent does not use (e2e golden bakery, D7): the template's CI and
    Dependabot files, its example tools and evals, the unread `prompts/system.md` (the instructions are inline in agent.yaml
    and win, `kernel/compose/load.py`) and its docs. Returns the files that stay."""
    kept = set()
    for relative in created.files:
        if relative in keep:
            kept.add(relative)
        else:
            (root / relative).unlink()
    for directory in sorted((path for path in root.rglob('*') if path.is_dir()), key=lambda path: len(path.parts), reverse=True):
        if not any(directory.iterdir()):
            directory.rmdir()
    return kept


def render_project(spec, deploy, packages, *, client, audience, channels, spec_ref, staging, kept_queries=(),
                   knowledge=None, domain_tools=None, woocommerce=None, agent_name=None, display_name=None,
                   tool_owner=None, tool_scopes=None, cases=None, http_connectors=None, custom_tools=None, client_mcp=None,
                   email_relay=False, quality=None):
    """Create under the caller's owned `staging` folder, then archive explicit files only. `agent_name` is the exported
    agent's name (`exported_agent_name`); none keeps the committed spec's. `display_name` is how a person reads it (the
    README's title); `tool_owner` is the designing deployment's tool -> capability map (`exported_policy`); `cases` is
    `ClientExport._cases`' document, written as `evals/cases.json` when it holds a case."""
    package_name(client)
    knowledge, domain_tools = knowledge or {}, domain_tools or {}
    if audience != spec.audience:
        raise ExportRefused('export audience must match the committed AgentSpec')
    if audience == 'internal' and (set(channels) | set(deploy.channels)) & {
            'customer', 'public_widget', 'anonymous_api'}:
        raise ExportRefused('internal exports cannot attach customer channels')
    try:
        query_sources = verify_kept_sources(kept_queries, spec.tools.modules)
    except (WorkspaceError, ValueError, TypeError, KeyError):
        raise ExportRefused('tools.modules: fixed query source is not exact approved data', part='tool') from None
    http_connectors = dict(http_connectors or {})
    connector_records = _connector_records(http_connectors)
    custom_tools = dict(custom_tools or {})
    tool_records = _custom_tool_records(custom_tools)
    client_mcp = dict(client_mcp or {})
    mcp_records = _client_mcp_records(client_mcp)
    if set(spec.tools.modules) != (set(query_sources) | {module for module, _ in connector_records}
                                   | {module for module, _ in tool_records} | {module for module, _ in mcp_records}):
        raise ExportRefused('tools.modules: only named queries, connectors and custom tools the platform generated can '
                            'be exported, each with its exact generated source', part='tool')
    for name in spec.capabilities:
        if name not in _CAPABILITIES:
            raise ExportRefused('capabilities: only retrieval, memory, woocommerce, web, sub-agents (delegation) and, for '
                                'internal agents, knowledge, execution, a private code sandbox and schedules are supported in this slice')
        if name in _INTERNAL_ONLY and audience != 'internal':
            raise ExportRefused('capabilities: knowledge ingest, execution and schedules ship only to an explicitly '
                                'internal agent')
    if 'code_sandbox' in spec.capabilities and {'exec', 'tasks'} & set(spec.capabilities):
        raise ExportRefused('capabilities: the private code sandbox is never exported beside execution or tasks')
    if spec.profile.value == 'operator' and 'code_sandbox' not in spec.capabilities:
        raise ExportRefused('profile: the operator profile is exported only with the private code sandbox')
    if ('woocommerce' in spec.capabilities) != (woocommerce is not None):
        raise ExportRefused('woocommerce: the shop binding is exported with, and only with, a spec that selects the capability', part='connection')
    if names_a_file(spec.instructions):
        raise ExportRefused('instructions: unresolved prompt file export is not supported')
    connectors, hosted = _connectors(spec, deploy, {declaration['name'] for _, declaration in mcp_records}), _hosted_retrieval(spec, deploy)
    skill_files = _skill_files(spec, packages, audience)
    # Approved bytes can still hold a pasted credential (SQL text, a script). Nothing the owner approved is edited
    # in place, so such a file refuses the export, naming the module or path and never the content.
    for module, source in query_sources.items():
        if _text_leak(source, prose=True) == 'holds a secret-shaped literal':
            raise ExportRefused(f'tools.modules: fixed query {module} holds a secret-shaped literal', part='tool')
    for module, _ in connector_records:
        if _text_leak(http_connectors[module], prose=True) == 'holds a secret-shaped literal':
            raise ExportRefused(f'tools.modules: connector {module} holds a secret-shaped literal', part='tool')
    for module, _ in mcp_records:
        if _text_leak(client_mcp[module], prose=True) == 'holds a secret-shaped literal':
            raise ExportRefused(f'tools.modules: MCP server {module} holds a secret-shaped literal', part='tool')
    for module, _ in tool_records:
        if _text_leak(custom_tools[module], prose=True) == 'holds a secret-shaped literal':
            raise ExportRefused(f'tools.modules: custom tool {module} holds a secret-shaped literal', part='tool')
    for path, text in skill_files.items():
        if _text_leak(text, prose=True) == 'holds a secret-shaped literal':
            raise ExportRefused(f'skills: {path} holds a secret-shaped literal', part='skill')
    if domain_tools and audience != 'internal':
        raise ExportRefused('domain_tools: generated code is excluded from customer exports', part='tool')
    if domain_tools and 'exec' not in spec.capabilities:
        raise ExportRefused('domain_tools: they run only through the execution capability, which the committed '
                            'spec does not select', part='tool')
    served = local_indexes(spec, deploy)
    if set(knowledge) != set(served):
        raise ExportRefused('knowledge: the owner\'s index content was not captured for this export', part='knowledge')
    knowledge_files = {}
    for snapshot in knowledge.values():
        try:
            knowledge_files.update(render_index(snapshot))
        except KnowledgeExportRefused as refused:
            raise ExportRefused(str(refused), part='knowledge') from None
    tool_files = {path: text for tool in domain_tools.values() for path, text in tool['files'].items()}
    root = staging / client  # trusted workspace-owned folder; package_name(client) is one path part
    created = create_client(client, root)
    raw = spec.model_dump(mode='json')
    raw['audience'] = audience  # explicit even for the schema's customer default
    if agent_name is not None:
        raw['name'] = agent_name  # export-report.json keeps the committed spec_ref (the internal id) as provenance
    from agentogami.connector_recipes import is_read
    # WR1: a connector write; WR2: a custom tool that declares it writes. Both ask the client on the deployment's one
    # `connector.write` rule, and a visitor may ask for either (staff approve each call)
    connector_writes = (any(not is_read(tool) for _, declaration in connector_records for tool in declaration['tools'])
                        or any(declaration['effect'] == 'write' for _, declaration in tool_records)
                        # item C: a tool of a connected MCP server that is not a read takes the same one rule
                        or any(entry.effect is not EffectClass.READ for _, declaration in mcp_records
                               for entry in spec.mcp[declaration['name']].allow.values() if declaration['name'] in spec.mcp)
                        # `send_email` is a connector write too
                        or 'email' in spec.capabilities)
    visitor = (visitor_scopes(spec, tool_owner, tool_scopes, kept_queries, connector_writes=connector_writes,
                              connector_visitor_reads=connector_visitor_reads(connector_records))
               if audience == 'customer' else None)
    # D7: a delivered agent is the spec, its deployment files and what it answers from, not the `agentogami new` template.
    files = _trim_template(root, created, {'agent.yaml', 'pyproject.toml', '.gitignore', 'deploy/dev.yaml', 'deploy/prod.yaml'})
    (root / 'pyproject.toml').write_text(_pyproject(created, (root / 'pyproject.toml').read_text(encoding='utf-8'),
                                                     bool(query_sources) or bool(connector_records) or bool(tool_records) or bool(mcp_records),
                                                     _readable(display_name, client)), encoding='utf-8', newline='\n')
    for module, source in {**query_sources, **{module: http_connectors[module] for module, _ in connector_records},
                           **{module: custom_tools[module] for module, _ in tool_records},
                           **{module: client_mcp[module] for module, _ in mcp_records}}.items():
        relative = 'src/' + module + '/__init__.py'
        target = root / relative
        target.parent.mkdir(parents=True)
        target.write_text(source, encoding='utf-8', newline='\n')
        files.add(relative)
    # The rules of the tools the delivered agent carries, its own modules' read where they now are (as the served host reads them)
    raw['policy'] = exported_policy(spec, tool_owner, audience=audience, visitor=visitor, connector_writes=connector_writes,
                                    own_tools=own_tool_names(spec, root, project=True))
    (root / 'agent.yaml').write_text(_json(raw), encoding='utf-8', newline='\n')
    for env in ('dev', 'prod'):
        # The platform deployment is not owned by this project. Start from
        # template bindings (including unresolved state and empty identity),
        # and allow only the committed spec's required provider/model routes
        # and the connector/index bindings it selects (references only).
        binding = load_deploy(root / 'deploy' / f'{env}.yaml').model_dump(mode='json')
        providers = {}
        for role in spec.models.values():
            for model_id in (role.model, *role.fallback):
                provider_name, _, model_name = model_id.partition(':')
                provider = deploy.providers.get(provider_name)
                if provider is None or model_name not in provider.models:
                    raise ExportRefused('models: required provider/model binding is unavailable for export', part='model')
                if provider_name not in providers:
                    placeholder = binding['providers'].get(provider_name, {}).get('base_url')
                    providers[provider_name] = {
                        'wire': provider.wire, 'base_url': deliverable_base_url(provider_name, provider.base_url, placeholder),
                        'api_key': provider.api_key.model_dump(mode='json'),
                        'server': provider.server,
                        'unbilled_errors_source': provider.unbilled_errors_source,
                        'models': {},
                    }
                providers[provider_name]['models'][model_name] = provider.models[model_name].model_dump(mode='json')
        binding.update(providers=providers, channels=list(channels), cache_ttl=deploy.cache_ttl)
        if connectors:
            binding['mcp'] = connectors
        if hosted:
            binding['capabilities'] = hosted
        if 'delegation' in spec.capabilities:
            # W11c: the delivered deployment's ceiling for the agent's one level of helpers (design 10.4). The
            # helpers themselves travel in agent.yaml: each host derives and pins them from it (hosts/designed_delegation.py).
            from agentogami.hosts.designed_delegation import HELPER_DEPTH
            binding['capabilities'] = {**binding.get('capabilities', {}), 'delegation': {'max_depth': HELPER_DEPTH}}
        (root / 'deploy' / f'{env}.yaml').write_text(_json(binding), encoding='utf-8', newline='\n')
        if woocommerce is not None:
            # References only: the shop's address and the NAMES of its sealed key pair. The account and user that own the
            # credentials are the delivered deployment's own identity, so the operator adds them (export-report.json).
            shop = {'shop': woocommerce.shop, 'key': woocommerce.key, 'secret': woocommerce.secret,
                    'customer_facing': audience == 'customer'}
            relative = f'deploy/{env}.woocommerce.yaml'
            (root / relative).write_text(_json(shop), encoding='utf-8', newline='\n')
            files.add(relative)
        if 'email' in spec.capabilities and email_relay is True:
            # The platform sends for the served agent; no account owner, server or password is in the project
            from agentogami.hosts.email import RELAY
            relative = f'deploy/{env}.email.yaml'
            (root / relative).write_text(_json({'relay': RELAY}), encoding='utf-8', newline='\n')
            files.add(relative)
        if email_relay is True and any(declaration['auth']['kind'] == 'oauth' for _, declaration in mcp_records):
            # This platform's Go live (the same flag): the served agent asks the platform for each signed-in server's token
            # and holds no grant (hosts/mcp_token_relay.py). A download carries no such file, and Go live checks for it.
            from agentogami.hosts.client_mcp import TOKEN_RELAY
            relative = f'deploy/{env}.mcp.yaml'
            (root / relative).write_text(_json({'relay': TOKEN_RELAY}), encoding='utf-8', newline='\n')
            files.add(relative)
    exported_cases = (cases or {}).get('cases') or []
    # E1: the delivered agent keeps the regression set its self-test passed (bakery run 2: 19 approved, none exported)
    case_files = {EVAL_CASES: _json(cases)} if exported_cases else {}
    for relative, text in {**skill_files, **knowledge_files, **tool_files, **case_files}.items():
        target = root / relative
        if target.exists():
            raise ExportRefused('export: destination file is occupied')
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('x', encoding='utf-8', newline='\n') as stream:
            stream.write(text)
        files.add(relative)
    report = check_client(root, 'dev', EnvSecretResolver({}))
    checked = json.loads(render_json(report))
    base_urls = sorted(name for name, item in providers.items() if urlsplit(item['base_url']).hostname.endswith('.invalid'))
    tools = [*spec.tools.modules, *(_CAPABILITY_WORDS.get(name, f'{name} capability') for name in sorted(spec.capabilities))]
    summary = [(index, len(snapshot.sources), len(snapshot.chunks)) for index, snapshot in sorted(knowledge.items())]
    (root / 'README.md').write_text(_readme(title=_readable(display_name, client), spec=spec, audience=audience, tools=tools,
        knowledge=summary, base_urls=base_urls, woocommerce=woocommerce is not None, cases=len(exported_cases),
        web='web' in spec.capabilities,
        signin=tuple(declaration['name'] for _, declaration in mcp_records if declaration['auth']['kind'] == 'oauth'),
        mail=None if 'email' not in spec.capabilities or email_relay is True else spec.capabilities['email'].get('account')),
        encoding='utf-8', newline='\n')
    files.add('README.md')
    # Adapted from hermes-agent@0a374d167 hermes_cli/profile_distribution.py:
    # _env_template_from_manifest (200): names only; never defaults/values.
    variables = {item.variable for item in report.secrets if item.variable}
    # A fixed query's own login is a reference too, though it lives in the query source and not in deploy/.
    variables.update(variable_for(SecretRef(secret=name)) for name in _kept_refs(kept_queries))
    # W7a: a connector's credentials are references too (its key, Basic pair or OAuth2 client id and secret)
    from agentogami.adapters.http.recipe import refs_of
    from agentogami.custom_tools import refs_of as tool_refs_of
    # WR2: a write tool's keys are references too (names only; the values are the client's, entered on their cards)
    from agentogami.client_mcp import host_of as mcp_host, ref_of as mcp_ref
    connector_refs = ({ref for _, declaration in connector_records for ref in refs_of(declaration)}
                      | {ref for _, declaration in tool_records for ref in tool_refs_of(declaration)}
                      # a sign-in (C2) is no value to put in a file: the delivered host's owner signs in on the host itself
                      | {mcp_ref(declaration) for _, declaration in mcp_records if declaration['auth']['kind'] in ('bearer', 'header')})
    variables.update(variable_for(SecretRef(secret=name)) for name in connector_refs)
    if 'web' in spec.capabilities:
        variables.add(WATERCRAWL_KEY_VARIABLE)  # Optional; the README says so
    (root / '.env.example').write_text(''.join(name + '=\n' for name in sorted(variables)), encoding='utf-8', newline='\n')
    structural = bool(not report.file_refusals and report.validation is not None
        and report.validation.ok and report.client.ok)
    inventory = {
        'knowledge': [{'index': index, 'sources': len(snapshot.sources), 'chunks': len(snapshot.chunks),
            'embedding_vectors': False} for index, snapshot in sorted(knowledge.items())],
        'agent_display_name': display_name,
        'model_route': model_route_inventory(spec),
        'self_test_cases': {'exported': len(exported_cases), 'left_out': int((cases or {}).get('left_out') or 0)},
        'provider_base_urls_to_set': base_urls,
        'hosted_retrieval_indexes': sorted(hosted.get('retrieval', {}).get('indexes', {})),
        'connectors': sorted(connectors),
        'woocommerce': None if woocommerce is None else {'shop': woocommerce.shop,
            'credential_refs': [woocommerce.key, woocommerce.secret]},
        # F2: the identity each query was approved under; the delivered host's token table must map to these ids.
        'queries': [{'module': record['module'], 'name': record['name'],
            'client_id': record['declaration']['binding']['client_id'],
            'tenant_id': record['declaration']['binding']['tenant_id'],
            'subject_id': record['declaration']['binding']['subject_id']}
            for record in sorted(kept_queries, key=lambda item: item['module'])],
        # W7a: each connector recipe, its API and the identity whose stored credentials it uses (like a kept query's)
        'http_connectors': [{'module': module, 'name': declaration['name'], 'base_url': declaration['base_url'],
            'refs': list(refs_of(declaration)), **declaration['owner']} for module, declaration in connector_records],
        # item C: each MCP server the client connected: its address, the NAME of its key and whose stored key it is
        'client_mcp': [{'module': module, 'name': declaration['name'], 'url': declaration['url'], 'ref': mcp_ref(declaration),
            # C2: how the server is signed in to, only when it is not the bearer key every earlier export carried
            **({} if declaration['auth']['kind'] == 'bearer' else {'auth': declaration['auth']['kind']}),
            **({'header': declaration['auth']['header']} if declaration['auth']['kind'] == 'header' else {}),
            **declaration['owner']} for module, declaration in mcp_records],
        # W7b: each custom tool, the hosts it calls (no allowlist now); the agent's host runs it in its own process
        'custom_tools': [{'module': module, 'name': declaration['name'], 'version': declaration['version'],
            'purpose': declaration['purpose'], 'egress': declaration['egress'], 'effect': declaration['effect'],
            # WR2: a write's credential refs and the identity whose stored credentials they are (like a connector's)
            **({'refs': list(tool_refs_of(declaration)), 'owner': declaration['owner']} if declaration['effect'] == 'write'
               else {})} for module, declaration in tool_records],
        'skills': [{'path': pin.path, 'pin': pin.hash} for pin in spec.skills if hasattr(pin, 'path')],
        'domain_tools': [{'name': name, 'version': tool['record']['version'],
            'approval_hash': tool['record']['approval_hash']} for name, tool in sorted(domain_tools.items())],
        # What a public-widget visitor may hold (the delivered host's widget grant); None: not computed
        'visitor_scopes': visitor,
        'credential_refs': sorted({item.name for item in report.secrets} | _kept_refs(kept_queries) | connector_refs
                                  | ({woocommerce.key, woocommerce.secret} if woocommerce is not None else set())),
        'not_exported': ['transcripts', 'evidence log', 'workspace notes', 'credential values', 'embedding vectors',
                         'platform identity, sealing keys and database configuration'],
    }
    (root / 'export-report.json').write_text(_json({'spec_ref': spec_ref.model_dump(mode='json'),
        'audience': audience, 'structural_ok': structural, 'ready': False, 'inventory': inventory,
        'operator_action': 'Configure project identity, install client credentials and run agentogami check for each environment. '
            + (
            'agent.yaml carries the policy roles and approvals of the tools this agent has: review them before assigning any '
            'role. policy.roles is a ceiling: a principal that names no listed role has no scope, and a scope no listed '
            'role names is never granted, so name the roles of this deployment, with the scopes its tools need (a shop agent: '
            'woocommerce.read, woocommerce.write; a scheduling agent: schedules.read, schedules.write), before issuing tokens. The approvals only add pauses.'
            if raw['policy']['roles'] or raw['policy']['approvals'] else
            'agent.yaml carries no policy roles or approvals: no tool of this agent asks for one, and a principal holds the '
            'scopes its deployment grants it.')
            + (' Add the account and user that own the shop\'s credentials to deploy/<env>.woocommerce.yaml (they must be '
               'in the deployment\'s identity table), then enter the REST key pair under the two reference names '
               'listed in the inventory.' if woocommerce is not None else '')
            + (' Enter the key of each connected MCP server under its reference name listed in the inventory (client_mcp).'
               if any(declaration['auth']['kind'] in ('bearer', 'header') for _, declaration in mcp_records) else '')
            + (' The agent reaches a connected MCP server only on a public address. For a server on the client\'s own private network, set '
               'AGENTOGAMI_MCP_ALLOW_PRIVATE_NETWORK=1 in the container of this delivered agent (never on a shared platform).'
               if mcp_records else '')
            + (' A connected MCP server that asks for a sign-in (client_mcp entries with auth oauth) carries no key: its grant '
               'is not exported. Either set AGENTOGAMI_PUBLIC_ORIGIN to the address people reach this host at (https://host[:port]) '
               'and sign in once with the Sign in button on its card here, or connect that server with a key instead '
               '(bearer, or in a header) and enter the key under its reference name.'
               if any(declaration['auth']['kind'] == 'oauth' for _, declaration in mcp_records) else '')
            + (' Set base_url of ' + ', '.join(base_urls) + ' in deploy/<env>.yaml: the designing stack\'s own gateway address '
               'was not exported.' if base_urls else '')
            + (' Load knowledge/<index>/chunks.jsonl into the delivered index with `agentogami knowledge load --env <env>`, '
               "which re-embeds the texts through this project's own embedding route; no vector or key is exported." if knowledge else ''),
        'check': checked, **({} if quality is None else {'quality': quality})}), encoding='utf-8', newline='\n')
    files.update(('.env.example', 'export-report.json'))
    buffer, total = io.BytesIO(), 0
    with zipfile.ZipFile(buffer, 'w', compression=zipfile.ZIP_DEFLATED) as archive:
        for relative in sorted(files):
            # All members come from create_client or verified approved files.
            # The archive shares 's existing 25MiB upload/output ceiling.
            content = (root / relative).read_bytes()
            total += len(content)
            if total > MAX_FILE_SIZE:
                raise ExportRefused('export exceeds the 25 MiB project limit')
            archive.writestr(relative, content)
    data = buffer.getvalue()
    if len(data) > MAX_FILE_SIZE:
        raise ExportRefused('export exceeds the 25 MiB archive limit')
    return data
