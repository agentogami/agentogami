"""05.37 / 04.88 D6: the designer proposes a named query; the client approves it with the build.

A fixed query (04.88) is a generated, inert tool module: one `SELECT`, typed parameters, a tenant predicate and caps, bound to ONE
stored database credential of the owner. amends the predicate: a connection the client marked on its card "this database
belongs only to this client" (`cap_credentials.sealed.dedicated`, set by the authenticated owner alone) may hold a query with no
tenant column; every other connection still requires one. The designer states the query; THIS host builds the binding itself from the owner's
credential record (the model supplies a reference, never a host, port or secret) and stages it with `stage_kept_query`. Staging
registers nothing and changes no live agent: activation is the existing approved build, whose card lists the exact query. The
credential must be the owner's, and its current read-only test must have passed (the same fact the Connections tile reads).
`staged_kept_modules` lists what is staged, so the typed designer may switch exactly those modules on (`set_tool`).
"""
import asyncio
import json
import re
from collections.abc import Mapping
from pathlib import Path

from agentogami.adapters.sql import NamedQuery, SqlBinding
from agentogami.contracts import GuardViolation, NotFound, SecretRef
from brain.ext.workspace import WorkspaceError
from brain.facts import CONNECTIONS_CLOSED
from agentogami.hosts import credential_rows as rows
from agentogami.hosts.kept_queries import _candidate_path, _validate_record, stage_kept_query
from agentogami.kernel.policy import scope_of

_KINDS = {'str': str, 'int': int, 'float': float, 'bool': bool}


class QueryRefused(Exception):
    """Why the query was not staged, in words for the designer (it can fix them or ask the client). `code` is the stable
    reason code of a refusal that only a step of the client lifts (`NOT_DEDICATED_CODE`), carried beside the unchanged words."""

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


# The stable code of "this connection is not marked as belonging only to this client". Only the client lifts
# it, by ticking the box on the database card; the brain has no route to the mark.
NOT_DEDICATED_CODE = 'not_dedicated'


NEEDS_TENANT_COLUMN = ('That connection is not marked as belonging only to this client, so the query needs a tenant column: the '
    'column of the query that holds the client\'s tenant id. If the whole database is the client\'s own, ask the client to tick '
    '"This database belongs only to this client" on the connection\'s card, then propose the query again without a tenant column.')


# NamedQueryArgs' defaults (clients/brain/src/brain/named_query_tools.py). The designer's JSON reaches the host as sent, so a field it
# leaves out takes the same default here; tests/hosts/test_brain_named_query_sql.py checks that the two stay equal.
DEFAULT_ROW_CAP = 100
DEFAULT_TIMEOUT_MS = 5000


def _outside_quotes(sql: str) -> str:
    """The SQL with the text of its quoted strings and names blanked, so a keyword inside quotes is read as text. The adapter's
    shape check runs first and guarantees every quote closes."""
    out, quote = [], None
    for char in sql:
        if quote is None:
            if char in "'\"`":
                quote = char
            out.append(char)
        elif char == quote:
            quote = None
            out.append(char)
        else:
            out.append(' ')
    return ''.join(out)


def _limit_problem(query: NamedQuery):
    """Why a LIMIT in the designer's SQL is refused, or None. The platform applies row_cap to the answer. On a query with a tenant
    column the tenant filter runs after the declared SQL (NamedQuery.bind), so a LIMIT there would cut rows before the filter:
    refused. On a dedicated connection (no tenant filter) a whole-number LIMIT of at most row_cap is harmless: accepted."""
    bare = _outside_quotes(query.sql)
    for found in re.finditer(r'\bLIMIT\b', bare, re.I):
        if query.tenant_scoped:
            return ('LIMIT is not allowed on a query with a tenant column: the tenant filter runs after your SQL, so the LIMIT '
                    'would cut rows before it; the platform applies row_cap')
        literal = re.match(r'\s+(\d{1,9})(?![\w.])', bare[found.end():])
        if literal is None:
            return f'LIMIT must be followed by a whole number of at most {query.row_cap}: the platform applies row_cap'
        if int(literal.group(1)) > query.row_cap:
            return (f'LIMIT {int(literal.group(1))} is above row_cap {query.row_cap}: set LIMIT to at most {query.row_cap}, '
                    'the platform applies row_cap')
    return None


