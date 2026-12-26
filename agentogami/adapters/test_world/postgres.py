"""04.97 scratch PG resources; identifiers/data come from an approved snapshot.

DDL is constructed from a closed scalar type set, never copied from client SQL.
No defaults, executable definitions, extensions or triggers are reproduced.
"""
from dataclasses import dataclass
from contextlib import asynccontextmanager
from dataclasses import replace
from functools import lru_cache
import json
import math
import os
import re
from datetime import date, datetime
from decimal import Decimal
from secrets import token_hex
from types import MappingProxyType
from uuid import UUID

import psycopg
from psycopg import sql as pgsql
from psycopg.types.json import Jsonb
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import dialect as pg_dialect

from agentogami.adapters.sql import PostgresDriver, SqlDestination, SqlRefused, SqlResult
from agentogami.adapters.sql.postgres import _UnpooledConnection
from agentogami.contracts import Secret, ToolOutcome
from agentogami.testing.fakes.connector import FakeConnector, ResponseLost


# SQL standard names returned by existing SqlIntrospector, not executable DDL.
TYPES = {'text': 'TEXT', 'character varying': 'TEXT', 'character': 'TEXT',
    'smallint': 'SMALLINT', 'integer': 'INTEGER', 'bigint': 'BIGINT',
    'numeric': 'NUMERIC', 'real': 'REAL', 'double precision': 'DOUBLE PRECISION',
    'boolean': 'BOOLEAN', 'uuid': 'UUID', 'date': 'DATE',
    'timestamp without time zone': 'TIMESTAMP', 'timestamp with time zone': 'TIMESTAMPTZ',
    'json': 'JSON', 'jsonb': 'JSONB'}



# ephemeral role is allowed its exact owned world grants, and nothing in other
# application schemas, including PUBLIC/column/sequence/definer privileges.
# No permission probe performs a write. This is also checked on every session.
_WORLD_PRIVILEGES = text("""
WITH reachable AS (
 SELECT r.* FROM pg_catalog.pg_roles r
 WHERE pg_catalog.pg_has_role(CAST(:role AS text), r.oid, 'MEMBER')
)
SELECT NOT (
 EXISTS (SELECT 1 FROM reachable WHERE rolname<>:role OR rolsuper OR rolcreatedb
  OR rolcreaterole OR rolreplication OR rolbypassrls)
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_database d
  WHERE d.datname=current_database() AND
   (d.datdba=r.oid OR pg_catalog.has_database_privilege(r.oid,d.oid,'CREATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_namespace n
  WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND
   (n.nspowner=r.oid OR pg_catalog.has_schema_privilege(r.oid,n.oid,'CREATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname<>:world AND n.nspname !~ '^pg_' AND n.nspname<>'information_schema'
  AND c.relkind IN ('r','p','v','m','f') AND
   (c.relowner=r.oid OR pg_catalog.has_table_privilege(r.oid,c.oid,
      'SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
    OR pg_catalog.has_any_column_privilege(r.oid,c.oid,'SELECT,INSERT,UPDATE,REFERENCES')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
  WHERE n.nspname<>:world AND c.relkind='S' AND
   (c.relowner=r.oid OR pg_catalog.has_sequence_privilege(r.oid,c.oid,'SELECT,USAGE,UPDATE')))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_proc p
  JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
  WHERE n.nspname !~ '^pg_' AND n.nspname<>'information_schema' AND
   (p.proowner=r.oid OR (p.prosecdef AND pg_catalog.has_function_privilege(r.oid,p.oid,'EXECUTE'))))
 OR EXISTS (SELECT 1 FROM reachable r, pg_catalog.pg_largeobject_metadata l
  WHERE l.lomowner=r.oid OR EXISTS (SELECT 1 FROM pg_catalog.aclexplode(l.lomacl) a
   WHERE a.privilege_type IN ('SELECT','UPDATE') AND a.grantee IN (0,r.oid)))
)
""")


@dataclass(frozen=True)
class DatabaseSnapshot:
    source_schema: str
    tables: tuple
    rows: object
    foreign_keys: tuple = ()


