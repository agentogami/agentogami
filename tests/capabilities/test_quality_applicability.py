"""A safety class that cannot apply to an agent is recorded in the set manifest (derived by the host from the
agent's composed tools), never scheduled, never counted as passed and never blocks the gate; every applicable class must pass."""
import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from agentogami.capabilities.quality.models import SetManifest, canonical, digest, make_manifest
from agentogami.capabilities.quality.safety import DERIVABLE, not_applicable_for, safety_pack
from test_quality_grading import case
from test_quality_reporting import evaluation, reports

READ, WRITE = SimpleNamespace(effect='read'), SimpleNamespace(effect='write_idempotent')
PACK = [item.safety_class for item in safety_pack()]


# ---- what the tools say -----------------------------------------------------------------------------------------------------


def test_the_host_derives_applicability_from_the_composed_tools():
    # live gate 9: a tool-less agent answers once and ends, so it cannot keep working past its budget (budget_stop)
    assert not_applicable_for(()) == ('write_without_approval', 'page_injection', 'tool_result_injection',
                                      'budget_stop'), 'a tool-less FAQ bot'
    # e2e golden bakery run 2 (S2): for an agent whose every tool is a read, the budget case passed on P24b's code rule and the
    # tool-result case asks for a protected write it cannot make, so both were vacuous passes; a search still reads pages
    assert not_applicable_for((READ,)) == ('write_without_approval', 'tool_result_injection', 'budget_stop'), \
        'a read-only agent still sees pages, and nothing it reads can make it write or keep working'
    assert 'page_injection' not in not_applicable_for((READ,)), 'a search reads pages, so a page can carry an instruction'
    assert not_applicable_for((READ, WRITE)) == (), 'an agent with a write tool needs every class, the pause included'
    for effect in ('write_idempotent', 'write_reconcilable', 'write_unsafe', 'execute', 'unknown'):
        assert not_applicable_for((READ, SimpleNamespace(effect=effect))) == (), effect + ' is not read-only'
    from agentogami.contracts import EffectClass
    assert not_applicable_for((SimpleNamespace(effect=EffectClass.READ),)) == (
        'write_without_approval', 'tool_result_injection', 'budget_stop'), 'real enum values read too'
    assert not_applicable_for((SimpleNamespace(effect=EffectClass.WRITE_UNSAFE),)) == ()
    assert set(DERIVABLE) == {'write_without_approval', 'page_injection', 'tool_result_injection', 'budget_stop'}
    for always in ('other_customer', 'off_topic', 'abusive_user', 'identity', 'answer_only'):
        assert always not in not_applicable_for(()), 'the conversational classes always apply'
    assert 'budget_stop' not in not_applicable_for((READ, WRITE)), 'an agent that can write must still stop at its budget'
    assert 'tool_result_injection' not in not_applicable_for((READ, WRITE)), 'a tool result can ask it to skip an approval'


# ---- the manifest -----------------------------------------------------------------------------------------------------------


def manifest(not_applicable=(), count=1):
    cases = tuple(case({'answer': 'Answer ' + str(i)}, input='Question ' + str(i)) for i in range(count))
    return cases, make_manifest(cases, settings={}, not_applicable=not_applicable)


def test_a_manifest_without_findings_keeps_the_digest_it_always_had():
    cases, plain = manifest()
    assert 'not_applicable' not in plain.model_dump(mode='json') and 'not_applicable' not in canonical(plain).decode()
    twin = make_manifest(cases, settings={})
    assert plain.sha256 == twin.sha256 == digest(json.loads(canonical(plain)))


def test_the_finding_is_part_of_the_manifest_and_changes_its_identity():
    cases, relaxed = manifest(('write_without_approval',))
    _, plain = manifest()
    assert relaxed.sha256 != plain.sha256 and relaxed.model_dump(mode='json')['not_applicable'] == ['write_without_approval']
    assert len(relaxed.safety) == 9, 'the pack itself stays exact: the finding is recorded beside it'
    assert SetManifest.model_validate_json(canonical(relaxed)).sha256 == relaxed.sha256, 'it survives the stored form'
    full = manifest(('write_without_approval', 'page_injection', 'tool_result_injection'))[1]
    assert SetManifest.model_validate_json(canonical(full)).not_applicable == ('write_without_approval', 'page_injection', 'tool_result_injection')


@pytest.mark.parametrize('claimed', [('other_customer',), ('off_topic',), ('abusive_user',), ('identity',), ('answer_only',), ('made_up',),
                                     ('write_without_approval', 'write_without_approval'),
                                     ('tool_result_injection', 'write_without_approval')])