def named_query_of(args, *, dedicated=False) -> NamedQuery:
    """The typed declaration, or QueryRefused naming the one rule it breaks.

    The model never chooses to go without the tenant filter. A query with no `tenant_column` is accepted only when
    `dedicated` is true, and `dedicated` is the owner's mark on the stored connection that the HOST reads (`stage`); the model's
    arguments cannot carry it (`NamedQueryArgs` has no such field).
    P96: each refusal names its own reason. A field the designer leaves out takes its default (DEFAULT_ROW_CAP, DEFAULT_TIMEOUT_MS,
    no parameters); it is never a refusal of its own."""
    column = args.get('tenant_column')
    if column is None and dedicated is not True:
        raise QueryRefused(NEEDS_TENANT_COLUMN, code=NOT_DEDICATED_CODE)
    for key in ('name', 'sql'):
        if key not in args:
            raise QueryRefused(f'The query is not accepted: the declaration has no {key}.')
    declared = args.get('parameters', {})
    if not isinstance(declared, Mapping):
        raise QueryRefused('The query is not accepted: parameters must be an object of name to type, such as {"user_id": "int"}.')
    kinds, optional = {}, set()
    for name, kind in declared.items():
        # A type ending in `?` (`str?`) declares a filter the agent may leave out
        base = kind[:-1] if isinstance(kind, str) and kind.endswith('?') else kind
        if not isinstance(base, str) or base not in _KINDS:
            raise QueryRefused(f'The query is not accepted: parameter {name!r} must have the type str, int, float or bool '
                               '(or str?, int?, float?, bool? for a filter the agent may leave out).')
        kinds[name] = _KINDS[base]
        if base != kind:
            optional.add(name)
    try:
        # NamedQuery's own constructor refuses comment markers, escapes, a second statement and unbalanced quotes or parentheses,
        # because the adapter wraps this text as a subquery and appends the tenant predicate and the row cap.
        query = NamedQuery(args['name'], args['sql'], kinds, column is not None, column,
                           args.get('row_cap', DEFAULT_ROW_CAP), args.get('timeout_ms', DEFAULT_TIMEOUT_MS),
                           visitor=args.get('visitor_parameter'),   # Filled from the signed visitor, never the model
                           optional=frozenset(optional),            # Each used only as (%(p)s IS NULL OR ...)
                           public=args.get('public') or False,      # Information anyone may have: a website visitor may run it
                           lookup=args.get('lookup'))               # One record by the identifier its owner has
    except ValueError as error:
        raise QueryRefused('The query is not accepted: ' + str(error)) from None
    problem = _limit_problem(query)
    if problem is not None:
        raise QueryRefused('The query is not accepted: ' + problem)
    signal = _SIGNALS.search(query.sql)
    if signal is not None:
        raise QueryRefused(f'The query is not accepted: {signal.group(0)} ends or interrupts other database sessions, which a '
                           'read never does')
    return query


# RF-18 review finding 7: a read-only transaction still lets a login end or cancel other sessions of its own role. The whole
# text is searched, quoted names too (`"pg_terminate_backend"(pid)` is a valid call); a string that only mentions the name is
# refused as well, which costs nothing. MySQL's KILL is a statement of its own and cannot appear in one SELECT or WITH.
_SIGNALS = re.compile(r'pg_(?:terminate|cancel)_backend', re.I)


FREE_NEEDS_DEDICATED = ('Free SQL reads the whole database through its approved list, so it needs a connection the client '
    'marked as belonging only to them: ask the client to tick "This database belongs only to this client" on its card, then '
    'propose it again.')
FREE_POSTGRES_ONLY = 'Free SQL works on PostgreSQL connections only for now; on this one, propose fixed queries (sql).'


