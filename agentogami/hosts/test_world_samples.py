"""for shop and database agents (scenario B, golden G1): the test world's recorded samples of real reads.

"Test on real data, never the real system." A built agent's named query reads the client's database live when the
client runs the agent (Try & runs): under the credential the client stored, tested and approved on the build card, the
read keeps one bounded private sample of that exact call (hosts/kept_query_reads.py, the 04.96 capture: producer
`kept_query`, at most 200 rows, its declaration, its prepared arguments). The self-test world replays those samples:

- `sample_pins` (for the host's sample world, hosts/brain_designer_tools.sample_world): the workspace's captures of the
  committed build's own named queries, newest per call, as fixture pins `{tool, version, arguments, source_id, sha256}`
  plus the facts a case writer may use (row count, columns, and the minimum, maximum and sum of each numeric column;
  never a row);
- `load_sample` (for the world, hosts/test_world.py): the recorded result of one pinned call, read from the capture by
  its id and digest and checked against the declaration the world is replaying (the exact query, the same arguments),
  so a fixture can name a sample but never write one;
- `require_samples` (for the fixture's publication, hosts/quality.py): every pin names a real capture of this
  workspace's owner whose declaration is one of the committed build's named queries.

No call reaches the client's database during a test: the world answers from the capture, whatever the database's
engine (PostgreSQL, or MySQL for a WooCommerce shop's wp_* tables).
"""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.models import canonical, digest, plain
from agentogami.capabilities.quality.tables import source_captures

UNAVAILABLE = 'invalid_world_sample'


def declarations_of(manifest):
    """The committed build's named queries, as the declarations their captures carry (`kept_query_candidate`)."""
    found = {}
    for record in (manifest or {}).get('kept_queries') or ():
        if isinstance(record, dict) and isinstance(record.get('name'), str):
            found[record['name']] = {key: value for key, value in record.items()
                                     if key not in ('registered_version', 'module', 'source')}
    return found


async def _captures(conn, *, client_id, tenant_id, workspace_id, subject_id):
    rows = (await conn.execute(select(source_captures).where(
        source_captures.c.client_id == client_id, source_captures.c.tenant_id == tenant_id,
        source_captures.c.workspace_id == workspace_id, source_captures.c.owner_subject_id == subject_id,
        source_captures.c.kind == 'sql'))).mappings().all()
    return [row for row in rows if (row['metadata'] or {}).get('producer') == 'kept_query']


def _verified(row):
    """The capture's own digest holds (captures are immutable; a changed row is no sample)."""
    return digest({'kind': row['kind'], 'metadata': row['metadata'], 'payload': row['payload']}) == row['sha256']


def facts_of(payload):
    """What a case writer may know of a sample without its rows: their count, the columns, and per numeric column its
    minimum, maximum and sum (computed here, by code)."""
    rows = [row for row in payload.get('rows') or () if isinstance(row, dict)]
    columns = list(payload.get('columns') or (rows[0].keys() if rows else ()))
    numbers = {}
    for column in columns:
        values = [row.get(column) for row in rows]
        if values and all(type(value) in (int, float) for value in values):
            numbers[column] = {'min': min(values), 'max': max(values), 'sum': sum(values)}
    return {'rows': len(rows), 'columns': columns, 'numbers': numbers, 'capped': bool(payload.get('capped'))}


async def sample_pins(conn, principal, workspace_id, manifest):
    """([pin], [facts]) of the workspace's recorded samples of the committed build's named queries: the newest capture of
    each exact call (tool, version, arguments) whose declaration is the build's, whose read succeeded within its cap."""
    declared = declarations_of(manifest)
    if not declared:
        return [], []
    newest = {}
    for row in await _captures(conn, client_id=principal.client_id, tenant_id=principal.tenant_id,
                               workspace_id=workspace_id, subject_id=principal.subject_id):
        facts, payload = row['metadata'], row['payload']
        prepared = facts.get('prepared') or {}
        tool = prepared.get('tool')
        if (tool not in declared or plain(facts.get('declaration')) != plain(declared[tool])
                or payload.get('ok') is not True or not _verified(row)):
            continue
        key = canonical([tool, prepared.get('tool_version'), plain(prepared.get('args'))])
        order = (int(facts.get('generation') or 0), row['capture_id'])
        if key not in newest or order > newest[key][0]:
            newest[key] = (order, row)
    pins, shown = [], []
    for _, row in sorted(newest.values(), key=lambda item: item[1]['capture_id']):
        prepared = row['metadata']['prepared']
        pin = {'tool': prepared['tool'], 'version': prepared['tool_version'], 'arguments': plain(prepared['args']),
               'source_id': row['capture_id'], 'sha256': row['sha256']}
        pins.append(pin)
        shown.append({'tool': pin['tool'], 'arguments': pin['arguments'], **facts_of(row['payload'])})
    return pins, shown


async def load_sample(conn, scope, pin, declaration):
    """The recorded result (the read's own `SqlResult` fields) of one pinned call, or ValueError: the capture must be this
    workspace owner's, intact, of the declaration the world replays, for exactly the pinned call."""
    row = (await conn.execute(select(source_captures).where(
        source_captures.c.client_id == scope.client_id, source_captures.c.tenant_id == scope.tenant_id,
        source_captures.c.capture_id == pin['source_id'], source_captures.c.workspace_id == scope.workspace_id,
        source_captures.c.owner_subject_id == scope.subject_id, source_captures.c.kind == 'sql'))).mappings().first()
    if row is None or row['sha256'] != pin['sha256'] or not _verified(row):
        raise ValueError(UNAVAILABLE)
    facts, payload = row['metadata'], row['payload']
    prepared = facts.get('prepared') or {}
    if (facts.get('producer') != 'kept_query' or plain(facts.get('declaration')) != plain(declaration)
            or prepared.get('tool') != pin['tool'] or prepared.get('tool_version') != pin['version']
            or plain(prepared.get('args')) != plain(pin['arguments']) or payload.get('ok') is not True):
        raise ValueError(UNAVAILABLE)
    return payload


async def require_samples(conn, principal, workspace_id, manifest, pins):
    """A fixture's pins at its publication: each a real, intact capture of this workspace's owner, of one of the
    committed build's named queries, for exactly the pinned call. Returns the named reason of the first that is not."""
    declared = declarations_of(manifest)
    scope = type('Scope', (), {'client_id': principal.client_id, 'tenant_id': principal.tenant_id,
                               'workspace_id': workspace_id, 'subject_id': principal.subject_id})
    for pin in pins:
        if pin['tool'] not in declared:
            return f"test world query sample {pin['tool']} is not a named query of the committed build"
        try:
            await load_sample(conn, scope, pin, declared[pin['tool']])
        except ValueError:
            return f"test world query sample {pin['source_id']} is not a recorded read of {pin['tool']} in this workspace"
    return None