# Self-test bug 2026-12-02: a row value its column can never hold made every world creation fail at its INSERT (`create`:
# "world_provision_failed"), so every case of the self-test ended invalid. `validate_database` refuses it first, by what Postgres
# itself refuses when the value is bound as `create` binds it (probed on the test server; tests/adapters/test_test_world_row_types.py):
# only a value that can never fit is refused, never one Postgres would take. Text kinds take any scalar; date and time kinds take
# any text (Postgres reads many formats), so their text is left to Postgres.
_INTEGER_RANGE = {'SMALLINT': 2 ** 15, 'INTEGER': 2 ** 31, 'BIGINT': 2 ** 63}
_BOOLEAN_WORDS = ('true', 'false', 'yes', 'no', 'on', 'off')


def _kind_of(value):
    return ('true or false' if isinstance(value, bool) else 'a number' if isinstance(value, (int, float))
            else 'text' if isinstance(value, str) else 'an object' if isinstance(value, dict)
            else 'a list' if isinstance(value, list) else 'another value')


def _unfit(kind, value):
    """What `value` is (its kind, never the value) when a column of `kind` (a TYPES value) can never hold it, else None."""
    if kind in {'JSON', 'JSONB'}:
        return None
    if isinstance(value, (dict, list)) or not isinstance(value, (str, bool, int, float)):
        return _kind_of(value)
    if kind == 'TEXT':
        return None
    if kind in _INTEGER_RANGE:
        if isinstance(value, bool):
            return _kind_of(value)
        if isinstance(value, str):
            if not re.fullmatch(r'\s*[+-]?[0-9]+\s*', value):
                return 'text'
            value = int(value)
        if isinstance(value, float) and not math.isfinite(value):
            return 'a number out of its range'
        limit = _INTEGER_RANGE[kind]
        return None if -limit <= round(value) < limit else 'a number out of its range'
    if kind in {'NUMERIC', 'REAL', 'DOUBLE PRECISION'}:
        if isinstance(value, bool):
            return _kind_of(value)
        if isinstance(value, str):
            try:
                float(value)
            except ValueError:
                return 'text'
        return None
    if kind == 'BOOLEAN':
        if isinstance(value, bool):
            return None
        if isinstance(value, str):
            word = value.strip().lower()
            # Postgres takes each word, a unique prefix of it ("t", "n", "of"), and 1 or 0; "o" alone is not unique
            fits = word in {'1', '0'} or (word not in {'', 'o'} and any(full.startswith(word) for full in _BOOLEAN_WORDS))
            return None if fits else 'text'
        return _kind_of(value)
    if kind == 'UUID':
        if not isinstance(value, str):
            return _kind_of(value)
        try:
            UUID(value.strip())
        except ValueError:
            return 'text'
        return None
    return None if isinstance(value, str) else _kind_of(value)   # DATE, TIMESTAMP, TIMESTAMPTZ


# The plain sentence of each refusal of `validate_database` (`world_problem`); the row type refusal carries its own words.
WORLD_PROBLEMS = {
    'sample_cap_exceeded': 'it holds more rows than its row_cap (at most 200)',
    'unsupported_schema': ('its schema is not one a test world can make: one postgresql schema, tables of distinct names, columns '
                           'of the supported types with nullable true or false, and primary keys among the columns'),
    'unsupported_sample': 'a row does not name exactly the columns of its table, or rows name a table the schema does not hold',
}


def world_problem(fixture):
    """Self-test bug 2026-12-02: why no test world can ever be made from `fixture` (a fixture payload's JSON), in plain words, or
    None when one can. The same check every world creation runs first (`validate_database`), so a staging or an admission that
    asks it refuses exactly the worlds that could never be made."""
    try:
        validate_database(fixture)
    except ValueError as error:
        code, _, words = str(error).partition(': ')
        return words or WORLD_PROBLEMS.get(code, code)
    except (KeyError, TypeError, AttributeError):
        return WORLD_PROBLEMS['unsupported_schema']
    return None