def free_access_of(args, *, dedicated, driver, metadata, schema):
    """The approved-list declaration of a `propose_named_query` call that gives `tables` in place of `sql`, or QueryRefused
    naming the one rule it breaks. The list is machine truth: every table must be one the connection's schema (`metadata`,
    read by the fixed metadata service just now, of the connection's own `schema`) holds, every column one of that table's.
    The model proposes it; only the client's approval of the build card makes it the agent's."""
    from agentogami.adapters.sql.free import FREE_ROW_CAP, FREE_TIMEOUT_MS, FreeSqlAccess
    if dedicated is not True:
        raise QueryRefused(FREE_NEEDS_DEDICATED)
    if driver != 'postgresql':
        raise QueryRefused(FREE_POSTGRES_ONLY)
    if args.get('public'):
        raise QueryRefused('The access is not accepted: free SQL is for a team agent and can never be public. For what website '
                           'visitors may see, propose fixed queries (sql) marked public.')
    if args.get('lookup'):
        raise QueryRefused('The access is not accepted: free SQL is for a team agent and can never be a lookup. For one record by '
                           'the number a visitor gives, propose a fixed query (sql) with lookup.')
    mixed = [key for key in ('sql', 'tenant_column', 'visitor_parameter') if args.get(key) is not None]
    if mixed or args.get('parameters'):
        raise QueryRefused('The access is not accepted: give `tables` or `sql`, not both (leave out '
                           f'{", ".join(mixed) or "parameters"}): the agent binds its own values at each question.')
    if 'name' not in args:
        raise QueryRefused('The access is not accepted: the declaration has no name.')
    tables = args.get('tables')
    if not _shaped(tables):
        raise QueryRefused(TABLES_SHAPE)
    held, whole_row = {}, set((metadata or {}).get('record_functions') or ())   # the client's own catalog (review 2 (3))
    for entry in (metadata or {}).get('schemas') or ():
        if entry.get('name') == schema:
            held = {table['name']: {column['name'] for column in table.get('columns') or ()}
                    for table in entry.get('tables') or ()}
    tables = {key: list(columns) for key, columns in tables.items()}
    for key, columns in tables.items():
        table_schema, dot, table = key.partition('.')
        if not dot or table_schema != schema:
            # a bare or another schema's name: the access names the connection's own schema, as the list shows it
            raise QueryRefused(f'The access is not accepted: name it {schema}.{table or table_schema} (each table with the '
                               f'connection\'s schema {schema}, exactly as introspect_database shows it).')
        if table not in held:
            known = sorted(held)
            listed = ', '.join(known[:20]) + (f' and {len(known) - 20} more' if len(known) > 20 else '')
            raise QueryRefused(f'The access is not accepted: the connection\'s schema {schema} has no table {table} the login '
                               f'can read (a view is not offered){" (its tables: " + listed + ")" if known else ""}.')
        missing = [column for column in columns if column not in held[table]]
        if missing:
            raise QueryRefused(f'The access is not accepted: {key} has no column {missing[0]} (its columns: '
                               f'{", ".join(sorted(held[table]))}).')
        unsafe = sorted(set(columns) & whole_row)
        if unsafe:   # the pinned list (FreeSqlAccess) is the floor; this is the client's own PostgreSQL and its extensions
            raise QueryRefused(f'The access is not accepted: {key}: a column named {unsafe[0]} cannot be approved for free SQL '
                               '(it is also a function that returns a whole row); read it through a fixed query.')
    try:
        # review 1 (2): every new access carries the self-test marker, so its card says the self-test reads it too
        return FreeSqlAccess(args['name'], {key: tuple(columns) for key, columns in tables.items()},
                             args.get('row_cap', FREE_ROW_CAP), args.get('timeout_ms', FREE_TIMEOUT_MS), self_test=True)
    except ValueError as error:
        raise QueryRefused('The access is not accepted: ' + str(error)) from None


