"""04.88(5): exact-spec fixed READ tools with retained credential-owner custody.

Reuses sql_tools' dispatch lifetime, final requester check and owned deadline;
the ordinary native READ path needs no CodeSession, Task or execution scope.
"""
import asyncio
import logging
import re
from dataclasses import asdict
from contextlib import asynccontextmanager
from types import MappingProxyType, SimpleNamespace

from agentogami.adapters.sql import MySQLDriver, PostgresDriver, SqlHelper, SqlResult, lookup_row
from agentogami.adapters.sql.free import FreeSqlAccess
from agentogami.adapters.sql.tools import free_read, named_read
from agentogami.contracts import Allow, EffectClass, GuardViolation, PolicySpec, SpecRejected
from agentogami.contracts import RunFence, ToolBinding
# §8: a delivered agent runs on the release image with the export as its client root, so the brain package (the
# product layer behind hosts/kept_queries.py and buildspec_candidate.py) is not there. These are the SQL kit's and the
# composer's own brain-free functions those modules wrap (`kept_query_candidate` and `query_source` are thin wrappers;
# `check_module_sources` moved below hosts in 05.49).
from agentogami.adapters.sql.kept import _candidate as kept_query_candidate, _query_source as query_source
from agentogami.kernel.compose.kept_queries import _read_query, check_module_sources, module_source_problem
from agentogami.kernel.dispatch.capability import authorized_action
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.consume import current_requester
from agentogami.kernel.policy.evaluation import _evaluate
from agentogami.kernel.policy.revisions import current_revision
from agentogami.kernel.policy.scopes import scopes_for

_log = logging.getLogger(__name__)


def _metadata_pins(ref, digest, tool_version):
    """Server-computed hashes the capture metadata may keep verbatim.

    A workspace-built spec's version is its 64-hex source hash, which the generic
    long-blob redaction would otherwise replace; pin that exact value only when it
    has that shape (safe_result refuses any other pin).
    """
    pins = (ref.spec_hash, digest, tool_version)
    return pins + (ref.version,) if re.fullmatch(r'[a-f0-9]{64}', ref.version) else pins


def verify_kept_sources(records, modules, *, client_root):
    """hosts/kept_queries.py:verify_kept_sources for this host, without the product layer: each record is its own canonical
    declaration, is selected, and its file is that exact approved source, read inertly by the composer's own reader
    (`kernel/compose/kept_queries._read_query`: no link, one hard link, bounded, identity rechecked; never evaluated)."""
    for record in records:
        module = record['module']
        candidate = {key: record[key] for key in ('name', 'version', 'declaration')}
        if (module not in modules or module != 'agentogami_kept_' + record['version']
                or record['source'] != query_source(candidate)):
            raise ValueError('kept query differs from selected modules')
        if kept_query_candidate(*_read_query(client_root, module).fn._agentogami_kept_query) != candidate:
            raise ValueError('kept query source changed')


def visitor_arguments(query, actor, arguments):
    """The arguments of a read with its visitor-bound parameter filled from the run's signed widget identity, the way
    the shop's customer tools bind it (`delivery_widget.verified_customer_id`: only a `widget-user:<id>` USER principal, whose
    id the client's server signed). Returns (arguments, None) or (None, the SqlResult error code). The model can never supply
    the value: its tool has no such argument, and one arriving anyway is refused. The value is a bound parameter, never SQL."""
    if query.visitor is None:
        return dict(arguments), None
    # RF-27 / the one rule every read tied to the visitor shares (a connector read's `visitor` too)
    from agentogami.hosts.delivery_widget import bind_visitor
    return bind_visitor(query.visitor, int if query.parameters[query.visitor] is int else str, actor, arguments)