def validate_database(fixture):
    """Validate before any provisioning I/O; the 200-row privacy cap includes edges."""
    cap = fixture['row_cap']
    if type(cap) is not int or not 0 < cap <= 200:
        raise ValueError('sample_cap_exceeded')
    schema = fixture['schema']
    if schema.get('engine') != 'postgresql':
        raise ValueError('unsupported_schema')
    schemas = schema.get('schemas')
    if type(schemas) is not list or len(schemas) != 1:
        raise ValueError('unsupported_schema')
    source = schemas[0]
    tables, names, rows = [], set(), {}
    def identifier(value):
        if type(value) is not str or not value or '\x00' in value or len(value.encode('utf-8')) > 63:
            raise ValueError('unsupported_schema')
        return value
    source_name = identifier(source['name'])
    for table in source['tables']:
        name = identifier(table['name'])
        if name in names or name.startswith('_agentogami_'):
            raise ValueError('unsupported_schema')
        names.add(name)
        columns, column_names = [], set()
        for column in table['columns']:
            key = identifier(column['name'])
            if key in column_names or column['type'] not in TYPES or type(column['nullable']) is not bool:
                raise ValueError('unsupported_schema')
            column_names.add(key)
            columns.append((key, TYPES[column['type']], column['nullable']))
        if not columns or not set(table['primary_keys']) <= column_names:
            raise ValueError('unsupported_schema')
        selected = [*fixture['sample_rows'].get(name, ()), *fixture['synthetic_rows'].get(name, ())]
        if len(selected) > cap:
            raise ValueError('sample_cap_exceeded')
        if any(type(row) is not dict or set(row) != column_names for row in selected):
            raise ValueError('unsupported_sample')
        for column, (key, kind, nullable) in zip(table['columns'], columns):
            for row in selected:
                what = 'null' if row[key] is None and not nullable else None if row[key] is None else _unfit(kind, row[key])
                if what is not None:
                    # the declared word and the value's kind only: a sample row can be the client's own data
                    raise ValueError(f"unsupported_sample_type: {name}.{key} is declared {column['type']} but a row holds {what}")
        rows[name] = tuple(MappingProxyType(dict(row)) for row in selected)
        tables.append((name, tuple(columns), tuple(table['primary_keys'])))
    if not (set(fixture['sample_rows']) | set(fixture['synthetic_rows'])) <= names:
        raise ValueError('unsupported_sample')
    keys = {name: primary for name, _, primary in tables}
    column_names = {name: {column[0] for column in columns} for name, columns, _ in tables}
    foreign = []
    for table in source['tables']:
        for key in table['foreign_keys']:
            if (set(key) != {'column', 'ref_schema', 'ref_table', 'ref_column'}
                    or key['ref_schema'] != source_name or key['ref_table'] not in keys
                    or key['column'] not in column_names[table['name']]
                    or keys[key['ref_table']] != (key['ref_column'],)):
                # Existing introspection omits composite constraint identity.
                # Never invent a partial/re-grouped foreign key.
                raise ValueError('unsupported_schema')
            foreign.append((table['name'], key['column'], key['ref_table'], key['ref_column']))
    return DatabaseSnapshot(source_name, tuple(tables), MappingProxyType(rows), tuple(foreign))


class WorldQueryRefused(ValueError):
    """SQL the world does not run, with why (`adapters.sql.TEST_READ_CODES`): `data_not_held` or `read_not_supported`."""
    def __init__(self, code):
        self.code = code
        super().__init__('unsupported_world_query')


# undefined_table, undefined_column, and a column the test data holds as another type than the client's (undefined_function,
# ambiguous_function, datatype_mismatch): the client's own database ran this SQL when the query was tried.
_NOT_HELD_STATES = ('42P01', '42703', '42883', '42725', '42804')

# The date and number functions a saved query may call in a test world, each by its own name and sent as written. This SQL runs on the
# platform's database, so the list is closed: built-in, only computing from their arguments (the clock, for `age` of one date), nothing
# volatile, set-returning or reading a file, a setting, the catalog or the network; tests/adapters/test_test_world_dates.py asks PostgreSQL.
WORLD_FUNCTIONS = frozenset('date date_trunc date_part to_char to_date to_timestamp age make_date'.split())
_FORMATTED = frozenset(('to_char', 'to_date', 'to_timestamp'))   # their format is a fixed text or a parameter, never text a query builds
_WORD_PLACES = frozenset((('Extract', 'this'), ('Interval', 'unit'), ('Kwarg', 'this')))   # year in extract(year FROM ...), days => 3
_SYSTEM_COLUMNS = frozenset(('xmin', 'xmax', 'cmin', 'cmax', 'ctid', 'tableoid'))