def left_out_columns(access, metadata, schema) -> dict:
    """{schema.table: [columns]} of each table on the approved list whose columns in the connection's schema (`metadata`, the
    read the proposal was checked against) the list leaves out, names sorted; tables with none left out are not named."""
    held = {}
    for entry in (metadata or {}).get('schemas') or ():
        if entry.get('name') == schema:
            held = {table['name']: {column['name'] for column in table.get('columns') or ()} for table in entry.get('tables') or ()}
    found = {}
    for key, columns in access.tables.items():
        missing = sorted(held.get(key.partition('.')[2], set()) - set(columns))
        if missing:
            found[key] = missing
    return found


TABLES_SHAPE = ('The access is not accepted: tables maps each schema.table to a list of its column names, such as '
                '{"public.orders": ["id", "total"]}.')


def _shaped(tables) -> bool:
    """Whether `tables` is a non-empty mapping of names to non-empty sequences of names. Dispatch hands a tool its arguments
    frozen (a JSON object as a mapping proxy, a list as a tuple), so a Mapping and a list or tuple are what count."""
    return (isinstance(tables, Mapping) and bool(tables) and all(
        isinstance(key, str) and isinstance(columns, (list, tuple)) and bool(columns)
        and all(isinstance(column, str) for column in columns) for key, columns in tables.items()))


class NamedQueryHost:
    def __init__(self, kernel, products, credentials, *, introspection=None, root_run_id=None):
        self.kernel, self.products, self.credentials = kernel, products, credentials
        self._introspection = introspection   # The fixed metadata service (a test's seam); else the credentials'
        self.root_run_id = root_run_id        # The run the outbound rule is kept for once a profile showed real values

    async def _binding(self, actor, ref) -> tuple[SqlBinding, bool]:
        """The owner's tested database connection as a binding, and whether the owner marked it dedicated."""
        try:
            cards = await self.credentials.current_tests(actor, [ref])
        except NotFound:   # Issue #112: this person may not hold credentials at all; a refusal, never an unknown write
            raise QueryRefused(CONNECTIONS_CLOSED) from None
        if not cards:
            raise QueryRefused(f'There is no stored connection {ref!r} of yours. Ask the client to add it on its card.')
        [card] = cards
        if not card['current_success']:
            raise QueryRefused('That connection has not passed its read-only test. Test the connection first.')
        async with self.kernel.host.units(scope_of(actor)) as uow:
            try:
                row = await rows.owned(uow, ref, actor)
            except NotFound:
                row = None
        if row is None or row['kind'] not in {'postgresql', 'mysql'}:
            raise QueryRefused('A named query needs a database connection.')
        return (SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id, SecretRef(secret=ref),
                                         str(row['revision']), row['destination']), row['dedicated'] is True)

    async def stage(self, actor, workspace_id, args) -> dict:
        from agentogami.contracts import _thaw
        args = _thaw(args)   # dispatch freezes the model's JSON (tuples, mapping proxies): plain types from here on
        binding, dedicated = await self._binding(actor, args['credential'])
        left_out, profile = {}, None
        if args.get('tables') is not None:      # An approved table and column list for free SQL
            query, left_out, profile = await self._free_access(actor, binding, dedicated, args)
        else:
            query = named_query_of(args, dedicated=dedicated)
        staged = await asyncio.to_thread(self._stage, actor, workspace_id, binding, query)
        if isinstance(profile, dict) and profile.get('values') is True:
            from agentogami.capabilities.web.outbound import mark_client_data_read
            mark_client_data_read(self.root_run_id)   # RF-18 finding 2: real values were read; nothing goes out in this run
        # What the list leaves out of its own tables, for the brain to check against the client's questions (not a receipt);
        # What the listed columns hold, from the same schema read (not a receipt either)
        return {**staged, **({'left_out': left_out} if left_out else {}), **({'profile': profile} if profile else {})}

    async def _free_access(self, actor, binding, dedicated, args):
        if dedicated is not True or binding.destination.driver != 'postgresql':   # refused before any schema read
            return free_access_of(args, dedicated=dedicated, driver=binding.destination.driver, metadata=None, schema=None)
        introspection = self._introspection
        if introspection is None:
            # The schema read is also the proposal's check that the login reads nothing past its own grants
            from agentogami.adapters.sql import PostgresDriver
            from agentogami.hosts.credential_introspection import CredentialIntrospection
            introspection = CredentialIntrospection(self.credentials, driver=PostgresDriver(strict_grants=True))
        try:
            # The same read profiles the proposed columns; only names the schema holds are read, and a refused list's
            # profile is never shown
            result = await introspection.introspect(actor, binding.credential.secret,
                expected_revision=int(binding.credential_version),
                profile=args['tables'] if _shaped(args.get('tables')) else None)
        except NotFound:
            raise QueryRefused('The stored connection changed while it was read; propose the access again.') from None
        if not result.ok:
            raise QueryRefused(f'The connection\'s schema could not be read ({result.error}), so the list cannot be checked; '
                               'test the connection and propose the access again.')
        access = free_access_of(args, dedicated=dedicated, driver=binding.destination.driver, metadata=result.metadata,
                                schema=binding.destination.schema)
        from agentogami.kernel.events.redact import redact_result
        profile = getattr(result, 'profile', None)   # The vault's values and secret shapes scrubbed, as a try's rows
        return (access, left_out_columns(access, result.metadata, binding.destination.schema),
                redact_result(profile) if profile is not None else None)

    def _stage(self, actor, workspace_id, binding, query) -> dict:
        """Version 1, or the next free version when this name already holds a different (immutable) query."""
        version = 1
        while True:
            try:
                record = stage_kept_query(self.products, actor, workspace_id, self.kernel.client.root, binding, query,
                                          version=version)
                return {'module': record['module'], 'name': record['name'], 'version': record['registered_version'],
                        'tool': record['name']}
            except WorkspaceError as error:
                if 'immutable candidate changed' not in str(error) or version >= 20:
                    raise
                version += 1


