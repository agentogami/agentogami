"""T04.98k (P116): which self-test of a committed build is a re-check, decided by the host from stored records only.

Under the default standard rigour, a build that differs from the eligible build it replaced only by ADDED knowledge sources runs a
re-check; thorough rigour, any other change, a removed source, an ineligible predecessor or an unreadable record runs the whole set.
"""
import asyncio

from agentogami.capabilities.quality.models import digest, make_manifest, normalize_case
from agentogami.contracts import AgentSpec, SpecRef, SpecRejected


def case(expected, **changes):
    return normalize_case({'kind': 'question', 'expected': expected, 'difficulty': 'medium', 'source': 'knowledge',
                           'tile': 'knowledge', 'privacy': 'normal', **changes})

OLD = SpecRef(client_id='c1', name='ws_1', version='v1', spec_hash='sha256:old')
NEW = SpecRef(client_id='c1', name='ws_1', version='v2', spec_hash='sha256:new')
BASE = {'spec_version': 1, 'name': 'ws_1', 'version': 'v1', 'profile': 'assist', 'instructions': 'Answer from the library.',
        'models': {'main': {'model': 'anthropic:claude-x', 'max_output_tokens': 1024}},
        'capabilities': {'retrieval': {'index': 'docs', 'sources': ['src-1']}}}


def _spec(version='v2', sources=('src-1', 'src-2'), **changes):
    return {**BASE, 'version': version, **changes,
            'capabilities': {'retrieval': {'index': 'docs', 'sources': list(sources)}}}


def _manifest(spec, **changes):
    return {'spec_ref': NEW.model_dump(mode='json'), 'spec': spec,
            'knowledge_sources': [{'source_id': 'src-1', 'name': '01-overview.md'},
                                  {'source_id': 'src-2', 'name': '06-card-budgets.md'}], **changes}


def _set(count=30):
    cases = [case({'answer': f'Answer {i}'}, input=f'Question {i}', provenance=f'approved:{i}') for i in range(count)]
    cases.append(case({'answer': 'Budgets'}, input='Which ceilings?', provenance='06-card-budgets.md, criterion C1'))
    manifest = make_manifest(tuple(cases), settings={})
    return manifest, [*cases, *(item.case for item in manifest.safety)]


async def _unchanged(basis, source_ids):
    return False


async def _no_streak(basis):
    return 0


def _decide(manifest, *, eligible='eval-1', before=None, snapshot_error=False, earlier=((2, NEW), (1, OLD)), **hooks):
    from agentogami.hosts.quality_recheck import recheck_schedule
    set_manifest, scheduled = _set()
    seen = {}

    async def snapshot(ref):
        seen['snapshot'] = ref
        if snapshot_error:
            raise SpecRejected({'refusals': ['gone']})
        return AgentSpec.model_validate(before or BASE)

    async def eligible_report(ref):
        seen['basis'] = ref
        return eligible

    async def results():
        return {digest(item): 'passed' for item in scheduled}

    chosen, note = asyncio.run(recheck_schedule(manifest=manifest, scheduled=scheduled, set_manifest=set_manifest,
        earlier=earlier, snapshot=snapshot, eligible_report=eligible_report, results=results, **{'changed': _unchanged, 'streak': _no_streak, **hooks}))
    return scheduled, chosen, note, seen


def test_an_added_document_on_an_eligible_build_is_a_recheck_named_on_the_claim():
    scheduled, chosen, note, seen = _decide(_manifest(_spec()))
    assert seen['basis'] == OLD and seen['snapshot'] == OLD, 'the build it replaced, never the committed one'
    assert len(chosen) < len(scheduled)
    named = [item for item in chosen if item.provenance.startswith('06-card-budgets.md')]
    assert len(named) == 1, 'the case naming the added source runs'
    assert note.model_dump(mode='json') == {'reason': 'knowledge_added', 'basis_evaluation_id': 'eval-1',
        'basis_spec_hash': 'sha256:old', 'added_sources': ['06-card-budgets.md'], 'not_rerun': len(scheduled) - len(chosen)}


