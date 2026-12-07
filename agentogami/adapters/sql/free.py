"""Governed free SQL (amending (5)): SELECTs a delivered INTERNAL agent writes at answer time.

Every guard of this slice that reads the SQL is in this file, so it can be reviewed in one place. What it adds to the SQL kit's
existing guards (a fresh READ ONLY transaction, `search_path=pg_catalog`, the statement timeout, the row cap fetched as cap+1, the
result bounds and the write-proof probe, all in `postgres.py` and `results.py`, unchanged):

* `FreeSqlAccess`: the client-approved allow-list of `schema.table` -> columns, with the row cap and timeout. It is data inside a
  kept-query declaration (`kept.py`), so it is hashed into the tool version, shown on the build card and approved there; a
  changed list is another hash and needs a new approval. The host builds it from the introspected schema (never from the
  model's words alone): `brain_named_queries.free_access_of`.
* `FreeQuery`: one statement the model wrote, checked BEFORE any credential is read or any byte reaches the database:
  1. the SQL kit's shape check (`sql_shape_problem`: no comment, `;`, `$`, backslash, NUL, unbalanced quote or bracket);
  2. values only as named bind parameters (`%(name)s`, declared exactly; every string value is a bind);
  3. sqlglot (pinned 27.29.0, MIT) parses the text alone and the WHOLE wrapped statement
     `SELECT * FROM (<sql>) AS __agentogami_rows LIMIT %(__row_cap)s`; the wrapper must parse to exactly that shape with the
     model's tree inside it, so no bracket can escape the wrapper;
  4. the tree is exactly one SELECT or UNION, every node is of an ALLOWED class (`ALLOWED_NODES`, `ALLOWED_FUNCTIONS`: an
     allow-list, never a deny-list), every identifier is unquoted lower case, every table is an approved `schema.table`
     (or a WITH name defined before it), no system catalog, every column resolves to an approved column of its table, and
     no star but `count(*)`. a table written without its schema whose name is exactly one approved table's is that
     table: the tree is given its schema, so the SQL generated from it names `schema.table`.

The database runs only the SQL generated from the checked tree, which is parsed and checked again in full (`check`, review 1
(1)). Refusals raise `SqlRefused(<code>)`; every code is in `REFUSALS` with the sentence the model is shown; the two
commonest also carry `hint`, the corrected form of the caller's own statement (`refusal_hint`).
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import ClassVar, Mapping

from . import _BIND, _NAME, SqlRefused, sql_shape_problem

# Limits (docs/REFERENCE-PARAMETERS.md). The row cap and timeout reuse ExplorationQuery's trusted ceilings (04.88).
FREE_ROW_CAP = 100
FREE_TIMEOUT_MS = 30_000
MAX_SQL_CHARS = 8_000
MAX_PARAMETERS = 16
MAX_PARAMETER_CHARS = 1_000
MAX_TABLES = 30
MAX_TABLE_COLUMNS = 60
MAX_COLUMNS = 300
MAX_CHAR_LENGTH = 1_000        # review 1 (3): char(n) / varchar(n) a cast may ask for
MAX_NUMERIC_PRECISION = 100    # review 1 (3): numeric(p, s) a cast may ask for
RESULT_BYTES = 1_000_000       # = results._CHARS: the rows' text the server may send, counted by the server itself
MAX_STRING_INPUTS = 16         # review 2 (1): concat and || inputs in one statement
MAX_DECLARED_WIDTH = 4_000     # review 2 (1): char(n) and varchar(n) widths summed over one statement
MAX_NUMBER_CHARS = 30          # review 3: a numeric literal's characters
MAX_EXPONENT = 100             # review 3: a numeric literal's exponent, either sign
MAX_ROUND_SCALE = 100          # review 3: round(x, n) takes an integer literal n from 0 to this

# The stable named reasons, and the sentence the model reads with each (free_read adds it as `message`).
REFUSALS = MappingProxyType({
    'sql_too_long': f'The SQL is longer than {MAX_SQL_CHARS} characters.',
    # review 1 (1): the server ran the SELECT and rejected it; `sqlstate` is its standard PostgreSQL error code
    'sql_statement_failed': 'The database rejected this SELECT (its PostgreSQL error code is in sqlstate): fix the SQL and try again.',
    'credential_grant_missing': ('The stored login lacks SELECT on a table or column of the approved list: the SQL is not at '
                                 'fault; the client grants that login SELECT on it.'),
    'sql_multiple_statements': 'Send one statement only: no semicolon.',
    'sql_bracket_escape': 'A bracket closes outside the statement it opened; the platform wraps your SELECT as a subquery.',
    'sql_shape_refused': 'No comments, no $ or backslash, and every quote and bracket must close.',
    'sql_unparsable': 'The platform could not read the SQL as one PostgreSQL SELECT.',
    'sql_not_a_select': 'Only one SELECT (or a UNION of SELECTs, optionally with WITH) is allowed.',
    'sql_write_refused': 'The agent only reads: no INSERT, UPDATE, DELETE, DDL, locks or SELECT INTO.',
    'sql_mutating_cte': 'A WITH part may only SELECT; it can never change data.',
    'sql_construct_not_allowed': 'That SQL construct is not on the allowed list (window functions, LATERAL, VALUES, arrays, '
                                 'NATURAL or USING joins, renamed alias columns, nested or recursive WITH are not).',
    'sql_function_not_allowed': 'That function is not on the allowed list.',
    'sql_type_not_allowed': 'Cast only to text, varchar, char, integer, smallint, bigint, numeric, real, double precision, '
                            'boolean, date, timestamp, timestamptz or interval.',
    'sql_value_not_bound': 'Put each value in parameters and write %(name)s in the SQL: no quoted text in the SQL '
                           '(only an interval amount or a to_char format may be quoted).',
    'parameters_refused': 'Every %(name)s in the SQL must be in parameters, and each parameter used: a short text, a whole '
                          'number, a finite number or true/false.',
    'sql_quoted_identifier': 'Write names without double quotes.',
    'sql_identifier_case': 'Write every table, column and alias name in lower case, as the approved list does.',
    'sql_system_catalog': 'The system catalogs (pg_catalog, information_schema) are not readable.',
    'sql_not_schema_qualified': 'Name every table with its schema, as the approved list does (for example public.orders).',
    'sql_table_not_approved': 'That table is not on the list the client approved.',
    'sql_column_not_approved': 'That column is not on the list the client approved for its table.',
    'sql_star_refused': 'Name the columns you need: * is allowed only in count(*).',
    'sql_shadowed_name': 'A WITH name or alias may not reuse the name of an approved table or of another WITH part or alias.',
    'sql_unqualified_column': 'Prefix each column with its table or alias (o.total) when more than one table is read, and '
                              'always inside a subquery.',
    'sql_unknown_name': 'A table or alias prefix of a column is not one this SELECT reads.',
    'sql_dropped_by_parser': 'Part of the SQL would not reach the database as written (an argument or clause the platform '
                             'cannot check); write it more simply.',
    'sql_date_trunc_time_zone': 'date_trunc takes exactly two arguments here: a quoted unit and a timestamp (no time zone).',
    'sql_date_unit_not_allowed': "A date unit is a quoted word such as 'month' in date_trunc, or a field such as year in "
                                 'extract(year FROM ...); never a column.',
    'sql_reserved_name': 'Names starting with two underscores are reserved for the platform.',
    'sql_number_too_large': f'A number is at most {MAX_NUMBER_CHARS} characters with an exponent of at most '
                            f'{MAX_EXPONENT}, and round takes a whole number of places from 0 to {MAX_ROUND_SCALE}.',
    'sql_string_building_limit': f'Build text (concat, ||) only from the approved tables\' own columns and the parameters, '
                                 f'at most {MAX_STRING_INPUTS} parts in one statement, never from a WITH part or a '
                                 f'subquery; char and varchar widths add up to at most {MAX_DECLARED_WIDTH}.',
})

# The node classes a statement may hold (sqlglot class names, compared by exact type). Structure and operators: ---------------
ALLOWED_NODES = frozenset((
    'Select Union With CTE From Join Where Group Having Order Ordered Limit Offset Distinct Subquery TableAlias Table Column '
    'Identifier Alias Literal Null Boolean Placeholder Star Paren Tuple Interval Var DataType DataTypeParam Cast '
    'EQ NEQ GT GTE LT LTE NullSafeEQ NullSafeNEQ And Or Not Is In Between Like ILike Exists Add Sub Mul Div Neg DPipe '
    'Case If').split())
# ... and the functions (sqlglot classes; the SQL names that reach each are pinned in tests/adapters/test_sql_free.py). Chosen
# as the smallest set that answers the uc08 kit's questions (aggregates, dates, rounding, text case, null handling): built-in,
# no SQL text run, no file, network, session, lock, sleep or catalog access, nothing set-returning.
ALLOWED_FUNCTIONS = frozenset((
    'Count Sum Avg Min Max Coalesce Nullif Greatest Least Round Abs Floor Ceil Lower Upper Length Trim Concat Substring '
    'TimestampTrunc Extract CurrentDate CurrentTimestamp TimeToStr').split())
ALLOWED_TYPES = frozenset(('TEXT VARCHAR CHAR INT SMALLINT BIGINT DECIMAL FLOAT DOUBLE BOOLEAN DATE TIMESTAMP TIMESTAMPTZ '
                           'INTERVAL').split())
# A quoted string may only be an interval amount (`interval '30 days'`) or a to_char format; any other value is a bind.
_STRING_PLACES = frozenset((('Interval', 'this'), ('TimeToStr', 'format')))
# A bare word sqlglot keeps as a Var: the unit of an EXTRACT, a date_trunc or an interval.
_VAR_PLACES = frozenset((('Extract', 'this'), ('TimestampTrunc', 'unit'), ('Interval', 'unit')))
# Unquoted words PostgreSQL reads as values, not columns (sqlglot reads some as columns).
_KEYWORD_VALUES = frozenset(('user current_user session_user system_user current_role current_catalog current_schema '
                             'current_time current_date current_timestamp localtime localtimestamp').split())
# review 1 (1): the SQL function names the text may call (a second, independent guard over the tokens: a name sqlglot maps to
# an allowed class, such as div, ifnull, nvl or iif, is not one of them). current_date and current_timestamp take no brackets.
ALLOWED_FUNCTION_NAMES = frozenset(('count sum avg min max coalesce nullif greatest least round abs floor ceil ceiling lower '
                                    'upper length char_length trim concat substring date_trunc extract now to_char cast').split())
# review 1 (2): the units a date_trunc literal, an extract field or an interval may name.
DATE_UNITS = frozenset(('microsecond microseconds millisecond milliseconds second seconds minute minutes hour hours day days '
                        'week weeks month months quarter year years decade century millennium dow doy isodow isoyear '
                        'epoch').split())
# review 1 (5): pg_catalog functions callable on a whole row by attribute notation (`alias.name` is `name(alias)` when the
# table has no such column): an approved column of that name, dropped later, would return the whole row. Pinned from
# PostgreSQL 16.10 (single argument of type record, anyelement, "any", anycompatible, anynonarray or
# anycompatiblenonarray); tests/adapters/test_sql_free_native.py checks the live catalog holds no other.
RECORD_FUNCTIONS = frozenset((
    'any_out any_value anycompatible_out anycompatiblenonarray_out anyelement_out anynonarray_out array_agg concat count '
    'cume_dist dense_rank first_value hash_record json_agg json_agg_strict json_build_array json_build_object jsonb_agg '
    'jsonb_agg_strict jsonb_build_array jsonb_build_object lag last_value lead mode num_nonnulls num_nulls percent_rank '
    'pg_collation_for pg_column_compression pg_column_size pg_typeof quote_literal quote_nullable rank record_out '
    'record_send row_to_json to_json to_jsonb').split())
_IDENT = re.compile(r'[a-z_][a-z0-9_]{0,62}')
_SYSTEM_SCHEMAS = ('pg_catalog', 'information_schema')
_WRAPPER = '__agentogami_rows'
_WRITES = frozenset(('Insert Update Delete Merge Create Drop Alter TruncateTable Command Copy Into Lock Grant Revoke Set '
                     'Transaction Commit Rollback Use Pragma Describe').split())


def _system(name: str) -> bool:
    return name in _SYSTEM_SCHEMAS or name.startswith('pg_')


@dataclass(frozen=True)
class FreeSqlAccess:
    """The client-approved allow-list one free-SQL tool reads under, never constructed from model input alone.

    `tables` maps `schema.table` to the approved columns, all unquoted lower-case identifiers. It has no tenant filter: it is
    offered only on a database the client marked as theirs alone, and only to an internal agent."""
    name: str
    tables: Mapping[str, tuple[str, ...]]
    row_cap: int = FREE_ROW_CAP
    timeout_ms: int = FREE_TIMEOUT_MS
    # review 1 (2): the client approved, on this access's card, that the self-test reads the database too (the card's sentence
    # is shown from this field). It is part of the declaration and its content hash; an access without it never reads in a self-test.
    self_test: bool = False
    # Read by the kept-query paths written for NamedQuery (the manifest's dedicated re-read, Go live, the visitor binding)
    tenant_scoped: ClassVar[bool] = False
    tenant_column: ClassVar[None] = None
    visitor: ClassVar[None] = None
    parameters: ClassVar[Mapping] = MappingProxyType({})

    def __post_init__(self):
        if not isinstance(self.name, str) or not _NAME.fullmatch(self.name) or self.name.startswith('__'):
            raise ValueError('the tool name is letters, digits and underscores, starting with a letter')
        if not isinstance(self.tables, Mapping) or not 1 <= len(self.tables) <= MAX_TABLES:
            raise ValueError(f'the access lists between 1 and {MAX_TABLES} tables')
        frozen, total = {}, 0
        for key, columns in self.tables.items():
            schema, _, table = key.partition('.') if isinstance(key, str) else ('', '', '')
            if not (_IDENT.fullmatch(schema) and _IDENT.fullmatch(table)) or _system(schema):
                raise ValueError(f'{key!r} is not a lower-case schema.table outside the system catalogs')
            if (not isinstance(columns, (list, tuple)) or not 1 <= len(columns) <= MAX_TABLE_COLUMNS
                    or len(set(columns)) != len(columns)
                    or not all(isinstance(column, str) and _IDENT.fullmatch(column) for column in columns)):
                raise ValueError(f'{key}: between 1 and {MAX_TABLE_COLUMNS} distinct lower-case column names')
            unsafe = sorted(set(columns) & RECORD_FUNCTIONS)
            if unsafe:
                raise ValueError(f'{key}: a column named {unsafe[0]} cannot be approved for free SQL (it is also a function '
                                 'that returns a whole row); read it through a fixed query')
            frozen[key] = tuple(columns)
            total += len(columns)
        if total > MAX_COLUMNS:
            raise ValueError(f'the access lists more than {MAX_COLUMNS} columns')
        if type(self.self_test) is not bool:
            raise ValueError('self_test is true or false')
        for label, value, ceiling in (('row_cap', self.row_cap, FREE_ROW_CAP), ('timeout_ms', self.timeout_ms, FREE_TIMEOUT_MS)):
            if type(value) is not int or not 1 <= value <= ceiling:
                raise ValueError(f'{label} must be a whole number from 1 to {ceiling}')
        object.__setattr__(self, 'tables', MappingProxyType(dict(sorted(frozen.items()))))

    def bind(self, arguments: Mapping[str, object], tenant_id: str):
        """(statement, values) for one model call `{'sql': ..., 'parameters': {...}}`, or SqlRefused naming the reason. Same
        signature as NamedQuery.bind, so the SQL kit's helper and driver run it unchanged; there is no tenant predicate."""
        if not isinstance(arguments, Mapping) or set(arguments) - {'sql', 'parameters'} or 'sql' not in arguments:
            raise SqlRefused('parameters_refused')
        return FreeQuery(self, arguments['sql'], arguments.get('parameters') or {}).bind()


