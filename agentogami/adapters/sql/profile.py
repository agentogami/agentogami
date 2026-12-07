"""A profile of the columns on an access list, beside the schema (what the values look like, not only their type).

The fixed metadata service (`introspection.SqlIntrospector`) computes it from the catalog names it just read, with statements
this module writes itself: never a model's SQL. Each statement is one read of a bounded sample (`SAMPLE_ROWS`, the first rows
the database returns) in the driver's fresh READ ONLY session with a statement timeout, and the profile as a whole has one
deadline (`PROFILE_MS`) inside the service's own. Per column: the share of NULLs, the number of distinct values, the length of
text and, only when `values` is true (the client marked the database as only theirs, the condition that lets real rows reach
the brain's model today, / RF-18), the min and max of numbers and dates and a category column's values with their
counts. A category is a short text, boolean or whole-number column with at most `VALUE_CAP` values that repeat; free text and a
column whose name says it holds a secret or personal contact details never give a value, only its length. Every string
passes `safe_result` (the login's own values and credential shapes); the host adds the vault's redaction. A table that cannot be
profiled in time says so on each of its columns; the profile never fails the schema read.
"""
from __future__ import annotations

import re
import time

# NET-NEW: rows one table's profile reads; a sample keeps a large table's profile to one bounded scan.
SAMPLE_ROWS = 10_000
# NET-NEW: at most this many values a category column shows, each at most VALUE_CHARS characters long.
VALUE_CAP = 10
VALUE_CHARS = 40
# NET-NEW: the whole profile's time, and one statement's; a slow table is cut and the next one still runs.
PROFILE_MS = 10_000
STATEMENT_MS = 5_000
# NET-NEW: the profile's JSON text at most (about 5,000 tokens); past it the last columns' values are left out,
# then the last columns themselves.
PROFILE_CHARS = 20_000
# PROPOSED: a value shows only when at least this many sampled rows hold it, so a value that names one person or one
# row is never a category: the small-cell rule of statistical disclosure control (cells under 5 are suppressed).
MIN_REPEAT = 5
# The service's own final checks and teardown keep this much of its total deadline.
_MARGIN_S = 1.0

HEADER = ('column', 'type', 'nulls', 'distinct', 'min', 'max', 'length', 'values')

_WHOLE = {'smallint', 'integer', 'bigint', 'int', 'tinyint', 'mediumint'}
_NUMBER = _WHOLE | {'numeric', 'decimal', 'real', 'double precision', 'double', 'float'}
_TIME = {'date', 'datetime', 'timestamp', 'timestamp without time zone', 'timestamp with time zone', 'year'}
_TEXT = {'text', 'character varying', 'character', 'varchar', 'char', 'tinytext', 'mediumtext', 'longtext', 'enum'}
# A name that says the column holds a secret or a person's contact details: never a value, only lengths. Kept short on purpose:
# the rules that do the work are that only a repeating category shows values and that no value may look like contact or
# identity data (`_identifying`). Matched on the normalised name: camelCase split, lower case, other characters `_`.
_SENSITIVE = re.compile(r'(?:^|_)(?:password|passwd|pwd|secret|token|api_?key|salt|hash|ssn|iban|e_?mail|phone|mobile)s?(?:_|$)')
# A value that looks like contact or identity data: an address (`@`), a number of 7 or more digits (a phone, an account),
# or one run without a space of 8 or more characters that mixes letters and digits (a key, a token, a document id).
_TOKEN = re.compile(r'(?=\S*[^\W\d_])(?=\S*\d)\S{8,}')


def kind(type_name: str) -> str | None:
    """'number', 'time', 'text' or 'bool' for a catalog type the profile measures, else None (only its NULL share)."""
    name = str(type_name).lower()
    if name in _NUMBER:
        return 'number'
    if name in _TIME:
        return 'time'
    if name in _TEXT:
        return 'text'
    return 'bool' if name == 'boolean' else None