async def lookup_read(limits, binding, query, actor, arguments, read):
    """A lookup by one identifier, as a connector's (`http_recipes.RecipeTools`): only for a person of the account the login
    belongs to, a blank value asks nothing, a website visitor is under the same limits and counts (`LookupLimits`), and only the
    one row of exactly that value comes back. `read(arguments)` runs the fixed query."""
    from agentogami.connector_recipes import IDENTIFIERS_LIMITED_MESSAGE
    if (getattr(actor, 'client_id', None), getattr(actor, 'tenant_id', None)) != (binding.client_id, binding.tenant_id):
        _log.warning('a lookup was refused: the visitor is of another account than the database login (query %s)', query.name)
        return SqlResult(False, 'scope_refused')
    param = query.lookup['param']
    given = arguments.get(param)
    text = '' if given is None else str(given).strip()
    if not text:
        return SqlResult(False, 'not_found')
    asked = {**arguments, param: text if isinstance(given, str) else given}

    async def ask():
        result = lookup_row(query, asked, await read(asked))
        return (True if result.ok else False if result.error == 'not_found' else None), result
    return await limits.look(actor, binding.credential.secret, query.name, text, ask, lambda message: SqlResult(
        False, 'identifiers_limited' if message == IDENTIFIERS_LIMITED_MESSAGE else 'lookup_limited'))


def free_sql_refusal(binding, actor):
    """(1), (5): why a free-SQL read is refused before any I/O, or None. PostgreSQL only in this slice; never a website
    visitor (the tool needs `tools.read`, which a visitor's grant lacks; this holds even if a grant were widened)."""
    from agentogami.hosts.delivery_widget import USER_PREFIX, VISITOR_PREFIX
    if binding.destination.driver != 'postgresql':
        return 'free_sql_postgres_only'
    if str(getattr(actor, 'subject_id', '')).startswith((USER_PREFIX, VISITOR_PREFIX)):
        return 'free_sql_visitor_refused'
    return None


def team_query_refusal(query, actor):
    """Why the client's team's own query is refused before any I/O, or None. A fixed query that reads the whole dedicated database (no
    tenant filter) and is none of `visitor`, `lookup` and `public` is for the client's own people: never for anybody who came through
    a public door (the chat page, the widget, a developer key of the public API). The scope already says so (the tool needs
    `tools.read`, which none of their grants holds); this holds even if a grant were widened."""
    from agentogami.hosts.delivery_widget import website_visitor
    from agentogami.hosts.developer_gateway import SUBJECT_PREFIX
    if query.tenant_scoped or query.visitor is not None or query.public or query.lookup is not None:
        return None
    if website_visitor(actor) or str(getattr(actor, 'subject_id', '')).startswith(SUBJECT_PREFIX):
        return 'team_query_visitor_refused'
    return None


_DAY = re.compile(r'\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2})?)?')


def names_no_person(query, audience, arguments) -> bool:
    """Whether a call of a saved question reads what no one person's record holds, so a self-test may ask the client's own database.
    The class is the approved declaration's: `public` is what every visitor reads without a proof; `visitor` and `lookup` are one
    person's record; a question with none of them is the team's own (`team_query_refusal`), which only an agent for the team is tested
    with. Nothing in the declaration says whether a value given to a team's question names a person (a customer, an order), so such a
    call is one here only when it carries no value, or days alone."""
    if query.visitor is not None or query.lookup is not None:
        return False
    return query.public or (audience == 'internal' and all(
        value is None or type(value) is bool or isinstance(value, str) and _DAY.fullmatch(value) is not None for value in arguments.values()))


async def free_sql_marked(units, owner, binding) -> bool:
    """`login_marked` for free SQL and for a try of a draft: a PostgreSQL login only."""
    return binding.destination.driver == 'postgresql' and await login_marked(units, owner, binding)


async def login_marked(units, owner, binding) -> bool:
    """Read again at each call, from the stored login: still the owner's, still the pinned revision and
    destination, and still marked "This database belongs only to this client". On a served agent the row is the
    agent's own copy, which the deployer marks after Go live checked the owner's mark (golive_deployer `_seed`)."""
    from agentogami.adapters.sql import SqlBinding
    from agentogami.contracts import NotFound
    from agentogami.hosts import credential_rows
    try:
        async with units(scope_of(owner)) as uow:
            row = await credential_rows.owned(uow, binding.credential.secret, owner)
    except NotFound:
        return False
    if row is None or row['dedicated'] is not True or row['kind'] != binding.destination.driver:
        return False
    try:
        return SqlBinding.from_metadata(binding.client_id, binding.tenant_id, binding.subject_id, binding.credential,
                                        str(row['revision']), row['destination']) == binding
    except (TypeError, ValueError):
        return False