def refused_column(access, arguments) -> str | None:
    """The `schema.table.column` a call refused with `sql_column_not_approved` named, read again by this checker from the
    call's own arguments (pure: nothing is sent anywhere), or None for any other outcome."""
    try:
        access.bind(arguments, '')
    except SqlRefused as error:
        return error.column
    except Exception:   # noqa: BLE001 - not this checker's refusal: nothing to name
        return None
    return None


def refusal_hint(access, arguments) -> str | None:
    """The one-sentence correction a call refused with `sql_value_not_bound` or `sql_not_schema_qualified` carries, read
    again by this checker from the call's own arguments (pure, like `refused_column`), or None for any other outcome."""
    try:
        access.bind(arguments, '')
    except SqlRefused as error:
        return error.hint
    except Exception:   # noqa: BLE001 - not this checker's refusal: nothing to say
        return None
    return None


def _listed(items, joiner='and'):
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} {joiner} {items[-1]}"


# The operators whose other side names the column a value is compared with (the parameter is named after it)
_COMPARED = frozenset('EQ NEQ GT GTE LT LTE NullSafeEQ NullSafeNEQ Like ILike In Between'.split())


def _bind_hint(tree, parameters):
    """Each quoted value the checker refuses (`sql_value_not_bound`), in reading order, with the parameter that takes
    it: named after the column it is compared with, else `value`, never a name the call already uses. None when the moved
    values would not pass as parameters (too many, too long, a NUL)."""
    from sqlglot import exp
    taken = set(parameters) if isinstance(parameters, Mapping) else set()
    places, values = [], []
    for node in tree.walk(bfs=False):
        parent = node.parent
        if (type(node) is not exp.Literal or not node.is_string
                or (type(parent).__name__ if parent is not None else None, node.arg_key) in _STRING_PLACES):
            continue
        value = node.this
        if not isinstance(value, str) or len(value) > MAX_PARAMETER_CHARS or '\x00' in value:
            return None
        other = parent.args.get('expression') if node.arg_key == 'this' else parent.this
        base = (other.name if type(parent).__name__ in _COMPARED and type(other) is exp.Column
                and _NAME.fullmatch(other.name) and not other.name.startswith('__') else 'value')
        name, number = base, 1
        while name in taken:
            number += 1
            name = f'{base}_{number}'
        taken.add(name)
        places.append(f'%({name})s in place of {node.sql(dialect="postgres")}')
        values.append(f'"{name}": {json.dumps(value, ensure_ascii=False)}')
    if not places or len(taken) > MAX_PARAMETERS:
        return None
    return f"Write {_listed(places)} in the SQL and add {', '.join(values)} to parameters."


