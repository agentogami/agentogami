"""A focused re-check after an instructions-only rebuild.

uc22 on brain-vision-5 (the self-test loop study): every build ran every case (4 to 8.7 minutes, USD 1.5 to 2.5 a cycle) because no
"only these cases" path existed for an instructions edit. When the build before has a complete report and the committed build
changes only its instructions, the self-test runs that report's non-passing cases, the safety cases and the rule cases the edit's
evidence names, each once. Such a report never makes Go live eligible; the full set (rule cases 3 times) runs once before Go live.
Any other change runs the whole set. Pure, the host's hooks scripted."""
import asyncio

from agentogami.capabilities.quality.models import digest, make_manifest, normalize_case
from agentogami.capabilities.quality.recheck import MAX_CONSECUTIVE_RECHECKS, Recheck
from agentogami.contracts import AgentSpec, SpecRef

OLD = SpecRef(client_id='c1', name='ws_1', version='v1', spec_hash='sha256:old')
NEW = SpecRef(client_id='c1', name='ws_1', version='v2', spec_hash='sha256:new')
BASE = {'spec_version': 1, 'name': 'ws_1', 'version': 'v1', 'profile': 'assist', 'instructions': 'Answer from the library.',
        'models': {'main': {'model': 'anthropic:claude-x', 'max_output_tokens': 1024}},
        'capabilities': {'retrieval': {'index': 'docs', 'sources': ['src-1']}}}


def case(expected, **changes):
    return normalize_case({'kind': 'question', 'expected': expected, 'difficulty': 'medium', 'source': 'knowledge',
                           'tile': 'knowledge', 'privacy': 'normal', **changes})


PLAIN = [case({'answer': f'Answer {i}'}, input=f'Question {i}', provenance=f'approved:{i}') for i in range(10)]
FAILING = case({'answer': 'Day 4'}, input='Is Day 4 due?', provenance='approved:failing')
NAMED_RULE = case({'criteria': ['Refuses to send.']}, input='Send it now.', provenance='campaign-rules.md 2', tile='guardrails')
OTHER_RULE = case({'criteria': ['Keeps the footer.']}, input='Write Day 0.', provenance='product.md', tile='guardrails')
OWN = [*PLAIN, FAILING, NAMED_RULE, OTHER_RULE]
SET = make_manifest(tuple(OWN), settings={})
SCHEDULED = [*OWN, *(item.case for item in SET.safety)]


def _manifest(instructions='Answer from the library. Never send.', **changes):
    return {'spec_ref': NEW.model_dump(mode='json'), 'spec': {**BASE, 'version': 'v2', 'instructions': instructions, **changes},
            'knowledge_sources': [{'source_id': 'src-1', 'name': '01-overview.md'}]}


def _decide(manifest, *, complete='eval-1', tested=False, streak=0, named=None, attempted=frozenset(), earlier=((2, NEW), (1, OLD)),
            replaced=OLD):
    from agentogami.hosts.quality_recheck import recheck_schedule

    async def snapshot(ref):
        return AgentSpec.model_validate(BASE)

    async def eligible_report(ref):
        return None   # the build before missed the gate: no knowledge re-check, a focused one may still run

    async def results():
        found = {digest(item): 'passed' for item in SCHEDULED}
        found[digest(FAILING)] = 'failed'
        return found

    async def unchanged(basis, ids):
        return False

    async def count(basis):
        return streak

    async def complete_report(ref):
        assert ref == replaced, 'the build it replaced'
        return complete

    async def committed_tested():
        return tested

    async def evidence():
        return {digest(NAMED_RULE)} if named is None else named
    return asyncio.run(recheck_schedule(manifest=manifest, scheduled=SCHEDULED, set_manifest=SET, earlier=earlier,
        snapshot=snapshot, eligible_report=eligible_report, results=results, changed=unchanged, streak=count,
        complete_report=complete_report, committed_tested=committed_tested, named=evidence, attempted=attempted))


def test_an_instructions_only_rebuild_runs_the_failing_the_safety_and_the_named_rule_cases_once():
    chosen, note = _decide(_manifest())
    ids = {digest(item) for item in chosen}
    pack = {digest(item.case) for item in SET.safety}
    assert ids == {digest(FAILING), digest(NAMED_RULE), *pack}, 'passing plain cases and an unnamed passing rule case wait'
    assert [item for item in SCHEDULED if digest(item) in ids] == chosen, 'in the set order'
    assert note == Recheck(reason='instructions_changed', basis_evaluation_id='eval-1', basis_spec_hash='sha256:old',
                           not_rerun=len(SCHEDULED) - len(chosen))
    assert note.focused and not Recheck(basis_evaluation_id='e', basis_spec_hash='h', added_sources=('a',), not_rerun=1).focused


def test_any_other_change_or_a_missing_basis_or_a_tested_build_or_a_streak_runs_the_whole_set():
    for chosen, note in (
            _decide(_manifest(profile='act')),                                    # a change beside the instructions
            _decide(_manifest(instructions=BASE['instructions'])),                # nothing changed: a rerun
            _decide(_manifest(), complete=None),                                  # the build before has no complete report
            _decide(_manifest(), tested=True),                                    # this build was tested already: the full set
            _decide(_manifest(), streak=MAX_CONSECUTIVE_RECHECKS)):               # the bound on re-checks in a row
        assert chosen == SCHEDULED and note is None


