"""04.96 source acquisition uses real persisted ownership and blobs."""
import hashlib
import json

import pytest

from agentogami.adapters.artifacts.filesystem import FilesystemArtifactStore
from agentogami.capabilities.quality.generation import SourceRef
from agentogami.contracts import GuardViolation, NotFound
from agentogami.hosts.quality_generation import QualityGeneration, read_uploaded_cases
from agentogami.kernel.dispatch.attachments import AttachmentService
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from tests.capabilities.test_quality_generation import MODEL_CASE
from tests.kernel.state.conftest import state_db


@pytest.mark.postgres
def test_quality_upload_source_checks_actual_owner_session_and_payload_pin(state_db, tmp_path):
    row = state_db.run_row()
    state_db.insert(tables.runs, row)  # Source-reader fixture, never approval/publication evidence.
    async def scenario(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(scope_of_values(row)) as uow:
            run = await uow.runs.get(row['run_id'])
        async def referenced(names):
            return set(names)
        artifacts = FilesystemArtifactStore(tmp_path / 'artifacts', client_id=run.client_id, referenced=referenced)
        raw = json.dumps([MODEL_CASE]).encode('utf-8')
        attachment = await AttachmentService(units=units, store=artifacts).ingest(
            run.principal, run.session_id, raw, 'questions.json')
        source = SourceRef(kind='upload', source_id=attachment.artifact_ref, sha256=hashlib.sha256(raw).hexdigest())
        async with units(scope_of(run.principal)) as uow:
            cases = await read_uploaded_cases(uow, artifacts, run, source)
            assert len(cases) == 1 and cases[0].source == 'client' and cases[0].lifecycle == 'draft'
            assert cases[0].expected.answer == MODEL_CASE['expected']['answer']
            for changed in (source.model_copy(update={'sha256': 'f' * 64}),):
                with pytest.raises(GuardViolation):
                    await read_uploaded_cases(uow, artifacts, run, changed)
            for changed in (run.model_copy(update={'session_id': 'foreign-session'}),
                            run.model_copy(update={'principal': run.principal.model_copy(update={'subject_id': 'other'})})):
                with pytest.raises((GuardViolation, NotFound)):
                    await read_uploaded_cases(uow, artifacts, changed, source)
    state_db.run(scenario)


def scope_of_values(row):
    from agentogami.contracts import Scope
    return Scope(client_id=row['client_id'], tenant_id=row['tenant_id'])


def test_quality_generation_host_rejects_unbound_native_invocation_before_io():
    from agentogami.capabilities.quality.generation import GenerationRequest
    from agentogami.testing.db import run_async
    async def forbidden(*args):
        raise AssertionError('unbound invocation reached trusted source authority')
    generator = QualityGeneration(units=forbidden, artifacts=None)
    request = GenerationRequest(workspace_id='w', draft_id='d', expected_revision=0, sources=(), tiles=('orders',))
    with pytest.raises(GuardViolation, match='native'):
        run_async(generator.generate(object(), request, identity=None, verify=forbidden))


class Capture:
    """A stored SQL sample, as the trusted capture reader returns it (read authority is covered elsewhere)."""
    def __init__(self, rows=({'id': 17, 'total': '12.30'}, {'id': 18, 'total': '0.45'})):
        self.row = {'payload': {'ok': True, 'error': None, 'rows': list(rows), 'columns': ['id', 'total'],
                                'capped': False}, 'metadata': {'row_cap': 200}}

    async def read_capture(self, uow, run, workspace_id, source):
        return self.row


def sample_request(*sources, tiles):
    from agentogami.capabilities.quality.generation import GenerationRequest
    return GenerationRequest(workspace_id='w', draft_id='d', expected_revision=0, sources=sources, tiles=tiles)


def sql_source(**changes):
    return SourceRef(kind='sql', source_id='read-operation-17', sha256='a' * 64, **changes)


def resolved(source, ask, capture=None):
    from agentogami.capabilities.quality.generation import generate_cases
    from agentogami.testing.db import run_async
    generator = QualityGeneration(units=None, artifacts=None, sql_tools=capture or Capture())
    async def resolve(_action, selected):
        return await generator._read(None, None, selected, ask)
    return run_async(generate_cases(None, ask, resolve=resolve))['cases']


def test_one_sql_sample_is_one_case_set_on_one_tile_never_a_copy_per_tile():
    """G2: the review's probe. One sample and eight tiles gave eight identical real_data count cases."""
    tiles = tuple(f'tile{index}' for index in range(8))
    with pytest.raises(ValueError, match='needs its tile'):   # F3: no silent "first tile" with several tiles
        sample_request(sql_source(), tiles=tiles)
    one = resolved(sql_source(), sample_request(sql_source(), tiles=('tile0',)))
    assert [case['tile'] for case in one if case['source'] == 'real_data'] == ['tile0']
    named = sql_source(tile='tile6')
    [only] = [case for case in resolved(named, sample_request(named, tiles=tiles)) if case['source'] == 'real_data']
    assert only['tile'] == 'tile6'


def test_a_sql_sample_can_ask_for_a_code_computed_total():
    """G4: the sum's expected answer and its question text are made by code from the sample."""
    source = sql_source(sum_field='total')
    cases = resolved(source, sample_request(source, tiles=('orders',)))
    real = [case for case in cases if case['source'] == 'real_data']
    assert [(case['input'], case['expected']['answer']) for case in real] == [
        ('How many rows are in this captured sample?', '2'),
        ('What is the total of total in this captured sample?', '12.75')]
    broken = sql_source(sum_field='missing')
    with pytest.raises(ValueError, match='record sample'):
        resolved(broken, sample_request(broken, tiles=('orders',)))
    text = sql_source(sum_field='id')   # a column that is not money still sums as a number
    assert resolved(text, sample_request(text, tiles=('orders',)))[1]['expected']['answer'] == '35'


def test_an_http_source_fails_closed_because_http_sources_are_deferred_under_d308_q4():
    from agentogami.testing.db import run_async
    source = SourceRef(kind='http', source_id='http-read-1', sha256='a' * 64)
    ask = sample_request(source, tiles=('orders',))
    generator = QualityGeneration(units=None, artifacts=None, sql_tools=Capture(), woo=Capture())
    with pytest.raises(GuardViolation, match='trusted read proof'):
        run_async(generator._read(None, None, source, ask))