@dataclass(frozen=True)
class FreeQuery:
    """One checked statement of a free-SQL tool. Construction refuses (SqlRefused) unless every rule holds."""
    access: FreeSqlAccess
    sql: str
    parameters: Mapping[str, object]

    def __post_init__(self):
        object.__setattr__(self, 'generated', check(self.access, self.sql, self.parameters))
        object.__setattr__(self, 'parameters', MappingProxyType(dict(self.parameters)))

    @property
    def row_cap(self):
        return self.access.row_cap

    @property
    def timeout_ms(self):
        return self.access.timeout_ms

    def bind(self):
        """The statement the database runs: the SQL GENERATED from the checked tree (never the model's text), inside the
        row-capped wrapper, inside the byte bound (`bounded`)."""
        # Ported from hermes-agent@0a374d167 optional-skills/mcp/fastmcp/templates/database_server.py:query, with changes: the
        # same wrapper ExplorationQuery.bind uses (exact named binds, cap+1 detection), checked whole by `check` first.
        return bounded(self.generated), {**self.parameters, '__row_cap': self.access.row_cap + 1,
                                         '__byte_budget': RESULT_BYTES}


def wrapped(sql: str) -> str:
    return f'SELECT * FROM ({sql}) AS {_WRAPPER} LIMIT %(__row_cap)s'