@lru_cache(maxsize=1)
def world_dialect():
    """sqlglot's PostgreSQL, which keeps each of `WORLD_FUNCTIONS` as the query wrote it: its own reading of them drops a third argument
    (the time zone of date_trunc) and rewrites formats, so the test would answer another question than the agent's."""
    from sqlglot.dialects.postgres import Postgres

    class WorldPostgres(Postgres):
        class Parser(Postgres.Parser):
            FUNCTIONS = {name: build for name, build in Postgres.Parser.FUNCTIONS.items() if name.lower() not in WORLD_FUNCTIONS}
            FUNCTION_PARSERS = {name: read for name, read in Postgres.Parser.FUNCTION_PARSERS.items()
                                if name.lower() not in WORLD_FUNCTIONS}
    return WorldPostgres


def _in_its_place(node, exp):
    """Whether a node of an allowed class that could carry more than its class says stands where it may."""
    if isinstance(node, exp.Anonymous):   # a call by name: a listed one, unquoted (a schema before it is a `Dot`, refused)
        return (type(node.this) is str and node.this.lower() in WORLD_FUNCTIONS
                and (node.this.lower() not in _FORMATTED or all(isinstance(part, (exp.Literal, exp.Placeholder))
                                                                for part in node.expressions[1:])))
    if isinstance(node, exp.Var):
        return ((type(node.parent).__name__, node.arg_key) in _WORD_PLACES and re.fullmatch('[A-Za-z]{1,20}', node.name) is not None)
    if isinstance(node, exp.Interval):
        return isinstance(node.this, exp.Literal)
    if isinstance(node, exp.Kwarg):
        return isinstance(node.parent, exp.MakeInterval)
    return not (isinstance(node, exp.Column) and node.name.lower() in _SYSTEM_COLUMNS)


def world_query(sql, *, source_schema, tables, world_schema):
    """Map relations in a supported PG SELECT AST, preserving named parameters.

    SQLGlot27.29.0 MIT: its documented parse/traverse/generate APIs are used;
    no optimizer, textual replacement or best-effort dialect translation.
    Unsupported syntax/functions fail closed, including inside CTEs/subqueries.
    """
    from sqlglot import ErrorLevel, exp, parse
    from sqlglot.optimizer.scope import traverse_scope
    allowed = frozenset(('Select With CTE Table Column Identifier Alias TableAlias From Join Where Group '
        'Having Order Ordered Limit Offset Distinct Star Subquery Paren Union Intersect Except '
        'And Or Not EQ NEQ GT GTE LT LTE Is Null Boolean Literal Placeholder Add Sub Mul Div '
        'Mod Neg Between In Case If Count Sum Avg Min Max Coalesce Lower Upper Length Abs Round '
        'Cast DataType DataTypeParam Tuple Like ILike Escape '
        'Anonymous AtTimeZone CurrentDate CurrentTimestamp Extract Interval MakeInterval Kwarg Var '
        'Nullif Greatest Least Floor Ceil Trim Filter').split())
    try:
        if type(sql) is not str or len(sql) > 65_536 or not re.fullmatch(r'quality_[0-9a-f]{32}', world_schema):
            raise ValueError
        statements = parse(sql, read=world_dialect(), error_level=ErrorLevel.RAISE)
        if len(statements) != 1 or not isinstance(statements[0], (exp.Select, exp.Union, exp.Intersect, exp.Except)):
            raise ValueError
        tree = statements[0]
        for node in tree.walk():
            if type(node).__name__ not in allowed or (
                    isinstance(node, exp.With) and node.args.get('recursive')) or not _in_its_place(node, exp):
                raise ValueError
            if isinstance(node, exp.DataType) and node.this.name not in {
                    'TEXT', 'VARCHAR', 'CHAR', 'SMALLINT', 'INT', 'BIGINT', 'DECIMAL', 'FLOAT',
                    'DOUBLE', 'BOOLEAN', 'UUID', 'DATE', 'TIME', 'TIMESTAMP', 'TIMESTAMPTZ', 'INTERVAL', 'JSON', 'JSONB'}:
                raise ValueError
        held = True   # whether every relation the SQL names is one of the world's tables
        def name(identifier):
            if not isinstance(identifier, exp.Identifier):
                raise ValueError
            return identifier.this if identifier.args.get('quoted') else identifier.this.lower()
        seen = set()
        for scope in traverse_scope(tree):
            for _, (node, source) in scope.selected_sources.items():
                if not isinstance(source, exp.Table):  # a resolved CTE/derived table
                    seen.add(id(node))
                    continue
                if (source.args.get('catalog') or name(source.this) not in tables
                        or (source.args.get('db') is not None and name(source.args['db']) != source_schema)):
                    held = False
                    continue
                source.set('db', exp.Identifier(this=world_schema, quoted=True))
                seen.add(id(source))
        if not held:
            raise WorldQueryRefused('data_not_held')
        if any(id(table) not in seen for table in tree.find_all(exp.Table)):
            raise ValueError
        for column in tree.find_all(exp.Column):
            if column.args.get('catalog'):
                raise ValueError
            if column.args.get('db') is not None:
                if name(column.args['db']) != source_schema or name(column.args.get('table')) not in tables:
                    raise ValueError
                column.set('db', exp.Identifier(this=world_schema, quoted=True))
        return tree.sql(dialect='postgres', unsupported_level=ErrorLevel.RAISE)
    except WorldQueryRefused:
        raise
    except Exception:
        raise WorldQueryRefused('read_not_supported') from None