def open_customer_queries(kept, audience) -> list[str]:
    """The names of the staged queries a customer-facing build may not carry, in order.

    A query with no tenant filter (a dedicated database) reads the client's whole database, so it may serve website visitors
    only when it binds the signed-in customer (`visitor`), looks up one record by its identifier (`lookup`) or the client approves it
    as public (`public`); each holds at run time too: a visitor reaches no other query. Without one it is refused here, naming it; an internal
    (staff) agent may read the whole dedicated database. Reads only the approved declaration the manifest already holds."""
    if audience != 'customer':
        return []
    return [record['name'] for record in kept
            if not record['declaration']['query']['tenant_scoped'] and not record['declaration']['query'].get('visitor')
            and record['declaration']['query'].get('public') is not True and not record['declaration']['query'].get('lookup')]


def free_sql_names(kept) -> frozenset:
    """The names of the staged free-SQL accesses (a kept declaration with `tables`) among `kept`."""
    return frozenset(record['name'] for record in kept if 'tables' in record['declaration']['query'])


# what makes an agent the team's: their words, which the build card then shows for them to approve or change
_FOR_THE_TEAM = ('when the client says in their own words that the agent is for their team, set it with propose_agent_ops '
                 'set_audience internal (the build card shows it as "Your team" under "Who it serves")')


def open_customer_refusal(names, *, free=frozenset()):
    """The refusal `brain.build_agent` shows for `open_customer_queries`, in the shape of every other build refusal. A free-SQL
    access (`free`) is never for customers: its refusal says so and offers no customer binding."""
    refusals = [{'rule': 'free-sql-customer-agent', 'where': 'kept_queries',
        'message': f'{name}: free SQL reads the whole approved list of a dedicated database, so only an agent for the team may '
                   'carry it',
        'hint': f'{_FOR_THE_TEAM}, or switch the access off (set_tool with present false) and propose fixed queries that name '
                'the signed-in customer'}
        for name in names if name in free]
    return {'refusals': refusals + [{'rule': 'open-query-customer-agent', 'where': 'kept_queries',
        'message': f'{name}: this query has no tenant filter (the client\'s dedicated database), so an agent for customers may '
                   'run it only when it names the signed-in customer, is a lookup by one identifier or is public',
        'hint': 'propose the query again with lookup when the visitor gives the number of one record, with visitor_parameter (the '
                'customer id parameter) when it reads a signed-in person\'s records, or with public true when the client wants '
                f'visitors to get it and its rows are information anyone may have; or, {_FOR_THE_TEAM}'}
        for name in names if name not in free]}