# The columns `bounded` adds; the driver reads and removes them (postgres.py `_bounded_rows`).
BOUND_COLUMNS = ('__agentogami_count', '__agentogami_bytes', '__agentogami_n')


def bounded(generated: str) -> str:
    """Review 1 (3): the byte budget is the server's. Review 2 (1): every name here is a reserved `__agentogami_` one, never a
    short alias, so no output column of the model's (which cannot start with two underscores) can stand for the row. The page (at most row_cap + 1 rows, materialised once) is measured as
    text by the server; the outer join sends its rows only when the whole page is within the budget, and otherwise one row
    of counts with no data, so no result over the budget ever reaches this process. Row order is the page's (`__agentogami_n`)."""
    return ('WITH __agentogami_page AS MATERIALIZED (SELECT row_number() OVER () AS __agentogami_n, __agentogami_rows.* FROM ('
            f'{wrapped(generated)}) AS __agentogami_rows), '
            '__agentogami_size AS (SELECT count(*) AS __agentogami_count, '
            'coalesce(sum(octet_length(CAST(__agentogami_page AS text))), 0) AS __agentogami_bytes FROM __agentogami_page) '
            'SELECT __agentogami_size.__agentogami_count, __agentogami_size.__agentogami_bytes, __agentogami_page.* FROM __agentogami_size '
            'LEFT JOIN __agentogami_page ON __agentogami_size.__agentogami_bytes <= %(__byte_budget)s '
            'ORDER BY __agentogami_page.__agentogami_n')