def test_thorough_rigour_any_other_change_or_an_unsure_record_runs_the_whole_set():
    whole = [
        _decide(_manifest(_spec(), self_test_rigour='thorough')),          # the client asked for thorough
        _decide(_manifest(_spec(instructions='Answer briefly.'))),         # an instruction changed too
        _decide(_manifest(_spec(sources=('src-2',)))),                     # a source removed
        _decide(_manifest(_spec()), eligible=None),                        # the build it replaced is not eligible on its own
        _decide(_manifest(_spec()), snapshot_error=True),                  # its spec cannot be read
        _decide(_manifest(_spec()), earlier=((2, NEW),)),                  # no earlier build
        _decide({'spec': _spec()}),                                        # a manifest without its SpecRef
    ]
    for scheduled, chosen, note, _ in whole:
        assert chosen == scheduled and note is None


def test_a_kept_source_whose_content_changed_since_the_basis_report_runs_the_whole_set():
    """Review of P116 (1): content can change under the same id (a P70 replacement, a page fetched again): the sources list is
    then unchanged for that id, but the basis report tested older text. A kept listed source fetched after the basis report
    completed (both from the database clock) is a changed document, never 'no change'."""
    asked = {}

    async def changed(basis, source_ids):
        asked['args'] = (basis, tuple(source_ids))
        return True
    scheduled, chosen, note, _ = _decide(_manifest(_spec()), changed=changed)
    assert chosen == scheduled and note is None
    assert asked['args'] == ('eval-1', ('src-1',)), 'the basis report and the sources the two builds share'

    scheduled, chosen, note, _ = _decide(_manifest(_spec()), changed=_unchanged)
    assert note is not None and len(chosen) < len(scheduled)


def test_two_rechecks_in_a_row_make_the_next_build_run_the_whole_set():
    """Review of P116 (5): the rotating sample alone is probabilistic, so a passing case could go un-run for ever. After
    MAX_CONSECUTIVE_RECHECKS (2) re-checks since the last whole-set run, the next build runs the whole set."""
    from agentogami.capabilities.quality.recheck import MAX_CONSECUTIVE_RECHECKS
    assert MAX_CONSECUTIVE_RECHECKS == 2
    seen = []

    def streak(count):
        async def read(basis):
            seen.append(basis)
            return count
        return read
    for count, whole in ((0, False), (1, False), (2, True), (3, True)):
        scheduled, chosen, note, _ = _decide(_manifest(_spec()), streak=streak(count))
        assert (chosen == scheduled and note is None) is whole, count
    assert set(seen) == {'eval-1'}, 'the streak ends at the basis report'


def test_the_streak_counts_the_unbroken_rechecks_that_end_at_the_basis_report():
    from agentogami.hosts.quality_recheck import consecutive_rechecks
    reports = {'e4': {'recheck': {'basis_evaluation_id': 'e3'}}, 'e3': {'recheck': {'basis_evaluation_id': 'e2'}},
               'e2': {'completed_at': 'whole set'}, 'e9': {'recheck': {'basis_evaluation_id': 'gone'}}}

    async def read(evaluation_id):
        return reports.get(evaluation_id)
    streak = {key: asyncio.run(consecutive_rechecks(read, key)) for key in ('e2', 'e3', 'e4', 'e9', 'missing')}
    assert streak['e2'] == 0 and streak['e3'] == 1 and streak['e4'] >= 2
    assert streak['e9'] >= 2 and streak['missing'] >= 2, 'a report that cannot be read is unsure: the whole set runs'


import pytest  # noqa: E402

from test_quality_driver import _driver_fixture, _no_deployment_judge, _target, brain_api_db  # noqa: E402,F401
from clients.brain.test_asgi_brain import brain_client  # noqa: E402,F401
from test_api import no_network  # noqa: E402,F401