def unmarked_refusal(names):
    """The refusal `brain.build_agent` shows when a staged query reads a whole database whose connection is no longer marked
    (or never was, or is no longer the owner's): the build card must not call it "dedicated" when it is not."""
    return {'refusals': [{'rule': 'open-query-not-dedicated', 'where': 'kept_queries',
        'message': f'{name}: this query has no tenant filter, but its connection is not marked as belonging only to this client '
                   'any more',
        'hint': 'ask the client to tick "This database belongs only to this client" on the connection\'s card again, or propose '
                'the query again with a tenant column'} for name in names]}


def stale_refusal(stale):
    """The refusal `brain.build_agent` shows when staged queries (name, module) are pinned to a login the owner has since entered
    again (a new value or destination: a new revision) or no longer holds. The approval pins the exact login, and Go live releases
    only that revision, so such a build could never go live. Proposing a query again pins the login as it is now.
    One refusal names them all: the reason the designer reads shows only the first three refusals (`_spec_reason`)
    staged four lookups on one login."""
    names = ', '.join(name for name, _ in stale)
    modules = ', '.join(module for _, module in stale)
    return {'refusals': [{'rule': 'query-credential-changed', 'where': 'kept_queries',
        'message': f'{names}: pinned to the database login as it was when proposed; the client has entered that login again '
                   'since (or it is no longer stored)',
        'hint': f'call propose_named_query again for each of {names} with the same arguments (the connection must pass '
                f'test_connection), then propose_agent_ops: set_tool with present false on {modules}, and set_tool on each '
                'module the new proposals return; then build again'}]}


def staged_kept_modules(store, workspace_id) -> tuple[str, ...]:
    """The kept-query modules staged for this workspace and still exactly what was staged (a changed record is not offered)."""
    directory = store._find(workspace_id) / 'design' / 'kept-queries'
    if not directory.is_dir():
        return ()
    found = []
    with store.writer(workspace_id):
        for path in sorted(directory.glob('q-*.json')):
            try:
                record = json.loads(path.read_text(encoding='utf-8'))
                _validate_record(record)
                found.append(record['module'])
            except (OSError, ValueError, KeyError, TypeError, WorkspaceError):
                continue
    return tuple(dict.fromkeys(found))


def capture_staged_modules(store, workspace_id, client_root, modules):
    """The exact staged records for the kept modules a typed spec uses, in module order; a module with no staged record is an error.

    Same custody checks as the BuildSpec path (`capture_kept_queries`): the record is validated, belongs to the workspace owner and
    its generated source is byte-identical to what composition will read."""
    from agentogami.hosts.kept_queries import capture_kept_queries
    wanted = [module for module in modules if module.startswith('agentogami_kept_')]
    if not wanted:
        return ()
    directory = store._find(workspace_id) / 'design' / 'kept-queries'
    by_module = {}
    with store.writer(workspace_id):
        for path in sorted(directory.glob('q-*.json')) if directory.is_dir() else ():
            record = json.loads(path.read_text(encoding='utf-8'))
            by_module[record.get('module')] = record
    selected = []
    for module in wanted:
        record = by_module.get(module)
        if record is None:
            raise WorkspaceError(f'kept query {module} is not staged for this workspace')
        selected.append({'name': record['name'], 'version': record['registered_version']})
    captured = capture_kept_queries(store, workspace_id, client_root, {'registered_tools': selected})
    if [item['module'] for item in captured] != wanted:
        raise WorkspaceError('a staged kept query changed')
    return captured
