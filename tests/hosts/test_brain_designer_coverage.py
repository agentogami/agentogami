"""05.37 step 4 / 04.96 F7: the evidence log gives coverage_report a real `evidence_settings` mapping.

Not tracked (None) before a designer draft exists; afterwards every logged setting is untested until an APPROVED case on
the setting's own tile is explicitly named by its digest in the log."""
import json

import pytest

from brain import designer_ops as ops
from agentogami.hosts import brain_designer_ops as engine
from agentogami.capabilities.quality.models import digest
from tests.hosts.test_quality_coverage import case, store_cases
from tests.hosts.test_quality_named_risk import SPEC_TILES, committed, host, owned, principal  # noqa: F401
from tests.capabilities.test_quality_report_rollup import V1
from tests.kernel.state.conftest import state_db  # noqa: F401


def write_draft(store, wid, *entries):
    state = engine.new_draft(wid, model='m:main', max_output_tokens=100)
    state = state.model_copy(update={'evidence': tuple(ops.EvidenceEntry(**entry) for entry in entries)})
    path = store._proposal_path(wid, ops.DRAFT_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(ops.dumps(state), encoding='utf-8')


def entry(setting, tile, kind='client_words', evidence='they said so'):
    return dict(setting=setting, value='v', kind=kind, evidence=evidence, tile=tile)


def test_the_pure_inputs_map_settings_to_tiles_and_cases_to_the_settings_they_test():
    state = engine.new_draft('ws_000000000000', model='m:main', max_output_tokens=100).model_copy(update={'evidence': tuple(
        ops.EvidenceEntry(**e) for e in (entry('purpose', 'purpose'), entry('knowledge.menu', 'knowledge', 'test', 'case:' + 'a' * 64),
            entry('tone', 'purpose', 'test', 'case:' + 'a' * 64), entry('x', 'model', 'test', 'case:short'),
            entry('y', 'model', 'client_words', 'case:' + 'b' * 64)))})
    settings, cases = ops.coverage_inputs(state)
    assert settings == {'purpose': 'purpose', 'knowledge.menu': 'knowledge', 'tone': 'purpose', 'x': 'model', 'y': 'model'}
    assert cases == {'a' * 64: ('knowledge.menu', 'tone')}, 'only a TEST entry naming a full digest associates a case'


@pytest.mark.postgres
def test_coverage_reads_the_evidence_log_and_counts_only_explicit_approved_same_tile_cases(state_db, owned, monkeypatch):
    products, store, wid, alice = owned
    committed(monkeypatch, store, wid, V1)
    knowledge, other_tile, draft_only = case('knowledge'), case('actions'), case('knowledge', input='Another?')

    async def scenario(engine):
        service = host(engine, products, alice)
        await store_cases(engine, wid, (knowledge, 'approved'), (other_tile, 'approved'), (draft_only, 'quarantined'))
        assert (await service.coverage(alice, wid))['untested_evidence_settings'] is None, 'no draft: not tracked'
        write_draft(store, wid,
            entry('knowledge.menu', 'knowledge', 'test', 'case:' + digest(knowledge)),          # approved, same tile: covered
            entry('tone', 'purpose', 'test', 'case:' + digest(other_tile)),                     # approved but on another tile
            entry('hours', 'knowledge', 'test', 'case:' + digest(draft_only)),                  # not approved
            entry('purpose', 'purpose'),                                                        # no case named
            entry('forged', 'knowledge', 'test', 'case:' + 'f' * 64))                           # a digest that matches nothing
        report = await service.coverage(alice, wid)
        assert report['untested_evidence_settings'] == ['tone', 'hours', 'purpose', 'forged']
        assert report['untested_tiles'] == ['purpose', 'guardrails', 'model'] and 'knowledge' not in report['untested_tiles']
        write_draft(store, wid)                                                                 # a draft with an empty log: tracked, none
        assert (await service.coverage(alice, wid))['untested_evidence_settings'] == []
    state_db.run(scenario)