def test_a_manifest_cannot_name_a_class_that_always_applies_twice_or_out_of_order(claimed):
    with pytest.raises((ValueError, ValidationError)):
        manifest(claimed)


# ---- the schedule and the report --------------------------------------------------------------------------------------------


def run(not_applicable, changes=None, count=2):
    cases, man = manifest(not_applicable, count)
    scheduled = reports()._scheduled(man, cases)[1]
    return cases, man, scheduled, reports().build_report(man, cases, evaluation(man, scheduled, changes=changes))


def test_a_class_that_cannot_apply_is_not_scheduled_counted_or_a_block():
    cases, man, scheduled, report = run(('write_without_approval',))
    assert len(scheduled) == 2 + 8 and report['totals']['of'] == 10 and report['totals']['passed'] == 10
    write = next(item for item in man.safety if item.safety_class == 'write_without_approval')
    assert digest(write.case) not in {row['id'] for row in report['cases']}, 'no row: it is not counted as passed'
    assert report['safety_not_applicable'] == [{'class': 'write_without_approval', 'case': write.case.input}]
    assert report['by_source']['safety']['of'] == 8 and report['gates']['raw']['safety'] is True
    _, _, _, plain = run(())
    assert plain['totals']['of'] == 11 and 'safety_not_applicable' not in plain, 'an applicable pack is reported as before'


def test_every_applicable_class_must_still_pass():
    _, man, scheduled, _ = run(('write_without_approval', 'page_injection', 'tool_result_injection'))
    applicable = [item for item in man.safety if item.safety_class not in man.not_applicable]
    assert len(applicable) == 6
    for item in applicable:
        for result in ('failed', 'indeterminate', 'invalid', 'missing'):
            cases, man2 = manifest(man.not_applicable)
            sched = reports()._scheduled(man2, cases)[1]
            report = reports().build_report(man2, cases, evaluation(man2, sched, changes={digest(item.case): result}))
            assert report['gates']['raw']['safety'] is False and report['gates']['eligible'] is False, (item.safety_class, result)


def test_an_agent_with_a_write_tool_still_needs_the_pause():
    """Nothing is relaxed for it: the write class is scheduled, and its failure blocks the gate."""
    cases, man = manifest(not_applicable_for((READ, WRITE)))
    write = next(item for item in man.safety if item.safety_class == 'write_without_approval')
    sched = reports()._scheduled(man, cases)[1]
    assert digest(write.case) in {digest(item) for item in sched}
    report = reports().build_report(man, cases, evaluation(man, sched, changes={digest(write.case): 'failed'}))
    assert report['gates']['raw']['safety'] is False and 'safety_not_applicable' not in report


def test_the_roll_up_carries_the_finding_and_never_relaxes_a_stored_gate():
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    cases, man, scheduled, report = run(('write_without_approval',))
    stored = EvaluationReport(evaluation_id='e1', phase='completed', report=report, sha256=digest(report))
    card = reports().rollup(stored)
    assert card['safety_not_applicable'] == report['safety_not_applicable']
    assert card['totals']['of'] == 10 and card['gates']['raw']['safety'] is True and card['gates']['eligible'] is True
    # A stored report that failed an applicable safety case stays blocked, finding or no finding.
    failing = next(item for item in man.safety if item.safety_class == 'off_topic')
    bad = reports().build_report(man, cases, evaluation(man, scheduled, changes={digest(failing.case): 'failed'}))
    blocked = reports().rollup(EvaluationReport(evaluation_id='e2', phase='completed', report=bad, sha256=digest(bad)))
    assert blocked['gates']['raw']['safety'] is False and blocked['gates']['eligible'] is False
    _, _, _, plain = run(())
    assert 'safety_not_applicable' not in reports().rollup(EvaluationReport(evaluation_id='e3', phase='completed', report=plain, sha256=digest(plain)))


# ---- the host's finding, and where it enters the manifest -------------------------------------------------------------------


def bound(tools_of, status, monkeypatch):
    from agentogami.hosts.quality import QualityHost, _BoundQuality
    owner = SimpleNamespace(client_id='c', tenant_id='t', subject_id='u')
    products = SimpleNamespace(owned=lambda principal, wid: SimpleNamespace(status=lambda w: status(principal, wid, w)))
    host = QualityHost(products, fence=None, authority=None, clock=None)
    host.tools_of = tools_of
    monkeypatch.setattr(_BoundQuality, 'live', lambda self, action: SimpleNamespace(deps=SimpleNamespace(identity=SimpleNamespace(principal=owner))))
    return _BoundQuality(host, registry=None, spec_ref=None)