def sensitive(name: str) -> bool:
    normal = re.sub(r'[^a-z0-9]+', '_', re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', str(name)).lower())
    return _SENSITIVE.search(normal) is not None


def _identifying(value) -> bool:
    text = str(value)
    return '@' in text or sum(char.isdigit() for char in text) >= 7 or _TOKEN.search(text) is not None


def _shown(pairs):
    """The values of one column as the values read counted them, most frequent first, or None: a category only when there are
    at most VALUE_CAP, each held by at least MIN_REPEAT rows, at most VALUE_CHARS long, and none looks like contact or identity
    data. Judged on this read itself, which may sample other rows than the counts did."""
    shown = sorted(pairs, key=lambda pair: (-pair[1], str(pair[0])))
    if (0 < len(shown) <= VALUE_CAP and all(count >= MIN_REPEAT for _, count in shown)
            and not any(len(str(value)) > VALUE_CHARS or _identifying(value) for value, _ in shown)):
        return shown
    return None


def _quote(value: str) -> str:
    # SQL standard doubled delimiters, as introspection quotes catalog names (MySQL ANSI_QUOTES is set by the native driver)
    return '"' + value.replace('"', '""') + '"'


def _sample(schema, table, names) -> str:
    picked = ', '.join(f'{_quote(name)} AS c{index}' for index, name in names)
    return f'WITH s AS (SELECT {picked} FROM {_quote(schema)}.{_quote(table)} LIMIT {SAMPLE_ROWS})'


def stats_statement(schema, table, columns, *, postgres, values) -> str:
    """One read of the sample: COUNT(*), and per column (index i) its filled count, distinct count, the min and max of numbers
    and dates (only when `values`: they are values) and the min and max length of text. Aliases are platform names only.
    The text is the same on both engines (`postgres` is kept for symmetry with `values_statement`)."""
    parts = ['COUNT(*) AS n']
    for index, (name, type_name) in enumerate(columns):
        measured = kind(type_name)
        parts.append(f'COUNT(c{index}) AS f{index}')
        if measured is not None:
            parts.append(f'COUNT(DISTINCT c{index}) AS d{index}')
        if values and measured in ('number', 'time') and not sensitive(name):
            parts += [f'MIN(c{index}) AS lo{index}', f'MAX(c{index}) AS hi{index}']
        if measured == 'text':
            parts += [f'MIN(CHAR_LENGTH(c{index})) AS ln{index}', f'MAX(CHAR_LENGTH(c{index})) AS lx{index}']
    return _sample(schema, table, enumerate(name for name, _ in columns)) + ' SELECT ' + ', '.join(parts) + ' FROM s'


def values_statement(schema, table, chosen, *, postgres) -> str:
    """One read of the sample: each chosen column's (index, name) values as text with their counts, NULLs left out."""
    cast = 'text' if postgres else 'CHAR'
    parts = [f'SELECT {index} AS c, CAST(c{index} AS {cast}) AS v, COUNT(*) AS n FROM s WHERE c{index} IS NOT NULL '
             f'GROUP BY c{index}' for index, _ in chosen]
    return _sample(schema, table, chosen) + ' ' + ' UNION ALL '.join(parts)


def _category(name, type_name, filled, distinct, longest, values) -> bool:
    measured = kind(type_name)
    whole = measured == 'number' and str(type_name).lower() in _WHOLE
    return (values and not sensitive(name) and (measured in ('text', 'bool') or whole) and isinstance(distinct, int)
            and 0 < distinct <= VALUE_CAP and distinct * MIN_REPEAT <= filled
            and (measured != 'text' or (longest or 0) <= VALUE_CHARS))


def _reason(code) -> str:
    return 'not profiled: timed out' if code == 'query_cancelled' else f'not profiled: {code}'


async def profile(fetch, schema, tables, requested, *, postgres, values, deadline):
    """The profile of `requested` ({schema.table: [columns]}) over the catalog's `tables` (introspection's own shape), as
    {untrusted, values, header, tables: {schema.table: {rows, sampled, columns: [[...HEADER]]}}}; only names in both are read.
    `fetch(statement, limit_ms)` is the service's bounded read; `deadline` its total (monotonic seconds)."""
    from . import SqlRefused
    end = time.monotonic() + PROFILE_MS / 1000
    if deadline is not None:
        end = min(end, deadline - _MARGIN_S)
    wanted = {}
    for key, columns in requested.items():
        owner, dot, name = key.partition('.')
        if dot and owner == schema:
            wanted[name] = list(columns)
    found, stopped, budget = {}, None, 300   # at most free.MAX_COLUMNS columns in all
    for table in tables:
        if table['name'] not in wanted:
            continue
        listed = set(wanted[table['name']])
        columns = [(c['name'], c['type']) for c in table['columns'] if c['name'] in listed][:budget]
        budget -= len(columns)
        if not columns:
            continue
        key = f"{schema}.{table['name']}"
        left = int((end - time.monotonic()) * 1000)
        if stopped is not None or left < 1:
            found[key] = {'rows': table.get('row_count'), 'columns': [[n, t, _reason(stopped or 'query_cancelled')]
                                                                     for n, t in columns]}
            continue
        try:
            [stats] = await fetch(stats_statement(schema, table['name'], columns, postgres=postgres, values=values),
                                  min(STATEMENT_MS, left))
            rows, chosen = [], []
            for index, (name, type_name) in enumerate(columns):
                filled, distinct = stats[f'f{index}'], stats.get(f'd{index}')
                if _category(name, type_name, filled, distinct, stats.get(f'lx{index}'), values):
                    chosen.append((index, name))
                length = [stats[f'ln{index}'], stats[f'lx{index}']] if f'ln{index}' in stats else None
                rows.append([name, type_name, round((stats['n'] - filled) / stats['n'], 2) if stats['n'] else None,
                             distinct, stats.get(f'lo{index}'), stats.get(f'hi{index}'), length, None])
            left = int((end - time.monotonic()) * 1000)
            if chosen and left >= 1:
                counted = {}
                for item in await fetch(values_statement(schema, table['name'], chosen, postgres=postgres),
                                        min(STATEMENT_MS, left)):
                    counted.setdefault(item['c'], []).append([item['v'], item['n']])
                for index, _ in chosen:
                    rows[index][7] = _shown(counted.get(index, []))   # safe_result scrubs credentials; the host the vault's
            found[key] = {'rows': table.get('row_count'), 'sampled': stats['n'], 'columns': rows}
        except SqlRefused as error:
            found[key] = {'rows': table.get('row_count'), 'columns': [[n, t, _reason(error.code)] for n, t in columns]}
            if error.code not in ('query_cancelled', 'sql_statement_failed', 'result_bounds_exceeded'):
                stopped = error.code   # the login or the connection: nothing more is read
    return _bounded({'untrusted': True, 'values': values is True, 'sample_rows': SAMPLE_ROWS, 'header': list(HEADER),
                     'tables': found})


def _bounded(profile):
    """`profile` within PROFILE_CHARS of JSON: past it the last columns' values are left out (`values_cut`), then the last
    columns themselves (`columns_cut`; a table left with none is left out)."""
    import json
    over = lambda: len(json.dumps(profile, default=str)) > PROFILE_CHARS
    cut = dropped = 0
    rows = [row for entry in profile['tables'].values() for row in entry['columns'] if len(row) == len(HEADER)]
    for row in reversed(rows):
        if not over():
            break
        if row[7] is not None:
            row[7], cut = None, cut + 1
    while over() and profile['tables']:
        key = next(reversed(profile['tables']))
        columns = profile['tables'][key]['columns']
        if columns:
            columns.pop()
            dropped += 1
        if not columns:
            del profile['tables'][key]
    if cut:
        profile['values_cut'] = cut
    if dropped:
        profile['columns_cut'] = dropped
    return profile
