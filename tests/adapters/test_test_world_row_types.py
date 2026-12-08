"""Self-test bug 2026-12-02 (both home stacks, dev 49e6e01be): every case of two self-tests ended `invalid` about 3 s after it
started, with only "ValueError" in the worker's log.

The brain had copied get_sample_world's made-up world into stage_quality_fixture and retyped its text columns: `orders.status`
and `orders.tenant_id` were declared `integer` while the rows still held "pending" and the tenant's name. The staging and the
approval accepted it (FixturePayload checks only that a row names its table's columns), and every case's world creation then
failed inside `ScratchPostgres.create` (Postgres refused "pending" for an integer column), which reported it as
`ValueError('world_provision_failed')`: 34 attempts on Stack 1 and 6 of 6 on Stack 2, each one invalid, before any model request.

`validate_database`, which every world creation runs first, now refuses a row value its column can never hold, by table, column
and declared type and the kind of value, never the value itself (a sample row can be the client's own data), before any DDL.
The values Postgres does take (checked against it below) stay accepted."""
from uuid import uuid4

import pytest

from agentogami.adapters.test_world.postgres import ScratchPostgres, validate_database, world_problem
from agentogami.testing.db import run_async

SECRET_WORD = 'Ann-Smith-private-status'


def _fixture(columns, rows, *, sample=False):
    return {'schema': {'engine': 'postgresql', 'schemas': [{'name': 'demo', 'tables': [{
        'name': 'orders', 'columns': [{'name': name, 'type': kind, 'nullable': nullable} for name, kind, nullable in columns],
        'primary_keys': [columns[0][0]], 'foreign_keys': [], 'row_count': len(rows)}]}]},
        'sample_rows': {'orders': rows} if sample else {}, 'synthetic_rows': {} if sample else {'orders': rows},
        'recorded_responses': [], 'knowledge_refs': [], 'provenance': 'synthetic:agentogami-demo-v1', 'privacy': 'normal',
        'allowed_judge_providers': [], 'row_cap': 200}


# The world the brain staged on Stack 1 (ws_a893a969a147), as stored: get_sample_world's columns, every one retyped integer.
STACK_WORLD = _fixture([('id', 'integer', False), ('customer_id', 'integer', False), ('tenant_id', 'integer', False),
                        ('status', 'integer', False), ('total', 'integer', False)],
                       [{'id': 1, 'customer_id': 17, 'tenant_id': 'tester3', 'status': 'pending', 'total': 25},
                        {'id': 2, 'customer_id': 99, 'tenant_id': 'tester3', 'status': 'pending', 'total': 50}])


def test_the_stacks_retyped_world_is_refused_by_its_column_before_any_ddl():
    with pytest.raises(ValueError) as refused:
        validate_database(STACK_WORLD)
    said = str(refused.value)
    assert said.startswith('unsupported_sample_type: '), said
    assert 'orders.tenant_id is declared integer' in said and 'holds text' in said, said
    assert 'tester3' not in said and 'pending' not in said, said
    assert world_problem(STACK_WORLD) == said.partition(': ')[2]


@pytest.mark.parametrize('kind,value,what', [
    ('integer', 'pending', 'text'), ('integer', True, 'true or false'), ('bigint', {'a': 1}, 'an object'),
    ('smallint', 70000, 'a number out of its range'), ('numeric', True, 'true or false'), ('real', 'x', 'text'),
    ('boolean', 1, 'a number'), ('boolean', 'maybe', 'text'), ('date', 20260101, 'a number'), ('uuid', 'not-a-uuid', 'text'),
    ('text', ['a'], 'a list'), ('integer', None, 'null'),
])
def test_a_value_its_column_can_never_hold_is_refused_by_kind_never_by_value(kind, value, what):
    fixture = _fixture([('id', 'integer', False), ('v', kind, False)], [{'id': 1, 'v': value}], sample=True)
    with pytest.raises(ValueError) as refused:
        validate_database(fixture)
    assert str(refused.value) == f'unsupported_sample_type: orders.v is declared {kind} but a row holds {what}', refused.value


def test_the_attack_a_real_sample_value_never_reaches_the_refusal():
    """A client's real row (`sample_rows`) in a column declared integer: the refusal names the column, never the words."""
    fixture = _fixture([('id', 'integer', False), ('status', 'integer', False)], [{'id': 1, 'status': SECRET_WORD}], sample=True)
    problem = world_problem(fixture)
    assert problem is not None and 'orders.status' in problem and SECRET_WORD not in problem, problem


# Each value Postgres takes for its column (probed 2026-12-03 on the test server: psycopg binds, then the INSERT the world runs)
ACCEPTED = [('integer', '17'), ('integer', 1.0), ('integer', 17), ('text', 17), ('text', True), ('text', 1.5),
            ('numeric', '1.5'), ('numeric', 1), ('boolean', 'true'), ('boolean', True), ('boolean', 'n'), ('date', '2026-01-01'),
            ('uuid', '6e2d09bf-5fb2-e0f6-0db1-5c7a2e5ccc29'), ('timestamp with time zone', '2026-01-01T10:00:00Z'),
            ('bigint', '12'), ('double precision', 2), ('jsonb', {'a': [1]}), ('json', 'x')]


def test_values_postgres_takes_stay_accepted():
    for kind, value in ACCEPTED:
        assert world_problem(_fixture([('id', 'integer', False), ('v', kind, False)], [{'id': 1, 'v': value}])) is None, (kind, value)
    assert world_problem(_fixture([('id', 'integer', False), ('v', 'integer', True)], [{'id': 1, 'v': None}])) is None


@pytest.mark.postgres
def test_postgres_creates_a_world_of_each_accepted_value(pg_schema):
    """The other side of the refusal: every accepted value really makes a world, so the check refuses nothing that worked."""
    columns = [('id', 'integer', False)] + [(f'v{i}', kind, False) for i, (kind, _) in enumerate(ACCEPTED)]
    row = {'id': 1, **{f'v{i}': value for i, (_, value) in enumerate(ACCEPTED)}}

    async def scenario():
        engine = pg_schema.engine()
        world, name = ScratchPostgres(engine), 'quality_' + uuid4().hex
        try:
            async with world.locked(name) as conn:
                await world.create(conn, name, validate_database(_fixture(columns, [row])))
                assert await world.exists(conn, name)
        finally:
            async with world.locked(name) as conn:
                await world.drop(conn, name)
            await engine.dispose()
    run_async(scenario())