class KeptQueryReads:
    def __init__(self, credentials, *, units, fence, authority, clock, client_root, captures=None, require_mark=False,
                 any_database=False, limits=None):
        self.credentials = credentials
        self.units, self.fence, self.authority, self.clock = units, fence, authority, clock
        self.client_root = client_root
        self.captures = captures
        self._limits = limits       # Shared with the connectors' lookups of the same host (hosts/wiring.py)
        # A try of an unbuilt draft (test_world._try_read) reads a NAMED query too only while its login is marked as the
        # client's own (`free_sql_marked`), read again at the start and at the row authority as free SQL's mark is
        self.require_mark = require_mark is True
        # A self-test's saved question needs the mark too, and reads a MySQL login as the served agent does (`login_marked`)
        self.any_database = any_database is True

    async def unmarked(self, query, owner, binding):
        """Whether this read needs the client's mark on the login and does not find it there now."""
        free = isinstance(query, FreeSqlAccess)
        if not free and not self.require_mark:
            return False
        marked = login_marked if self.any_database and not free else free_sql_marked
        return not await marked(self.units, owner, binding)

    @property
    def limits(self):
        if self._limits is None:
            from agentogami.hosts.http_recipes import LookupLimits   # loaded only where a lookup is asked
            self._limits = LookupLimits()
        return self._limits

    def check(self, modules):
        return check_module_sources(self.client_root, modules)

    def source_problem(self, modules):
        """(module, fixed reason) of the first module `check` refuses, for the operator's log; None when all check."""
        return module_source_problem(self.client_root, modules)

    def bind(self, ref, modules, bindings):
        return self.bind_reader(ref, modules, bindings).bindings

    def bind_reader(self, ref, modules, bindings):
        """Only the exact assembled modules contribute declarations to this closure."""
        selected = {}
        for tool in bindings:
            marker = getattr(getattr(tool, 'fn', None), '_agentogami_kept_query', None)
            if marker is None:
                continue
            binding, query = marker
            candidate = kept_query_candidate(binding, query)
            module = 'agentogami_kept_' + candidate['version']
            record = {**candidate, 'registered_version': 1, 'module': module,
                      'source': query_source(candidate)}
            try:
                if binding.client_id != ref.client_id:
                    raise ValueError
                verify_kept_sources((record,), modules, client_root=self.client_root)
            except (ValueError, OSError):
                raise SpecRejected({'refusals': ['kept query lacks its exact approved package']}) from None
            selected[tool.spec.name] = (binding, query)
        bound = _BoundReads(self, ref, modules, selected)
        result = []
        for tool in bindings:
            if tool.spec.name not in selected:
                result.append(tool)
                continue
            binding, query = selected[tool.spec.name]
            reader = free_read if isinstance(query, FreeSqlAccess) else named_read   # Same custody, its own input
            replacement = reader(binding, query, bound.read, capture_ref=bound.capture_ref)
            if (tool.spec.model_dump(exclude={'input_model'}) != replacement.spec.model_dump(exclude={'input_model'})
                    or tool.spec.input_model.model_json_schema() != replacement.spec.input_model.model_json_schema()):
                raise SpecRejected({'refusals': ['kept query declaration changed']})
            result.append(ToolBinding(spec=tool.spec, fn=replacement.fn))
        bound.specs = MappingProxyType({tool.spec.name: tool.spec for tool in result if tool.spec.name in selected})
        bound.bindings = tuple(result)
        return bound