def _resource(name):
    if type(name) is not str or not re.fullmatch(r'quality_[0-9a-f]{32}', name):
        raise ValueError('invalid_world_resource')
    return pgsql.Identifier(name).as_string()


def _identifier(name):
    return pgsql.Identifier(name).as_string()


# 04.98 snapshot bounds: the 200-row privacy cap (04.97) and a short read deadline.
_SNAPSHOT_ROWS = 200
_SNAPSHOT_TIMEOUT_MS = 5000
_SNAPSHOT_KEYS = 8
_SNAPSHOT_COLUMNS = 64


def _plain_value(value):
    """Closed mapping of PG scalars to canonical JSON; anything else is refused."""
    if value is None or type(value) in (str, bool, int):
        return value
    if type(value) is float:
        return value if math.isfinite(value) else str(value)
    if isinstance(value, (Decimal, UUID)):
        return str(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return tuple(_plain_value(item) for item in value)
    if isinstance(value, dict):
        return MappingProxyType({str(key): _plain_value(item) for key, item in value.items()})
    raise ValueError('snapshot_failed')


def _thaw(value):
    if isinstance(value, MappingProxyType):
        return {key: _thaw(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_thaw(item) for item in value]
    return value


class ScratchPostgres:
    """Trusted host engine only; each run gets an unprivileged, isolated login.

    """
    def __init__(self, engine):
        self.engine = engine
        self._passwords = {}

    @asynccontextmanager
    async def locked(self, name):
        _resource(name)
        async with self.engine.begin() as conn:
            # Existing testing/db.py DROP_LOCK_TIMEOUT=10s: bounded teardown.
            await conn.execute(text("SET LOCAL lock_timeout='10s'"))
            await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:name,0))"), {'name': name})
            yield conn

    async def _objects(self, conn, name):
        _resource(name)
        marker = 'agentogami-world:' + name
        schema = (await conn.execute(text("SELECT obj_description(oid,'pg_namespace') FROM pg_namespace "
            "WHERE nspname=:name"), {'name': name})).all()
        role = (await conn.execute(text("SELECT shobj_description(oid,'pg_authid') FROM pg_roles "
            "WHERE rolname=:name"), {'name': name})).all()
        if any(row[0] != marker for row in (*schema, *role)):
            raise ValueError('world_ownership_unverified')
        return bool(schema), bool(role)

    async def exists(self, conn, name):
        return any(await self._objects(conn, name))

    async def create(self, conn, name, snapshot):
        quoted = _resource(name)
        # Existing names are never adopted, even when a caller chooses our prefix.
        if await self.exists(conn, name):
            raise ValueError('world_already_exists')
        password = token_hex(32)
        try:
            await conn.execute(text(f"CREATE ROLE {quoted} LOGIN PASSWORD '{password}' NOSUPERUSER "
                "NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS"))
            await conn.execute(text(f"COMMENT ON ROLE {quoted} IS 'agentogami-world:{name}'"))
            await conn.execute(text(f'CREATE SCHEMA {quoted}'))
            await conn.execute(text(f"COMMENT ON SCHEMA {quoted} IS 'agentogami-world:{name}'"))
            await conn.execute(text(f'REVOKE ALL ON SCHEMA {quoted} FROM PUBLIC'))
            await conn.execute(text(f'GRANT USAGE ON SCHEMA {quoted} TO {quoted}'))
            await conn.execute(text(f'CREATE TABLE {quoted}._agentogami_effects '
                '(seq integer PRIMARY KEY, key text NOT NULL, payload jsonb NOT NULL)'))
            await conn.execute(text(f'GRANT SELECT,INSERT ON {quoted}._agentogami_effects TO {quoted}'))
            for table, columns, primary in snapshot.tables:
                definition = ','.join(_identifier(key) + ' ' + kind + ('' if nullable else ' NOT NULL')
                    for key, kind, nullable in columns)
                if primary:
                    definition += ',PRIMARY KEY (' + ','.join(_identifier(key) for key in primary) + ')'
                target = quoted + '.' + _identifier(table)
                await conn.execute(text(f'CREATE TABLE {target} ({definition})'))
                await conn.execute(text(f'GRANT SELECT,INSERT,UPDATE,DELETE ON {target} TO {quoted}'))
                keys = [key for key, _, _ in columns]
                # Bound values only. Never embed a sampled value into a statement.
                statement = text('INSERT INTO ' + target + ' (' + ','.join(_identifier(key) for key in keys)
                    + ') VALUES (' + ','.join(':v' + str(i) for i in range(len(keys))) + ')')
                for row in snapshot.rows[table]:
                    await conn.execute(statement, {'v' + str(i): Jsonb(row[key]) if columns[i][1] in {'JSON', 'JSONB'}
                        else row[key] for i, key in enumerate(keys)})
            for table, column, target, target_column in snapshot.foreign_keys:
                await conn.execute(text(f'ALTER TABLE {quoted}.{_identifier(table)} ADD FOREIGN KEY '
                    f'({_identifier(column)}) REFERENCES {quoted}.{_identifier(target)} ({_identifier(target_column)})'))
            if (await conn.execute(_WORLD_PRIVILEGES, {'role': name, 'world': name})).scalar_one() is not True:
                raise ValueError('world_privileges_widened')
            self._passwords[name] = password
        except Exception:
            self._passwords.pop(name, None)
            raise ValueError('world_provision_failed') from None

    @asynccontextmanager
    async def connection(self, name):
        _resource(name)
        if name not in self._passwords:
            raise ValueError('world_connection_unavailable')
        _, options = self.engine.url.get_dialect()().create_connect_args(self.engine.url)
        options.update(user=name, password=self._passwords[name], options='-csearch_path=pg_catalog',
            connect_timeout=10)
        if 'PGSERVICE' in os.environ or 'PGSERVICEFILE' in os.environ:
            raise ValueError('world_ambient_service_refused')
        options['passfile'] = os.devnull
        conn = await _UnpooledConnection.connect(**options)
        try:
            current = await (await conn.execute('SELECT current_user,session_user')).fetchone()
            if current != (name, name):
                raise ValueError('world_connection_identity_changed')
            # Compile our own static catalog query for psycopg's parameter
            # protocol; this never transforms a delivered customer's SQL.
            statement = str(_WORLD_PRIVILEGES.compile(dialect=pg_dialect(paramstyle='pyformat')))
            valid = await (await conn.execute(statement, {'role': name, 'world': name})).fetchone()
            if valid != (True,):
                raise ValueError('world_privileges_widened')
            yield conn
        finally:
            await conn.close()

    async def reattach(self, conn, name, *, before_commit):
        """Rotate only the exact marked login while its host retains both fences.

        The caller holds the per-world advisory lock and the current run/policy/
        workspace transaction through this COMMIT. No data or grants are rebuilt;
        the fresh secret is published only in this process after committed DDL.
        """
        quoted = _resource(name)
        self._passwords.pop(name, None)
        if await self._objects(conn, name) != (True, True):
            raise ValueError('world_reattachment_resource_unavailable')
        if (await conn.execute(_WORLD_PRIVILEGES, {'role': name, 'world': name})).scalar_one() is not True:
            raise ValueError('world_privileges_widened')
        password = token_hex(32)
        await conn.execute(text(f"ALTER ROLE {quoted} PASSWORD '{password}'"))
        if (await conn.execute(_WORLD_PRIVILEGES, {'role': name, 'world': name})).scalar_one() is not True:
            raise ValueError('world_privileges_widened')
        await before_commit()
        await conn.commit()
        self._passwords[name] = password

    async def read(self, name, query, arguments, tenant_id, *, source_schema, tables):
        """The rows of the named `query` in this world. A read that fails says why (`SqlRefused`): `parameters_refused` and
        `sql_statement_failed` as on the client's own database, else one of `TEST_READ_CODES`. Told by type and SQLSTATE, never by words."""
        try:
            mapped = replace(query, sql=world_query(query.sql, source_schema=source_schema, tables=tables, world_schema=name))
        except WorldQueryRefused as refused:
            raise SqlRefused(refused.code) from None
        try:
            statement, bound = mapped.bind(arguments, tenant_id)
        except (ValueError, TypeError):
            raise SqlRefused('parameters_refused') from None
        owner = self
        class WorldDriver(PostgresDriver):
            @asynccontextmanager
            async def _session(self, destination, credential, timeout_ms, _ssh=None):
                async with owner.connection(name) as conn:
                    await conn.execute('SET TRANSACTION READ ONLY')
                    await conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)", (str(timeout_ms),))
                    yield conn
        destination = SqlDestination('localhost', 5432, 'world', name)
        try:
            return await WorldDriver().read(destination, Secret('world-only'), mapped, statement, bound)
        except SqlRefused as refused:
            if refused.sqlstate in _NOT_HELD_STATES:
                raise SqlRefused('data_not_held') from None
            if refused.code in ('database_unavailable', 'credential_grant_missing'):   # the world's own database and login
                raise SqlRefused('read_failed') from None
            raise
        except Exception:   # noqa: BLE001 - its connection, its login, its own checks: nothing of the query or its values
            raise SqlRefused('read_failed') from None

    async def write_status(self, name, key, order_id, status, customer_id, *, lose_response=False, before_commit=None):
        """One bounded Woo destination, under the host's per-world lock.

        Rehydrate the actual 00.6 fake from its durable destination journal,
        preserving idempotent key/payload semantics. New effect plus real world
        state commit together BEFORE any simulated lost reply. This is not the
        kernel operation journal; ordinary dispatch remains its sole writer.
        """
        quoted = _resource(name)
        lost = False
        async with self.connection(name) as conn:
            rows = await (await conn.execute(f'SELECT id,customer_id,status FROM {quoted}.orders '
                'WHERE id=%s AND customer_id=%s', (order_id, customer_id))).fetchall()
            if len(rows) != 1:
                return ToolOutcome.no_effect_failure(model_result={'error': 'not_found'})
            receipt = {'order_id': order_id, 'status': status}
            if rows[0][2] == status:
                return ToolOutcome.success(receipt=receipt, model_result=receipt)
            history = await (await conn.execute(f'SELECT key,payload FROM {quoted}._agentogami_effects ORDER BY seq')).fetchall()
            destination = FakeConnector('WRITE_IDEMPOTENT')
            for prior_key, payload in history:
                await destination.send(payload, key=prior_key)
            count = len(destination.effects)
            if lose_response:
                destination.lose_next_responses()
            try:
                await destination.send({'order_id': order_id, 'customer_id': customer_id, 'status': status}, key=key)
            except ResponseLost:
                lost = True
            for effect in destination.effects[count:]:
                await conn.execute(f'INSERT INTO {quoted}._agentogami_effects (seq,key,payload) VALUES (%s,%s,%s)',
                    (effect.seq, effect.key, Jsonb(effect.payload)))
                await conn.execute(f'UPDATE {quoted}.orders SET status=%s WHERE id=%s AND customer_id=%s',
                    (status, order_id, customer_id))
            if before_commit is not None:
                await before_commit()
            await conn.commit()
        if lost:
            raise ResponseLost('scratch destination reply lost after durable effect')
        return ToolOutcome.success(receipt=receipt, model_result=receipt)

    async def snapshot(self, name, schema, table, keys, columns):
        """04.98 read-only, bounded view of rows of one approved world table.

        Identifiers must be members of the approved fixture schema (a
        validate_database result) and are quoted; key values are bound, never
        embedded. A READ ONLY transaction with a statement timeout runs one
        SELECT ... LIMIT cap+1 under the world's own unprivileged login. More
        than 200 matching rows is refused, never truncated, so a capped view can
        not hide a change. Rows are sorted by canonical JSON and frozen. The
        host owns the world lock around creation/drop; a read needs none.
        """
        quoted = _resource(name)
        known = {} if not isinstance(schema, DatabaseSnapshot) else {
            kind: {column[0] for column in cols} for kind, cols, _ in schema.tables}
        def refuse():
            raise ValueError('snapshot_request_refused')
        if type(table) is not str or table not in known:
            refuse()
        if (not isinstance(keys, dict) or not 0 < len(keys) <= _SNAPSHOT_KEYS
                or type(columns) not in (list, tuple) or not 0 < len(columns) <= _SNAPSHOT_COLUMNS
                or len(set(columns)) != len(columns)):
            refuse()
        if any(type(key) is not str or key not in known[table] for key in keys):
            refuse()
        if any(type(column) is not str or column not in known[table] for column in columns):
            refuse()
        if any(type(value) not in (str, int, bool) for value in keys.values()):
            refuse()
        columns, filters = tuple(columns), tuple(keys.items())
        statement = ('SELECT ' + ','.join(_identifier(column) for column in columns)
            + f' FROM {quoted}.{_identifier(table)} WHERE '
            + ' AND '.join(_identifier(key) + '=%s' for key, _ in filters) + f' LIMIT {_SNAPSHOT_ROWS + 1}')
        try:
            async with self.connection(name) as conn:
                await conn.execute('SET TRANSACTION READ ONLY')
                await conn.execute("SELECT pg_catalog.set_config('statement_timeout', %s, true)",
                    (str(_SNAPSHOT_TIMEOUT_MS),))
                # Deterministic timestamptz rendering, whatever the role/database default.
                await conn.execute("SELECT pg_catalog.set_config('TimeZone', 'UTC', true)")
                fetched = await (await conn.execute(statement, tuple(value for _, value in filters))).fetchall()
        except psycopg.Error:
            raise ValueError('snapshot_failed') from None
        if len(fetched) > _SNAPSHOT_ROWS:
            raise ValueError('snapshot_row_cap')
        rows = [MappingProxyType({column: _plain_value(value) for column, value in zip(columns, row)})
                for row in fetched]
        rows.sort(key=lambda row: json.dumps(_thaw(row), sort_keys=True, separators=(',', ':')))
        return MappingProxyType({'world': name, 'table': table, 'keys': MappingProxyType(dict(filters)),
            'columns': columns, 'rows': tuple(rows)})

    async def observe_status(self, name, order_id, status, customer_id):
        quoted = _resource(name)
        async with self.connection(name) as conn:
            row = await (await conn.execute(f'SELECT status FROM {quoted}.orders '
                'WHERE id=%s AND customer_id=%s', (order_id, customer_id))).fetchone()
        receipt = {'order_id': order_id, 'status': status}
        if row == (status,):
            return ToolOutcome.success(receipt=receipt, model_result=receipt)
        return ToolOutcome.uncertain(model_result={'error': 'world_write_outcome_unknown'})

    async def drop(self, conn, name):
        quoted = _resource(name)
        schema, role = await self._objects(conn, name)
        if role:
            await conn.execute(text("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=current_database() AND usename=:name AND pid<>pg_backend_pid()"), {'name': name})
        if schema:
            await conn.execute(text(f'DROP SCHEMA {quoted} CASCADE'))
        if role:
            await conn.execute(text(f'DROP ROLE {quoted}'))
        if await self.exists(conn, name):
            raise ValueError('world_cleanup_unconfirmed')
        self._passwords.pop(name, None)