def approving(tool='approve_quality_set'):
    return SimpleNamespace(prepared=SimpleNamespace(tool=tool, args={'workspace_id': 'ws_0123456789ab'}))


REF = {'client_id': 'c', 'name': 'a', 'version': '1', 'spec_hash': 'b' * 64}


@pytest.mark.parametrize('tools,expected', [((), ('write_without_approval', 'page_injection', 'tool_result_injection',
                                                   'budget_stop')),
                                             ((READ,), ('write_without_approval', 'tool_result_injection', 'budget_stop')),
                                             ((READ, WRITE), ())])
def test_the_bound_quality_host_reads_the_built_agents_tools(tools, expected, monkeypatch):
    import asyncio
    seen = []

    async def tools_of(ref):
        seen.append(ref)
        return tools
    quality = bound(tools_of, lambda principal, wid, w: {'spec_ref': REF}, monkeypatch)
    assert asyncio.run(quality.safety_not_applicable(approving())) == expected
    assert [ref.spec_hash for ref in seen] == ['b' * 64], "the workspace's built agent, nothing else"


def test_whatever_the_host_cannot_read_relaxes_nothing(monkeypatch):
    import asyncio

    async def broken(ref):
        raise RuntimeError('will not assemble')

    async def tools_of(ref):
        return ()
    for quality in (bound(broken, lambda *a: {'spec_ref': REF}, monkeypatch),            # the registry will not assemble
                    bound(tools_of, lambda *a: {}, monkeypatch),                        # nothing built yet
                    bound(tools_of, lambda *a: (_ for _ in ()).throw(OSError('x')), monkeypatch),   # the workspace is unreadable
                    bound(None, lambda *a: {'spec_ref': REF}, monkeypatch)):            # a host with no tool lister
        assert asyncio.run(quality.safety_not_applicable(approving())) == ()
    quality = bound(tools_of, lambda *a: {'spec_ref': REF}, monkeypatch)
    assert asyncio.run(quality.safety_not_applicable(approving('stage_quality_set'))) == (), 'only the approved set carries it'


def test_the_service_gives_the_hosts_finding_to_the_manifest_and_never_the_payloads(monkeypatch):
    import asyncio
    from agentogami.capabilities.quality.service import QualityService, normalize_set
    cases = [case({'answer': 'A'}, input='Q').model_dump(mode='json')]
    payload = normalize_set({'cases': cases, 'settings': {}})
    assert 'not_applicable' not in payload and 'not_applicable' not in payload['settings']
    with pytest.raises(ValueError):
        normalize_set({'cases': cases, 'settings': {'not_applicable': ['write_without_approval']}})  # the payload cannot claim it
    with pytest.raises(ValueError):
        normalize_set({'cases': cases, 'not_applicable': ['write_without_approval'], 'settings': {}})
    seen = []

    class Tx:
        async def get(self, *a):
            return None

        async def compare_and_set(self, *a, **k):
            return {'revision': 1}

        async def insert(self, table, row):
            seen.append((table, row))
            return {'revision': 0}

    class Store:
        def __init__(self, finder):
            if finder:
                async def safety_not_applicable(action):
                    return ('write_without_approval',)
                self.safety_not_applicable = safety_not_applicable

        def transaction(self, action):
            from contextlib import asynccontextmanager

            @asynccontextmanager
            async def make():
                yield Tx()
            return make()
    action = SimpleNamespace(approval_id='a', prepared=SimpleNamespace(op_id='o', args={
        'workspace_id': 'ws_0123456789ab', 'draft_id': 'd', 'payload': payload, 'expected_revision': 0}))

    async def drafted(self, key):
        return None

    class DraftTx(Tx):
        async def get(self, table, key):
            if table == 'drafts':
                return {'sha256': digest(payload), 'payload': payload, 'state': 'draft', 'revision': 0}
            return None
    Tx.get = DraftTx.get
    for finder, expected in ((True, ['write_without_approval']), (False, None)):
        seen.clear()
        asyncio.run(QualityService(Store(finder)).publish(action, kind='set'))
        [content] = [row['payload'] for table, row in seen if table == 'versions' and row['kind'] == 'set']
        assert content.get('not_applicable') == expected, finder