def check(access: FreeSqlAccess, sql: object, parameters: object) -> None:
    """Refuse (SqlRefused with a REFUSALS code) unless `sql` with `parameters` is one allowed read of `access`."""
    if not isinstance(access, FreeSqlAccess):
        raise SqlRefused('sql_table_not_approved')
    if not isinstance(sql, str) or not sql.strip():
        raise SqlRefused('sql_unparsable')
    if len(sql) > MAX_SQL_CHARS:
        raise SqlRefused('sql_too_long')
    problem = sql_shape_problem(sql)
    if problem is not None:
        raise SqlRefused('sql_multiple_statements' if "';'" in problem else
                         'sql_bracket_escape' if 'never opened' in problem else 'sql_shape_refused')
    _check_parameters(sql, parameters)
    tree = _parse_one(sql)
    _check_wrapper(sql, tree)
    try:
        _check_nodes(tree)
    except SqlRefused as error:
        if error.code != 'sql_value_not_bound':
            raise
        raise SqlRefused(error.code, hint=_bind_hint(tree, parameters)) from None
    _check_names(access, tree)   # Gives an unqualified approved table its schema (the generated SQL names it)
    # Review 1 (1): the database runs what was checked. Every name, number, string and bind of the model's text must still be
    # in the SQL generated from the tree (sqlglot dropped date_trunc's third argument once, and the database ran it); the
    # called function names are an allow-list of their own. The generated SQL is a fixpoint of sqlglot (it generates itself
    # again) and is checked again in full, as the statement it is: sqlglot may add what the model did not write (a CAST
    # around a division under round), and that addition passes the same rules.
    generated = tree.sql(dialect='postgres')
    _check_tokens(sql, generated)
    if sql_shape_problem(generated) is not None:
        raise SqlRefused('sql_dropped_by_parser')
    sent = _parse_one(generated)
    if sent.sql(dialect='postgres') != generated:
        raise SqlRefused('sql_dropped_by_parser')
    _check_nodes(sent)
    _check_names(access, sent)
    _check_wrapper(generated, sent)
    return generated


def _check_tokens(sql, generated):
    from collections import Counter
    from sqlglot import tokenize
    from sqlglot.tokens import TokenType
    kept_types = (TokenType.VAR, TokenType.IDENTIFIER, TokenType.NUMBER, TokenType.STRING, TokenType.PLACEHOLDER,
                  TokenType.PARAMETER)

    def values(text, *, model):
        try:
            tokens = tokenize(text, read='postgres')
        except Exception:   # noqa: BLE001 - what cannot be tokenised is refused
            raise SqlRefused('sql_unparsable') from None
        found = Counter()
        for index, token in enumerate(tokens):
            after = tokens[index + 1] if index + 1 < len(tokens) else None
            if model and after is not None and after.token_type is TokenType.L_PAREN:
                _check_keyword_call(token, tokens, index)
            if token.token_type is TokenType.VAR and after is not None and after.token_type is TokenType.L_PAREN:
                if model:
                    _check_call(token.text.lower(), tokens, index)
                continue                     # a function's name: the allow-list above, never compared (now -> CURRENT_TIMESTAMP)
            if token.token_type in kept_types:
                found[token.text.lower()] += 1
        return found
    if values(sql, model=True) - values(generated, model=False):
        raise SqlRefused('sql_dropped_by_parser')


# review 2 (3): what may end an operand, so that `x LIKE (...)` is the operator and `like(...)` is the call form
_OPERAND_ENDS = frozenset(('VAR', 'IDENTIFIER', 'NUMBER', 'STRING', 'R_PAREN', 'PLACEHOLDER', 'PARAMETER', 'STAR', 'NULL',
                           'TRUE', 'FALSE'))


def _check_keyword_call(token, tokens, index):
    """The call forms sqlglot reads as operators: `like(a, b)` and `ilike(a, b)` (it swaps the two), and `exists(x)` over
    anything but a subquery. Refused by their name token."""
    kind = token.token_type.name
    if kind in ('LIKE', 'ILIKE'):
        before = index - 1
        if before >= 0 and tokens[before].token_type.name == 'NOT':
            before -= 1
        if before < 0 or tokens[before].token_type.name not in _OPERAND_ENDS:
            raise SqlRefused('sql_function_not_allowed')
    elif kind == 'EXISTS':
        inside = tokens[index + 2] if index + 2 < len(tokens) else None
        if inside is None or inside.token_type.name not in ('SELECT', 'WITH'):
            raise SqlRefused('sql_function_not_allowed')


def _check_call(name, tokens, index):
    """One function call of the model's text: its name is allowed; date_trunc is a quoted unit and one more argument;
    extract names a unit."""
    from sqlglot.tokens import TokenType
    if name not in ALLOWED_FUNCTION_NAMES:
        raise SqlRefused('sql_function_not_allowed')
    first = tokens[index + 2] if index + 2 < len(tokens) else None
    if name == 'extract' and (first is None or first.text.lower() not in DATE_UNITS):
        raise SqlRefused('sql_date_unit_not_allowed')
    if name != 'date_trunc':
        return
    if first is None or first.token_type is not TokenType.STRING or first.text.lower() not in DATE_UNITS:
        raise SqlRefused('sql_date_unit_not_allowed')
    depth, commas = 0, 0
    for token in tokens[index + 1:]:
        if token.token_type is TokenType.L_PAREN:
            depth += 1
        elif token.token_type is TokenType.R_PAREN:
            depth -= 1
            if depth == 0:
                break
        elif token.token_type is TokenType.COMMA and depth == 1:
            commas += 1
    if commas != 1:
        raise SqlRefused('sql_date_trunc_time_zone')