@pytest.mark.postgres
def test_a_recheck_claim_runs_only_its_cases_through_the_real_starter_and_its_report_says_so(
        brain_api_db, brain_client, tmp_path, monkeypatch):
    """The host's re-check decision (stubbed here to keep one client case of three; the decision itself is tested above) is
    frozen in the claim, and the real starter, driver and report run and count only those cases, every safety case included."""
    import httpx
    from agentogami.capabilities.quality.recheck import Recheck
    from agentogami.hosts import quality_recheck
    from agentogami.testing.db import run_async
    from agentogami.testing.quality import CASE
    from test_brain_mounting_union import _serve
    from test_quality_starter import _published
    other = [{**CASE, 'input': f'Another question {i}.', 'provenance': f'approved:other-{i}'} for i in range(2)]
    seen = {}

    async def keep_first(*, manifest, scheduled, set_manifest, earlier, snapshot, eligible_report, results, changed, streak,
                         **focused):
        # None of 's focused re-check hooks (complete_report, committed_tested, named) nor 's `attempted` is
        # passed any more: the designer's own test is never a focused re-check; P116's knowledge re-check keeps its hooks
        assert focused == {}, sorted(focused)
        seen['earlier'] = earlier
        pack = {digest(item.case) for item in set_manifest.safety}
        chosen = [scheduled[0], *(item for item in scheduled if digest(item) in pack)]
        return chosen, Recheck(basis_evaluation_id='eval-basis', basis_spec_hash='sha256:basis',
                               added_sources=('06-card-budgets.md',), not_rerun=len(scheduled) - len(chosen))
    monkeypatch.setattr(quality_recheck, 'recheck_schedule', keep_first)
    config, client, products, wid, shared, source = _driver_fixture(
        brain_api_db, tmp_path, brain_client, cases=[CASE, *other], settings={})
    target = _target()

    async def scenario():
        from agentogami.hosts.quality_driver import QualityEvaluationDriver
        async with _serve(config, client, products, source) as (api, kernel):
            shared['kernel'] = kernel
            job = await _published(api, kernel, wid)
            assert seen['earlier'], 'the dispatched eval_run reads the builds before deciding'
            assert job.claim.recheck is not None and job.claim.recheck.not_rerun == 2
            # One client case and the two harmless safety cases (the attack classes are withheld at the default)
            assert len(job.claim.schedule) == 3, 'one client case and the safety cases that are sent'
            async with httpx.AsyncClient(transport=target) as http:
                report = await QualityEvaluationDriver(kernel, job, products=products).run(http_client=http)
            assert report.report['totals']['of'] == 3
            assert {row['id'] for row in report.report['cases']} == set(job.claim.schedule)
            assert report.report['recheck'] == job.claim.recheck.model_dump(mode='json')
    run_async(scenario())


def test_the_status_line_says_a_recheck_and_how_many_cases_it_did_not_run_again():
    """The brain reports from the status line only: a re-check must never read as the whole set passing."""
    from brain.phases import _evaluation_fact
    totals = {'passed': 15, 'failed': 0, 'undecided': 0, 'no_result': 0, 'invalid': 0, 'of': 15}
    base = {'evaluation_id': 'e2', 'phase': 'completed', 'totals': totals, 'platform_safety': 6,
            'go_live': {'met': True, 'missed': [], 'acceptable': [], 'accepted': []}}
    text = _evaluation_fact({**base, 'recheck': {'reason': 'knowledge_added', 'basis_evaluation_id': 'e1abcdef99',
        'basis_spec_hash': 'sha256:old', 'added_sources': ['06-card-budgets.md', '07-card-hitl.md'], 'not_rerun': 36}})
    assert ('A re-check after added knowledge (06-card-budgets.md, 07-card-hitl.md): 36 cases whose last result was a pass '
            'were not run again; the build before met the gate (evaluation e1abcdef).') in text, text
    assert text.index('re-check') < text.index('Test gates: met'), text
    assert 're-check' not in _evaluation_fact(base), 'a whole-set self-test reads as before'
