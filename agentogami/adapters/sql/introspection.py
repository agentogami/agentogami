"""04.88a / amended fixed, trusted metadata, never sample rows (except the profile of the columns a caller
lists, `profile.py`, whose values appear only when the caller says the client's mark allows them).

Counts describe the exact credential/schema/role/RLS visibility. This service
does not promise application tenant filtering inside a shared customer table.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import time

from agentogami.contracts import Principal
from . import NamedQuery, SqlHelper, SqlRefused, SqlResult, _SQL_DEADLINE, _external, safe_result
from .results import _NODES

_TIMEOUT_MS = 30_000
_PG_TABLES = """SELECT c.relname AS name FROM pg_catalog.pg_class c
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname=%(schema)s AND c.relkind IN ('r','p')
 AND (pg_catalog.has_table_privilege(current_user,c.oid,'SELECT')
 OR pg_catalog.has_any_column_privilege(current_user,c.oid,'SELECT')) ORDER BY c.relname"""
_PG_COLUMNS = """SELECT column_name AS name, data_type AS type, is_nullable AS nullable
 FROM information_schema.columns WHERE table_schema=%(schema)s AND table_name=%(table)s
 ORDER BY ordinal_position"""
_PG_PK = """SELECT a.attname AS name FROM pg_catalog.pg_index i
 JOIN pg_catalog.pg_class c ON c.oid=i.indrelid
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 CROSS JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, position)
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.attnum
 WHERE n.nspname=%(schema)s AND c.relname=%(table)s AND i.indisprimary
 AND NOT EXISTS (SELECT 1 FROM unnest(i.indkey) WITH ORDINALITY AS visible(attnum,position)
 WHERE visible.position<=i.indnkeyatts
 AND NOT pg_catalog.has_column_privilege(current_user,c.oid,visible.attnum,'SELECT'))
 AND k.position<=i.indnkeyatts ORDER BY k.position"""
_PG_FK = """SELECT a.attname AS column, rn.nspname AS ref_schema,
 rc.relname AS ref_table, ra.attname AS ref_column
 FROM pg_catalog.pg_constraint f JOIN pg_catalog.pg_class c ON c.oid=f.conrelid
 JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_catalog.pg_class rc ON rc.oid=f.confrelid
 JOIN pg_catalog.pg_namespace rn ON rn.oid=rc.relnamespace
 CROSS JOIN LATERAL unnest(f.conkey,f.confkey) WITH ORDINALITY AS k(src,dst,position)
 JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum=k.src
 JOIN pg_catalog.pg_attribute ra ON ra.attrelid=rc.oid AND ra.attnum=k.dst
 WHERE n.nspname=%(schema)s AND c.relname=%(table)s AND f.contype='f'
 AND pg_catalog.has_schema_privilege(current_user,rn.oid,'USAGE')
 AND NOT EXISTS (SELECT 1 FROM unnest(f.conkey,f.confkey) AS visible(src,dst)
 WHERE NOT pg_catalog.has_column_privilege(current_user,c.oid,visible.src,'SELECT')
 OR NOT pg_catalog.has_column_privilege(current_user,rc.oid,visible.dst,'SELECT'))
 ORDER BY f.conname,k.position"""
_MY_TABLES = """SELECT TABLE_NAME AS name FROM information_schema.TABLES
 WHERE TABLE_SCHEMA=%(schema)s AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"""
_MY_COLUMNS = """SELECT COLUMN_NAME AS name, DATA_TYPE AS type, IS_NULLABLE AS nullable
 FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=%(schema)s AND TABLE_NAME=%(table)s
 ORDER BY ORDINAL_POSITION"""
_MY_PK = """SELECT COLUMN_NAME AS name FROM information_schema.KEY_COLUMN_USAGE
 WHERE TABLE_SCHEMA=%(schema)s AND TABLE_NAME=%(table)s AND CONSTRAINT_NAME='PRIMARY'
 ORDER BY ORDINAL_POSITION"""
_MY_FK = """SELECT k.COLUMN_NAME AS `column`, k.REFERENCED_TABLE_SCHEMA AS ref_schema,
 k.REFERENCED_TABLE_NAME AS ref_table, k.REFERENCED_COLUMN_NAME AS ref_column
 FROM information_schema.KEY_COLUMN_USAGE k WHERE k.TABLE_SCHEMA=%(schema)s
 AND k.TABLE_NAME=%(table)s AND k.REFERENCED_TABLE_NAME IS NOT NULL
 AND NOT EXISTS (SELECT 1 FROM information_schema.KEY_COLUMN_USAGE needed
 LEFT JOIN information_schema.COLUMNS source ON BINARY source.TABLE_SCHEMA=BINARY needed.TABLE_SCHEMA
 AND BINARY source.TABLE_NAME=BINARY needed.TABLE_NAME AND source.COLUMN_NAME=needed.COLUMN_NAME
 LEFT JOIN information_schema.COLUMNS target ON BINARY target.TABLE_SCHEMA=BINARY needed.REFERENCED_TABLE_SCHEMA
 AND BINARY target.TABLE_NAME=BINARY needed.REFERENCED_TABLE_NAME AND target.COLUMN_NAME=needed.REFERENCED_COLUMN_NAME
 WHERE BINARY needed.CONSTRAINT_SCHEMA=BINARY k.CONSTRAINT_SCHEMA
 AND BINARY needed.TABLE_SCHEMA=BINARY k.TABLE_SCHEMA AND BINARY needed.TABLE_NAME=BINARY k.TABLE_NAME
 AND needed.CONSTRAINT_NAME=k.CONSTRAINT_NAME
 AND (source.COLUMN_NAME IS NULL OR target.COLUMN_NAME IS NULL))
 ORDER BY k.CONSTRAINT_NAME,k.ORDINAL_POSITION"""

# review 2 (3): the pg_catalog functions callable on a whole row by attribute notation (`alias.name`), read from the
# client's own catalog when a free-SQL access is proposed (adapters/sql/free.py RECORD_FUNCTIONS is the floor).
_PG_RECORD_FUNCTIONS = """SELECT DISTINCT p.proname AS name FROM pg_catalog.pg_proc p
 JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
 WHERE n.nspname='pg_catalog' AND p.pronargs>=1 AND p.pronargs-p.pronargdefaults<=1
 AND p.proargtypes[0] IN ('pg_catalog.record'::pg_catalog.regtype,'pg_catalog.anyelement'::pg_catalog.regtype,
 'pg_catalog."any"'::pg_catalog.regtype,'pg_catalog.anycompatible'::pg_catalog.regtype,
 'pg_catalog.anynonarray'::pg_catalog.regtype,'pg_catalog.anycompatiblenonarray'::pg_catalog.regtype)
 ORDER BY 1"""


@dataclass(frozen=True)
class IntrospectionResult:
    ok: bool
    error: str | None = None
    metadata: dict | None = None
    untrusted: bool = True
    profile: dict | None = None   # The listed columns' profile (profile.py), when one was asked for

    @property
    def message(self) -> str | None:
        """The plain sentence of a failed connection stage (`connection_failure`), else None."""
        from . import connection_failure
        return connection_failure(self.error)


def _requested(requested) -> bool:
    """Whether `requested` is a profile request: a non-empty mapping of names to sequences of names."""
    from collections.abc import Mapping
    return (isinstance(requested, Mapping) and bool(requested) and all(
        isinstance(key, str) and isinstance(columns, (list, tuple)) and all(isinstance(c, str) for c in columns)
        for key, columns in requested.items()))


async def _no_rows(*args):
    return False


class SqlIntrospector(SqlHelper):
    """Host-only entry point. No SQL, query name, limit or task grant is input.

    Reuse the SQL helper's exact scoped (including paired SSH) credential custody
    and supervised deadline. Its inherited row entry point has no row authority.
    """
    def __init__(self, *, binding, secrets, driver, authorize_metadata):
        super().__init__(binding=binding, secrets=secrets, driver=driver,
            authorize_metadata=authorize_metadata, authorize_rows=_no_rows)

    async def introspect(self, principal, *, profile=None, values=False):
        """The schema; with `profile` ({schema.table: [columns]}) also those columns' profile. `values` is the
        caller's reading of the client's mark (the host's), never a model's: without it the profile holds shapes only."""
        result = await self._deadline(lambda: self._introspect(principal, profile, values is True), _TIMEOUT_MS)
        if isinstance(result, SqlResult):  # the shared supervisor's timeout result
            return IntrospectionResult(False, result.error)
        return result

    async def _introspect(self, principal, requested=None, values=False):
        if not isinstance(principal, Principal) or (
                principal.client_id, principal.tenant_id, principal.subject_id) != (
                self.binding.client_id, self.binding.tenant_id, self.binding.subject_id):
            return IntrospectionResult(False, "scope_refused")
        try:
            if await _external(self.authorize_metadata, principal, self.binding, "introspect") is not True:
                return IntrospectionResult(False, "metadata_not_approved")
            destination = self.binding.destination
            postgres = destination.driver == "postgresql"
            if ((postgres and (destination.schema.startswith("pg_") or destination.schema == "information_schema"))
                    or (not postgres and (destination.schema != destination.database
                        or destination.schema.lower() in {"information_schema", "mysql", "performance_schema", "sys"}))):
                return IntrospectionResult(False, "credential_scope_unavailable")
            async with self._credential() as (credential, ssh):
                kwargs = {} if ssh is None else {"_ssh": (self.binding.ssh, ssh)}

                async def fetch(statement, bound, limit_ms=None):
                    remaining = int((_SQL_DEADLINE.get() - time.monotonic()) * 1000)
                    if limit_ms is not None:
                        remaining = min(remaining, limit_ms)
                    if remaining < 1:
                        raise SqlRefused("query_cancelled")
                    # Typed limit carrier only: statements below are private fixed
                    # templates or COUNT on catalog-derived quoted identifiers.
                    carrier = NamedQuery("fixed_metadata", "SELECT 1", {}, False, None, _NODES, remaining)
                    result = safe_result(await self.driver.read(destination, credential,
                        carrier, statement, bound, **kwargs), credential, ssh)
                    if not result.ok:
                        raise SqlRefused(result.error or "database_unavailable")
                    if result.capped:
                        raise SqlRefused("result_bounds_exceeded")
                    return result.rows

                
                # introspect_database(L309-337), with changes: catalog -> quote -> columns/count/
                # keys -> fixed shape. PG/MySQL catalogs replace SQLite PRAGMAs;
                # never copy defaults, comments, definitions or row values.
                templates = ((_PG_TABLES, _PG_COLUMNS, _PG_PK, _PG_FK) if postgres else
                             (_MY_TABLES, _MY_COLUMNS, _MY_PK, _MY_FK))
                tables = []
                for item in await fetch(templates[0], {"schema": destination.schema}):
                    name = item["name"]
                    if type(name) is not str or not name or "\x00" in name:
                        raise SqlRefused("result_type_refused")
                    bound = {"schema": destination.schema, "table": name}
                    columns = await fetch(templates[1], bound)
                    if not columns or any(c["nullable"] not in ("YES", "NO") for c in columns):
                        raise SqlRefused("credential_scope_unavailable")
                    # Visibility guards omit an entire composite key, preserving
                    # its identity and order rather than inventing a partial key.
                    primary_keys = await fetch(templates[2], bound)
                    foreign_keys = await fetch(templates[3], bound)
                    # Catalog names are still hostile input. SQL standard doubled
                    # delimiters (MySQL ANSI_QUOTES is set by the native driver).
                    quote = lambda value: '"' + value.replace('"', '""') + '"'
                    count = await fetch("SELECT COUNT(*) AS row_count FROM " +
                        quote(destination.schema) + "." + quote(name), None)
                    if len(count) != 1 or type(count[0]["row_count"]) is not int or count[0]["row_count"] < 0:
                        raise SqlRefused("result_type_refused")
                    tables.append({"name": name, "columns": [{"name": c["name"], "type": c["type"],
                        "nullable": c["nullable"] == "YES"} for c in columns],
                        "primary_keys": [key["name"] for key in primary_keys],
                        "foreign_keys": [{key: fk[key] for key in
                            ("column", "ref_schema", "ref_table", "ref_column")} for fk in foreign_keys],
                        "row_count": count[0]["row_count"]})
                    # Bound aggregate growth as well as individual native results.
                    safe_result(SqlResult(True, rows=tuple(tables)), credential, ssh)
                metadata = {"engine": destination.driver,
                    "schemas": [{"name": destination.schema, "tables": tables}]}
                if postgres and getattr(self.driver, "strict_grants", False) is True:
                    # Only a free-SQL proposal's read (its strict driver) lists them; the brain's own read is as before
                    names = [item["name"] for item in await fetch(_PG_RECORD_FUNCTIONS, None)]
                    if any(type(name) is not str for name in names):
                        raise SqlRefused("result_type_refused")
                    metadata["record_functions"] = names
                safe = safe_result(SqlResult(True, rows=(metadata,)), credential, ssh)
                found = None
                if _requested(requested):
                    from .profile import profile
                    try:
                        found = await profile(lambda statement, limit: fetch(statement, None, limit), destination.schema,
                            tables, requested, postgres=postgres, values=values, deadline=_SQL_DEADLINE.get())
                        # its own bound and credential check: the schema's budget is not shared with it
                        found = json.loads(json.dumps(safe_result(SqlResult(True, rows=(found,)), credential, ssh).rows[0]))
                    except Exception:   # noqa: BLE001 - the profile never fails the schema read
                        found = {"untrusted": True, "values": False, "error": "not profiled"}
                return IntrospectionResult(True, metadata=json.loads(json.dumps(safe.rows[0])), profile=found)
        except SqlRefused as error:
            return IntrospectionResult(False, SqlResult(False, error.code).error)
        except Exception:
            return IntrospectionResult(False, "database_unavailable")