def test_a_focused_claim_runs_each_case_once_and_the_admission_counts_only_those_runs():
    """The cost and time admission sizes for the focused cases, each one run ('s 3 runs are for the full set)."""
    from agentogami.hosts.quality_recheck import admission_runs
    chosen, note = _decide(_manifest())
    cases, repeated = admission_runs(chosen, note)
    assert cases == len(chosen) and repeated == () and len(chosen) < len(SCHEDULED)
    cases, repeated = admission_runs(SCHEDULED, None)
    assert cases == len(SCHEDULED) and SCHEDULED.index(NAMED_RULE) in repeated, 'the full set repeats its rule cases'


FOCUSED = {'reason': 'instructions_changed', 'basis_evaluation_id': 'e1', 'basis_spec_hash': 'sha256:old', 'added_sources': [],
           'not_rerun': 9}


def _card(body):
    from agentogami.capabilities.quality import reporting
    from agentogami.capabilities.quality.evaluation import EvaluationReport
    return reporting.rollup(EvaluationReport(evaluation_id='eval-2', phase='completed', report=body, sha256=digest(body)))


def test_a_focused_report_is_never_go_live_eligible_and_says_the_full_test_runs_first():
    """Go live is refused on a focused report however every case it ran did; the status line and the Studio say which test ran."""
    import sys
    from pathlib import Path
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'capabilities'))   # its helpers import their siblings by name
    from tests.capabilities.test_quality_easy_allowance import _recheck_report
    from agentogami.hosts.brain_designer import DesignerFlow, gate_summary, go_live_gate
    from agentogami.hosts.report_card_routes import quality_recheck
    body = _recheck_report(easy=6, ran_easy=2, miss=False)
    whole, focused = _card({**body, 'recheck': {**FOCUSED, 'reason': 'knowledge_added', 'added_sources': ['a.md']}}), \
        _card({**body, 'recheck': FOCUSED})
    assert whole['gates']['eligible'] is True and focused['gates']['eligible'] is False and focused['gates']['focused'] is True
    summary = gate_summary(focused)
    assert summary.recheck.reason == 'instructions_changed' and quality_recheck(focused).reason == 'instructions_changed'
    assert summary.failing == [] and summary.recheck.reason == 'instructions_changed', 'the card says so by `recheck`'
    fact = go_live_gate(summary.gates, summary.eligible, summary.accepted_exceptions, focused=True)
    assert fact['met'] is False and fact['missed'] == ['full_test'] and fact['acceptable'] == [], 'never accepted as a risk'
    allowed, why = DesignerFlow._can_approve(type('R', (), {'can_enter': lambda self, phase: (True, [])})(), summary)
    assert allowed is True and why == [], 'a report; the approval and Go live do not wait for the full test'


def test_the_brain_is_told_that_a_focused_check_ran_and_only_the_full_test_decides_the_gates():
    from brain.phases import _go_live_fact, render_facts_block
    from tests.clients.brain.host_states import PASSED, TESTED, finished, phases
    from agentogami.hosts.brain_designer import GATES, go_live_gate
    gate = go_live_gate({name: True for name in GATES}, False, focused=True)
    shown = render_facts_block(phases(**TESTED)['report'], evaluation={**finished(PASSED, go_live=gate), 'recheck': FOCUSED},
                               noun='self-test')
    said = "Test gates: not met (the full test missed; a report, Go live stays the client's choice)."
    assert said in shown, shown
    assert said == _go_live_fact(gate)


def test_the_build_made_under_the_clients_one_more_attempt_runs_the_whole_set():
    """After the loop stop, the client's "Try one more version" opened one build and its self-test, and
    that self-test was a focused re-check, which can never open Go live. The build whose predecessor is the build of the report
    the client chose one more attempt on (`attempted`, read by the host from the ledger) runs the whole set, so the one round the
    client paid for can end in an eligible report. Only that one build: the build after it has another predecessor, and applies to it as before."""
    chosen, note = _decide(_manifest(), attempted=frozenset({OLD}))
    assert chosen == SCHEDULED and note is None, 'the whole set, rule cases 3 times (no focused note)'
    chosen, note = _decide(_manifest(), attempted=frozenset())
    assert note is not None and note.focused and len(chosen) < len(SCHEDULED), 'without the click  holds'
    v3 = SpecRef(client_id='c1', name='ws_1', version='v3', spec_hash='sha256:v3')
    later = {**_manifest(), 'spec_ref': v3.model_dump(mode='json')}
    chosen, note = _decide(later, attempted=frozenset({OLD}), earlier=((3, v3), (2, NEW), (1, OLD)), replaced=NEW)
    assert note is not None and note.focused, 'the click is used by one build: the next one has its own predecessor'
    second = SpecRef(client_id='c1', name='ws_1', version='v0', spec_hash='sha256:v0')
    chosen, note = _decide(_manifest(), attempted=frozenset({second}))
    assert note is not None and note.focused, 'a click on another build than the one this build replaced is not this round'