def _check_parameters(sql, parameters):
    if not isinstance(parameters, Mapping) or len(parameters) > MAX_PARAMETERS:
        raise SqlRefused('parameters_refused')
    for name, value in parameters.items():
        if (not isinstance(name, str) or not _NAME.fullmatch(name) or name.startswith('__')
                or type(value) not in (str, int, float, bool) or (type(value) is float and not math.isfinite(value))
                or (type(value) is str and (len(value) > MAX_PARAMETER_CHARS or '\x00' in value))):
            raise SqlRefused('parameters_refused')
    if '%' in _BIND.sub('', sql) or set(_BIND.findall(sql)) != set(parameters):
        raise SqlRefused('parameters_refused')


def _parse(text):
    from sqlglot import ErrorLevel, parse
    try:
        return parse(text, read='postgres', error_level=ErrorLevel.RAISE)
    except Exception:   # noqa: BLE001 - ParseError, TokenError, RecursionError: what cannot be read is refused
        raise SqlRefused('sql_unparsable') from None


def _parse_one(sql):
    from sqlglot import exp
    statements = [statement for statement in _parse(sql) if statement is not None]
    if len(statements) != 1:
        raise SqlRefused('sql_multiple_statements')
    tree = statements[0]
    for node in tree.walk():
        if type(node).__name__ in _WRITES:
            inside_cte = any(isinstance(parent, exp.CTE) for parent in _parents(node))
            raise SqlRefused('sql_mutating_cte' if inside_cte else 'sql_write_refused')
    if type(tree) not in (exp.Select, exp.Union):
        raise SqlRefused('sql_not_a_select')
    return tree


def _check_wrapper(sql, tree):
    """The whole statement the database receives parses to the wrapper with exactly the model's tree inside: a bracket that
    closes the subquery early (`) x UNION ...`) changes that shape and is refused."""
    from sqlglot import exp
    whole = _parse(wrapped(sql))
    outer = whole[0] if len(whole) == 1 else None
    source = outer.args.get('from') if isinstance(outer, exp.Select) else None
    inner = source.this if isinstance(source, exp.From) else None
    limit = outer.args.get('limit') if isinstance(outer, exp.Select) else None
    expected = {'expressions', 'from', 'limit'}
    if (not isinstance(outer, exp.Select) or {key for key, value in outer.args.items() if value} != expected
            or len(outer.expressions) != 1 or type(outer.expressions[0]) is not exp.Star
            or type(inner) is not exp.Subquery or inner.alias != _WRAPPER
            or {key for key, value in inner.args.items() if value} != {'this', 'alias'}
            or not isinstance(limit, exp.Limit) or type(limit.expression) is not exp.Placeholder
            or not isinstance(limit.expression.this, exp.Identifier) or limit.expression.this.name != '__row_cap'
            # never `!=` between two sqlglot nodes: sqlglot overloads it to build a NEQ node, which is always truthy
            or not inner.this == tree):
        raise SqlRefused('sql_bracket_escape')


_EXPONENT = re.compile(r'[eE]([+-]?\d+)$')


def _number_bounded(text):
    found = _EXPONENT.search(text)
    return len(text) <= MAX_NUMBER_CHARS and (found is None or abs(int(found.group(1))) <= MAX_EXPONENT)


def _round_scale_bounded(scale):
    from sqlglot import exp
    return (type(scale) is exp.Literal and not scale.is_string and scale.name.isdigit()
            and int(scale.name) <= MAX_ROUND_SCALE)


def _type_parameters_bounded(node):
    """Review 1 (3): `char(10485760)` blew one value up to 10 MB. Parameters are plain numbers: at most MAX_CHAR_LENGTH
    for char and varchar, precision at most MAX_NUMERIC_PRECISION and a scale within it for numeric, none elsewhere."""
    from sqlglot import exp
    values = []
    for parameter in node.expressions:
        literal = parameter.this if isinstance(parameter, exp.DataTypeParam) else None
        if not isinstance(literal, exp.Literal) or literal.is_string or not literal.name.isdigit():
            return False
        values.append(int(literal.name))
    kind = node.this.name
    if not values:
        return True
    if kind in ('CHAR', 'VARCHAR'):
        return len(values) == 1 and 1 <= values[0] <= MAX_CHAR_LENGTH
    if kind == 'DECIMAL':
        return len(values) <= 2 and 1 <= values[0] <= MAX_NUMERIC_PRECISION and (len(values) == 1 or values[1] <= values[0])
    return False


def _parents(node):
    parent = node.parent
    while parent is not None:
        yield parent
        parent = parent.parent