class _BoundReads:
    def __init__(self, source, ref, modules, selected):
        self.source, self.ref = source, ref
        self.modules = tuple(modules)
        self.declarations = MappingProxyType(dict(selected))
        self._capture_refs = {}

    def capture_ref(self, action):
        return self._capture_refs.get(action.prepared.call_key)

    def _invocation(self, action, authority, call, owned=None):
        present, current = namespace_context()
        if (action is None or present is not authority or current is not call or authority is None or call is None
                or not authority.active or not call.active or call.authority is not authority
                or call.task.done() or authority.cancelled() or authority.deps.stop.is_set()
                or (call.task is not asyncio.current_task() and (
                    owned is None or owned is not asyncio.current_task() or owned.done()))
                or authorized_action() is not action or authority.effect is not action.prepared.effect
                or authority.key[1] != action.prepared.call_key[1]
                or action.generation != authority.deps.identity.generation
                or action.prepared.call_key[0] != authority.deps.identity.run_id):
            raise GuardViolation('kept query lacks its exact live READ call')
        return authority.deps.identity

    def _live(self, action, authority, call, owned=None):
        identity = self._invocation(action,authority,call,owned)
        prepared = action.prepared
        if (prepared.effect is not EffectClass.READ or prepared.tool not in self.specs
                or prepared.tool_version != self.specs[prepared.tool].version):
            raise GuardViolation('kept query lacks its exact live READ declaration')
        return identity

    async def _scope(self, uow, action, authority, call, owner, owned):
        identity = self._live(action, authority, call, owned)
        source, prepared = self.source, action.prepared
        binding, _ = self.declarations[prepared.tool]
        run = await source.fence(uow, RunFence(run_id=identity.run_id, generation=identity.generation))
        if (run.principal != identity.principal or run.session_id != identity.session_id or run.cancel_requested
                or (run.client_id, run.spec_hash) != (self.ref.client_id, self.ref.spec_hash)
                or (run.client_id, run.tenant_id) != (binding.client_id, binding.tenant_id)):
            raise GuardViolation('kept query run or destination changed')
        await self._source_scope(uow,run,identity,prepared,owner)
        self._live(action, authority, call, owned)
        return run

    async def _source_scope(self,uow,run,identity,prepared,owner):
        """Same current READ permission for completion and later sample use."""
        source = self.source
        if prepared.tool not in self.specs or prepared.tool_version != self.specs[prepared.tool].version:
            raise GuardViolation('kept source declaration changed')
        binding, query = self.declarations[prepared.tool]
        if (prepared.effect is not EffectClass.READ
                or (binding.client_id,binding.tenant_id)!=(run.client_id,run.tenant_id)
                or (owner.client_id,owner.tenant_id,owner.subject_id)!=(
                    binding.client_id,binding.tenant_id,binding.subject_id)):
            raise GuardViolation('kept source credential owner changed')
        await source.credentials._authorize(uow, owner)
        revision = await current_revision(uow)
        # As in reviewed SqlTools._scope: requester is the last awaited policy
        # input. Its scopes never become the credential owner's scopes.
        current = await current_requester(source.authority, run.principal, self.specs[prepared.tool])
        if revision is None:
            raise GuardViolation('current kept query policy unavailable')
        policy = PolicySpec.model_validate(revision.content)
        requester = current.principal.model_copy(update={'scopes': scopes_for(
            run.principal.scopes & current.principal.scopes, current.roles, policy)})
        if not isinstance(_evaluate(identity.model_copy(update={'principal': requester}),
                prepared, scope=run.scope, tool=self.specs[prepared.tool],
                policy=policy), Allow):
            raise GuardViolation('current kept query policy refused')
        if source.clock() >= min(run.deadline, run.lease_expires_at, run.scope.deadline):
            raise GuardViolation('kept query run expired')
        candidate = kept_query_candidate(binding,query)
        record = {**candidate,'registered_version':1,'module':'agentogami_kept_'+candidate['version'],
            'source':query_source(candidate)}
        verify_kept_sources((record,),self.modules,client_root=source.client_root)

    def _completion(self, action, authority, call, binding, owned, active, pending):
        if self.source.captures is None:
            return None
        async def completed(result, query, safe_metadata):
            from agentogami.capabilities.quality.models import canonical
            from agentogami.kernel.runtime.workspace_reads import verified_workspace
            if query.row_cap > 200 or getattr(query, 'lookup', None) is not None:   # one person's record, and read before it is known to be his
                return
            uow = active[0]
            if uow is None:
                raise GuardViolation('kept source lacks credential custody')
            run = await self._scope(uow, action, authority, call, owned[1], owned[0])
            workspace = await verified_workspace(uow, run)
            if workspace is None:
                return
            facts = {'producer':'kept_query', 'spec_ref':self.ref.model_dump(mode='json'),
                'declaration':kept_query_candidate(binding, query),
                'run_id':run.run_id, 'generation':run.generation, 'session_id':run.session_id,
                'root_run_id':run.root_run_id, 'parent_run_id':run.parent_run_id,
                'principal':run.principal.model_dump(mode='json'), 'source_scope':run.scope.model_dump(mode='json'),
                'prepared':action.prepared.model_dump(mode='json'), 'parent_op_id':action.prepared.op_id,
                'row_cap':query.row_cap, 'workspace_id':workspace.workspace_id,
                'client_id':run.client_id, 'tenant_id':run.tenant_id, 'subject_id':run.principal.subject_id}
            safe = safe_metadata(facts, _sha256=_metadata_pins(self.ref, action.prepared.digest,
                self.specs[action.prepared.tool].version))
            if canonical(safe) != canonical(facts):
                raise GuardViolation('kept source metadata cannot be retained exactly')
            payload = asdict(result)
            if len(canonical({'kind':'sql', 'metadata':safe, 'payload':payload})) > 2*1024*1024:
                return  # Preserve an ordinary larger READ without advertising a sample.
            pending.append(await self.source.captures.record(uow,run,action,kind='sql',
                metadata=safe,payload=payload,row_cap=query.row_cap))
        return completed

    async def read(self, action, declaration):
        try:
            authority, call = namespace_context()
            actor = self._live(action, authority, call).principal
            binding, query = self.declarations[declaration.name]
            lookup = getattr(query, 'lookup', None)   # a free-SQL access has none
            arguments, refused = visitor_arguments(query, actor, action.prepared.args)   # before any I/O
            if refused is None:
                refused = (free_sql_refusal(binding, actor) if isinstance(query, FreeSqlAccess)    # before any I/O
                           else team_query_refusal(query, actor))
            if refused is not None:
                return SqlResult(False, refused)
            source, owned = self.source, [None, None]
            active, pending = [None], []

            def spawn_io(operation):
                self._live(action, authority, call)
                if owned[0] is not None:
                    raise GuardViolation('kept query already owns its I/O task')
                owned[0] = asyncio.create_task(operation())
                return owned[0]

            async def operation():
                current = await source.authority.current(binding.client_id, binding.tenant_id, binding.subject_id)
                if current is None:
                    raise GuardViolation('kept query credential owner unavailable')
                owner = current.principal
                owned[1] = owner
                if await source.unmarked(query, owner, binding):
                    return SqlResult(False, 'free_sql_not_dedicated')

                async def recheck(uow):
                    await self._scope(uow, action, authority, call, owner, owned[0])

                @asynccontextmanager
                async def custody():
                    async with source.units(scope_of(actor)) as uow:
                        await recheck(uow)
                        active[0] = uow
                        yield uow
                        await recheck(uow)  # no stale rows after native I/O waits
                        # Capture's workspace-owner hook may await. Source
                        # authority must be checked after that final owner wait.
                        async def final_source():
                            await recheck(uow)
                        uow.before_commit(final_source)
                        active[0] = None

                secrets = source.credentials._resolver(owner, binding.credential.secret,
                    revision=int(binding.credential_version), _custody=custody, _recheck=recheck)
                async def rows(principal, checked, name):
                    if await source.unmarked(query, owner, binding):
                        return False          # The mark is read again at the row authority itself
                    return principal == actor and checked == binding and name == query.name
                async def no_metadata(*args):
                    return False
                driver = PostgresDriver() if binding.destination.driver == 'postgresql' else MySQLDriver()
                helper = SqlHelper(binding=binding, secrets=secrets, driver=driver, queries=(query,),
                    authorize_rows=rows, authorize_metadata=no_metadata, _credential_owner=owner,
                    _completed=self._completion(action,authority,call,binding,owned,active,pending))
                result = await helper._read(actor, query.name, arguments)
                # _read exits credential custody (including COMMIT) first.
                if result.ok and pending:
                    self._capture_refs[action.prepared.call_key] = pending[0]
                return result

            # Same total deadline/cancellation drain as reviewed SQL exploration.
            if lookup is None:
                return await SqlHelper._deadline(SimpleNamespace(_spawn_io=spawn_io), operation, query.timeout_ms)

            async def read(checked):
                arguments.update(checked)   # the value trimmed
                return await SqlHelper._deadline(SimpleNamespace(_spawn_io=spawn_io), operation, query.timeout_ms)
            return await lookup_read(source.limits, binding, query, actor, dict(arguments), read)
        except Exception:
            return SqlResult(False, 'rows_not_approved')
