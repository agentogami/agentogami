"""04.92 follow-up: a stored verify_task result is keyed by its evidence too.

Before, the key was (task, files_revision, criteria_hash) and `replay` refused a stored result whose evidence
differed from the current evidence. So verify -> client approves -> verify (a build task), or verify while an
evaluation is still running -> it completes -> verify (a 93-1 eval criterion), stayed refused until the files or
the criteria changed. The key now also holds the digest of the evidence list: a new evidence state is a new
immutable result row, and an identical one still replays its row (a lost reply never repeats a paid check).
Real task, real verify_task dispatch, real completion port, real 04.98 report rows on Postgres.
"""
import pytest
from sqlalchemy import select

from agentogami.capabilities.quality import evaluation_rows as rows
from agentogami.hosts.verification_schema import results
from tests.capabilities.test_build_task_completion import World, drive
from tests.capabilities.test_quality_evaluation_journal import finish_first, first_running, run_case
from tests.capabilities.test_quality_report_rollup import JobRig
from tests.hosts.test_verification_eval_gate import criterion
from test_task_completion import completion_harness


async def stored(w):
    async with w.engine.connect() as conn:
        return [dict(row) for row in (await conn.execute(select(results).where(
            results.c.task_id == w.task_id).order_by(results.c.result_id))).mappings()]


async def receipt_of(w, run_index):
    """The receipt of the nth verify_task operation of THIS task (the schema is shared by the file's tests)."""
    from agentogami.kernel.state import tables
    async with w.engine.connect() as conn:
        ops = (await conn.execute(select(tables.operations).where(tables.operations.c.tool == 'verify_task',
            tables.operations.c.args['task'].astext == w.task_id).order_by(tables.operations.c.created_at, tables.operations.c.op_id))).mappings().all()
    return ops[run_index]['receipt']


@pytest.mark.postgres
def test_build_task_verifies_again_after_the_client_approves(pg_schema, tmp_path, monkeypatch):
    """verify (no approval yet) -> approve the exact spec -> verify: the second verify sees the new evidence."""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        await w.verify()
        await w.to_verifying()
        await w.refused()                       # the stored verification says unverified: no approval yet
        await w.approve_spec()
        await w.verify()
        first, second = sorted(await stored(w), key=lambda row: row['result'] == 'passed')   # no row order in the table
        assert (first['result'], second['result']) == ('unverified', 'passed')
        assert first['files_revision'] == second['files_revision'] and first['criteria_hash'] == second['criteria_hash']
        assert first['result_id'] != second['result_id'] and first['evidence'] != second['evidence']
        assert (await w.complete())['state'] == 'done'
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_eval_criterion_verifies_again_once_the_evaluation_completes(pg_schema, tmp_path, monkeypatch):
    """verify while the evaluation is still running -> it completes -> verify: the second verify reflects it."""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        rig = JobRig(w.pins, w.candidate)
        job, first = await first_running(w.engine, rig)       # the evaluation is running, not complete
        await w.task([criterion(job, w.wid, agent=w.candidate)], mark=False)
        await w.verify()
        await w.to_verifying()
        await w.refused()
        await finish_first(w.engine, rig, job, first)
        for index in range(1, len(rig.claim.schedule)):
            await run_case(w.engine, rig, job, index)
        async with w.engine.begin() as conn:
            await rows.complete(conn, job, manifest=rig.manifest, cases=rig.cases, currency='USD',
                incomplete_reason=None)
        await w.verify()
        first_row, second_row = sorted(await stored(w), key=lambda row: row['result'] == 'passed')
        assert (first_row['result'], second_row['result']) == ('unverified', 'passed')
        assert second_row['evidence'][0]['references'][0]['evaluation_id'] == job.evaluation_id
        assert (await w.complete())['state'] == 'done'
    drive(harness, tmp_path, monkeypatch, scenario)


@pytest.mark.postgres
def test_identical_evidence_replays_the_stored_result_and_never_writes_another(pg_schema, tmp_path, monkeypatch):
    """The same evidence gives the same key: the second verify returns the first receipt, one immutable row.
    (A configured judge replays without a model call: test_judge_counted_and_fails_closed.)"""
    harness = completion_harness(pg_schema)

    async def scenario(w):
        await w.approve_current_set()
        job = await w.evaluate()
        await w.task([criterion(job, w.wid, agent=w.candidate)])
        await w.approve_spec()
        await w.verify()
        [before] = await stored(w)
        await w.verify()
        assert await stored(w) == [before]
        assert await receipt_of(w, 1) == await receipt_of(w, 0)
        # back to an earlier evidence state replays that state's row, not a new one
        await w.reject_spec()
        await w.verify()
        await w.approve_spec(request='approve-2')
        await w.verify()
        rows_now = await stored(w)
        assert [r['result'] for r in sorted(rows_now, key=lambda r: r['result'] == 'passed')] == ['failed', 'passed']
        assert before in rows_now and len(rows_now) == 2
        assert await receipt_of(w, 3) == await receipt_of(w, 0)
    drive(harness, tmp_path, monkeypatch, scenario)