def _check_nodes(tree):
    """Every node is of an allowed class and in an allowed place; every identifier unquoted lower case."""
    from sqlglot import exp
    for node in tree.walk():
        kind, parent = type(node).__name__, node.parent
        place = (type(parent).__name__ if parent is not None else None, node.arg_key)
        if kind == 'Dot' and isinstance(node.this, exp.Identifier) and _system(node.this.name.lower()):
            raise SqlRefused('sql_system_catalog')          # pg_catalog.pg_sleep(...), information_schema.x(...)
        if kind not in ALLOWED_NODES and kind not in ALLOWED_FUNCTIONS:
            raise SqlRefused('sql_function_not_allowed' if isinstance(node, exp.Func) else 'sql_construct_not_allowed')
        if kind == 'Identifier':
            if node.args.get('quoted'):
                raise SqlRefused('sql_quoted_identifier')
            if not isinstance(parent, exp.Placeholder) and not _IDENT.fullmatch(node.name):
                raise SqlRefused('sql_identifier_case')
            if not isinstance(parent, exp.Placeholder) and node.name.startswith('__'):
                raise SqlRefused('sql_reserved_name')   # the wrapper's own names (__agentogami_rows, __agentogami_bytes ...)
        elif kind == 'Placeholder' and not isinstance(node.this, exp.Identifier):
            raise SqlRefused('parameters_refused')         # an anonymous ? or %s
        elif kind == 'Star' and not (isinstance(parent, exp.Count) and node.arg_key == 'this'):
            raise SqlRefused('sql_star_refused')
        elif kind == 'Literal' and node.is_string and place not in _STRING_PLACES:
            raise SqlRefused('sql_value_not_bound')
        elif kind == 'Literal' and not node.is_string and not _number_bounded(node.name):
            raise SqlRefused('sql_number_too_large')   # review 3: 1e131071 built 450 MB of numeric text on the server
        elif kind == 'Round' and node.args.get('decimals') is not None and not _round_scale_bounded(node.args['decimals']):
            raise SqlRefused('sql_number_too_large')   # review 3: round(x, 16383)
        elif kind == 'Var' and place not in _VAR_PLACES:
            raise SqlRefused('sql_construct_not_allowed')
        elif kind == 'Var' and node.name.lower() not in DATE_UNITS:
            raise SqlRefused('sql_date_unit_not_allowed')   # review 1 (2): `date_trunc(status, ...)`, `date_part(c.email, ...)`
        elif kind == 'If' and not isinstance(parent, exp.Case):
            raise SqlRefused('sql_function_not_allowed')
        elif kind == 'DataType' and (getattr(node.this, 'name', None) not in ALLOWED_TYPES or node.args.get('nested')
                                     or not _type_parameters_bounded(node)):
            raise SqlRefused('sql_type_not_allowed')
        elif kind == 'Join' and any(node.args.get(key) for key in ('using', 'method', 'global')):
            raise SqlRefused('sql_construct_not_allowed')
        elif kind == 'TableAlias' and node.args.get('columns'):
            raise SqlRefused('sql_construct_not_allowed')  # AS o(a, b) would rename an unapproved column
        elif kind == 'With' and (node.args.get('recursive') or parent is not tree):
            raise SqlRefused('sql_construct_not_allowed')
        elif kind == 'CTE' and type(node.this) not in (exp.Select, exp.Union):
            raise SqlRefused('sql_mutating_cte')
        elif kind == 'Table' and isinstance(node.this, exp.Func):
            raise SqlRefused('sql_function_not_allowed')   # a set-returning function in FROM (dblink, generate_series)
        elif kind == 'Table' and (not isinstance(node.this, exp.Identifier) or node.args.get('catalog')
                                  or node.args.get('sample') or node.args.get('joins') or node.args.get('pivots')):
            raise SqlRefused('sql_construct_not_allowed')
        elif kind == 'Column' and (node.args.get('db') or node.args.get('catalog')):
            raise SqlRefused('sql_unknown_name')           # schema.table.column: name the table by its alias or its name
        elif kind == 'Column' and node.name in _KEYWORD_VALUES:
            raise SqlRefused('sql_unknown_name')
        elif kind == 'Subquery' and isinstance(parent, (exp.From, exp.Join)) and not node.alias:
            raise SqlRefused('sql_construct_not_allowed')


def _check_names(access, tree):
    """Tables, WITH names, aliases and columns, resolved as PostgreSQL resolves them (module docstring, step 4)."""
    from sqlglot import exp
    approved_names = {key.partition('.')[2] for key in access.tables}
    named = {}   # Table name -> the approved `schema.table` keys of that name
    for key in access.tables:
        named.setdefault(key.partition('.')[2], []).append(key)
    with_clause = tree.args.get('with')
    ctes = [cte.alias for cte in with_clause.expressions] if with_clause is not None else []
    for index, name in enumerate(ctes):
        if not name or name in approved_names or name in ctes[:index] or _system(name):
            raise SqlRefused('sql_shadowed_name')
    sources = {}   # id(Select) -> {reference name: ('table', key) | ('cte', name) | ('derived', None)}

    def visible_ctes(node):
        for parent in _parents(node):
            if isinstance(parent, exp.CTE) and parent.parent is with_clause:
                return set(ctes[:ctes.index(parent.alias)])
        return set(ctes)

    for select in list(tree.find_all(exp.Select)):
        found = sources.setdefault(id(select), {})
        items = [select.args['from'].this] if select.args.get('from') else []
        items += [join.this for join in select.args.get('joins') or ()]
        for item in items:
            if isinstance(item, exp.Table):
                table, schema = item.name, item.args.get('db')
                if schema is not None:
                    schema = schema.name
                    if _system(schema):
                        raise SqlRefused('sql_system_catalog')
                    key = f'{schema}.{table}'
                    if key not in access.tables:
                        raise SqlRefused('sql_table_not_approved')
                    source = ('table', key)
                elif table in visible_ctes(item):
                    source = ('cte', table)
                elif _system(table):
                    raise SqlRefused('sql_system_catalog')
                elif len(named.get(table, ())) == 1:
                    # Exactly one approved table has this name, so it is that table: the tree is given its schema and
                    # the SQL generated from it (the only SQL sent, `check`) names `schema.table`, parsed and checked again in
                    # full; the connection's search_path stays pg_catalog, so nothing unqualified ever reaches the database
                    [key] = named[table]
                    item.set('db', exp.to_identifier(key.partition('.')[0]))
                    source = ('table', key)
                else:
                    keys = named.get(table, ())
                    raise SqlRefused('sql_not_schema_qualified', hint=(
                        f'{table} is in more than one approved schema: write {_listed(keys, "or")}.' if keys else
                        f'{table} is a WITH part defined later: define it before the part that reads it.' if table in ctes
                        else f'{table} is not an approved table: read only the tables this tool lists.'))
                alias = item.alias or table
                if item.alias and (item.alias in ctes or (item.alias in approved_names and item.alias != table)):
                    raise SqlRefused('sql_shadowed_name')
            else:   # a derived table (Subquery, alias checked in _check_nodes)
                alias, source = item.alias, ('derived', None)
                if alias in approved_names or alias in ctes:
                    raise SqlRefused('sql_shadowed_name')
            if alias in found:
                raise SqlRefused('sql_shadowed_name')
            found[alias] = source

    for column in tree.find_all(exp.Column):
        scope, below = _scope_of(column)
        if isinstance(scope, exp.Union) or scope is None:
            if column.table or scope is None:              # a UNION's ORDER BY names its output columns only
                raise SqlRefused('sql_unknown_name')
            continue
        chain = _scope_chain(scope)
        if column.table:
            for select in chain:
                source = sources[id(select)].get(column.table)
                if source is not None:
                    break
            else:
                raise SqlRefused('sql_unknown_name')
        else:
            if (below == 'order' and isinstance(column.parent, exp.Ordered) and column.arg_key == 'this'
                    and column.name in _output_names(scope)):
                continue   # ORDER BY a bare output name reads the output; inside an expression PostgreSQL reads the input
            if len(chain) > 1:
                raise SqlRefused('sql_unqualified_column')  # a correlated subquery could reach an outer table
            own = list(sources[id(scope)].values())
            if not own:
                raise SqlRefused('sql_unknown_name')
            if len(own) > 1:
                raise SqlRefused('sql_unqualified_column')
            source = own[0]
        if source[0] == 'table' and column.name not in access.tables[source[1]]:
            raise SqlRefused('sql_column_not_approved', column=f'{source[1]}.{column.name}')
    _check_string_building(tree, sources)


def _check_string_building(tree, sources):
    """Review 2 (1): text built on the client's server stays near the size of what the tables hold. concat and || take
    their parts only in a SELECT that reads approved tables directly (no WITH part or derived table among its FROM items,
    no subquery inside the parts), so one built value is never built on again; one statement has at most MAX_STRING_INPUTS
    parts in all, and char(n) and varchar(n) widths at most MAX_DECLARED_WIDTH in all (a cast pads)."""
    from sqlglot import exp
    parts = 0
    for node in tree.walk():
        if type(node) in (exp.Concat, exp.DPipe):
            parts += len(node.expressions) if type(node) is exp.Concat else 2
            scope, _ = _scope_of(node)
            if (not isinstance(scope, exp.Select) or node.find(exp.Select) is not None
                    or any(source[0] != 'table' for source in sources.get(id(scope), {}).values())):
                raise SqlRefused('sql_string_building_limit')
    width = sum(int(parameter.this.name) for node in tree.find_all(exp.DataType)
                if node.this.name in ('CHAR', 'VARCHAR') for parameter in node.expressions)
    if parts > MAX_STRING_INPUTS or width > MAX_DECLARED_WIDTH:
        raise SqlRefused('sql_string_building_limit')


def _scope_of(node):
    """(the nearest Select or Union above `node`, how `node` hangs under it): 'item' for a FROM or JOIN item itself (a derived
    table), 'with' for a WITH part, else the argument key ('where', 'expressions', 'order', 'joins' for a JOIN's ON, ...)."""
    from sqlglot import exp
    path = [node]
    for parent in _parents(node):
        if isinstance(parent, (exp.Select, exp.Union)):
            child = path[-1]
            if child.arg_key == 'from' or (child.arg_key == 'joins' and len(path) > 1 and path[-2].arg_key == 'this'):
                return parent, 'item'
            return parent, child.arg_key
        path.append(parent)
    return None, None


def _scope_chain(select):
    """`select`, then each Select it is a correlated subquery of: a subquery in an expression (WHERE, the SELECT list, a JOIN's
    ON, HAVING, ORDER BY) sees the FROM items of the Select around it; a derived table, a WITH part and a UNION branch at the
    top do not (LATERAL is refused)."""
    from sqlglot import exp
    chain = [select]
    current = select
    while True:
        outer, key = _scope_of(current)
        while isinstance(outer, exp.Union):    # a UNION branch: its scope is the Union's
            current = outer
            outer, key = _scope_of(current)
        if outer is None or key in ('item', 'with'):
            return chain
        chain.append(outer)
        current = outer


def _output_names(select):
    from sqlglot import exp
    names = set()
    for item in select.expressions:
        if isinstance(item, exp.Alias):
            names.add(item.alias)
        elif isinstance(item, exp.Column):
            names.add(item.name)
    return names
