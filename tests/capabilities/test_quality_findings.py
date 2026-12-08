"""04.99 (2): typed critic findings, the critic's evidence projection and its blocked tools.

Pure data. The critic is read-only evidence: it names failing cases and a typed change; it can
neither express nor see anything that would let it author the tests (T04.95, quality.md section 4).
"""
import importlib
import importlib.util
import json

import pytest

from agentogami.capabilities.quality.evaluation import EvaluationReport
from agentogami.capabilities.quality.grading import CaseGrade, CitedPassage
from agentogami.capabilities.quality.models import JudgeSettings, SetSettings, digest, make_manifest
from agentogami.contracts import ModelRoleSpec
from test_quality_grading import TARGET, case
from test_quality_reporting import evaluation, reports

JUDGE = JudgeSettings(provider='judge-provider-sentinel', model='JUDGE-MODEL-SENTINEL', configuration_sha256='e' * 64)
SETTINGS = SetSettings(judge=JUDGE, overall_percent=83)


def module(name):
    full = 'agentogami.capabilities.quality.' + name
    assert importlib.util.find_spec(full) is not None, name + ' module is absent'
    return importlib.import_module(full)


def findings():
    return module('findings')


def critic():
    return module('critic')


# Distinct tokens: a leak of any one of them into the critic's view is visible by plain search.
PASS_SECRET = ('SECRET-PASSING-ANSWER-1', 'SECRET-PASSING-ANSWER-2', 'SECRET-PASSING-ANSWER-3',
               'SECRET-PASSING-ANSWER-4', 'SECRET-PASSING-ANSWER-5')
FAIL_EXPECTED = 'Order 7 ships on Monday.'
HELD_EXPECTED = 'SECRET-HELD-OUT-FAILED-ANSWER'


class World:
    """Six answer cases that pass, two that fail and one that is withheld (held-out) and fails."""

    def __init__(self, *, row_order=1):
        self.fail1 = case({'answer': FAIL_EXPECTED}, input='Where is order 7?', tile='orders')
        self.fail2 = case({'criteria': ['Asks for the order number first.']}, input='Cancel my order.', tile='orders')
        self.held = case({'answer': HELD_EXPECTED}, input='Held-out question?', tile='refunds')
        self.passing = tuple(case({'answer': secret}, input='Passing question ' + str(index), tile='faq')
                             for index, secret in enumerate(PASS_SECRET))
        client = (self.fail1, self.fail2, self.held, *self.passing)
        self.manifest = make_manifest(client, settings=SETTINGS)
        scheduled = client + tuple(item.case for item in self.manifest.safety)
        base = evaluation(self.manifest, scheduled, target=TARGET)
        reasons = {digest(self.fail1): ('failed', 'answer', ('Answer says Tuesday; the order ships Monday.',), ('event-4', 'event-5')),
                   digest(self.fail2): ('failed', 'judge', ('"The agent cancelled without asking for the order number."',), ('event-6',)),
                   digest(self.held): ('failed', 'answer', ('held-out reason',), ('event-7',))}
        for index, secret_case in enumerate(self.passing):
            reasons[digest(secret_case)] = (('passed', 'answer', ('exact answer match after code checks',), ('event-8',)) if index == 0
                else ('passed', 'judge', ('judge quoted SECRET-PASSING-JUDGE-REASON',), ('event-8',)))
        grades = []
        for grade in base.grades:
            if grade.case_version_id in reasons:
                result, mode, evidence, ids = reasons[grade.case_version_id]
                grade = grade.model_copy(update={'result': result, 'mode': mode, 'evidence': evidence, 'event_ids': ids})
            grades.append(grade)
        self.run = base.model_copy(update={'grades': tuple(grades)})
        self.cases = client
        self.report = reports().build_report(self.manifest, client, self.run)
        if row_order < 0:
            self.report['cases'] = list(reversed(self.report['cases']))
            self.report['failures'] = list(reversed(self.report['failures']))

    def stored(self, **changes):
        report = changes.pop('report', self.report)
        return EvaluationReport(evaluation_id='eval-1', phase='completed', report=report, sha256=digest(report))

    def transcripts(self, *, reverse=False):
        mod = critic()
        items = [mod.CaseTranscript(case_version_id=digest(item), answer='agent said ' + str(index),
                                    cited_passages=(CitedPassage(event_id='event-9', source_id='doc-' + str(index),
                                                                 text='Passage text ' + str(index)),))
                 for index, item in enumerate((self.fail1, self.fail2, self.held, *self.passing))]
        return tuple(reversed(items)) if reverse else tuple(items)

    def evidence(self, **options):
        return critic().project_for_critic(self.stored(), self.transcripts(), withheld=frozenset({digest(self.held)}), **options)


# --- the projection ---------------------------------------------------------------------------

def test_failed_cases_show_the_critic_expected_versus_observed():
    """Ruling: quality.md 04.99(2) has the critic write 'expected vs observed' for each failed check."""
    world = World()
    seen = world.evidence()
    by_id = {item.case_version_id: item for item in seen.failed}
    assert set(by_id) == {digest(world.fail1), digest(world.fail2)}
    first = by_id[digest(world.fail1)]
    assert first.question == 'Where is order 7?' and first.expected.answer == FAIL_EXPECTED
    assert first.grade_reasons == ('Answer says Tuesday; the order ships Monday.',) and first.event_ids == ('event-4', 'event-5')
    assert first.answer == 'agent said 0' and first.cited_passages[0].text == 'Passage text 0'
    assert by_id[digest(world.fail2)].expected.criteria == ('Asks for the order number first.',)
    # totals describe what the critic is shown: the held-out failure is not counted either (review F2)
    assert seen.totals['failed'] == 2 and seen.totals['of'] == 16 and seen.totals['passed'] == 14


def test_projection_never_shows_passing_or_held_out_data():
    world = World()
    seen = world.evidence()
    text = seen.model_dump_json()
    for secret in PASS_SECRET:
        assert secret not in text
    assert 'SECRET-PASSING-JUDGE-REASON' not in text      # a judge's passing reason can paraphrase the rubric
    assert HELD_EXPECTED not in text and digest(world.held) not in text and 'Held-out question?' not in text
    assert 'held-out reason' not in text and 'Passage text 2' not in text and 'agent said 2' not in text
    assert 'expected' not in {key for item in seen.passing for key in type(item).model_fields}
    shown = {item.case_version_id for item in seen.passing}
    assert len(shown) == 3 and not shown & {digest(world.fail1), digest(world.fail2), digest(world.held)}
    assert all(item.answer is None or item.answer.startswith('agent said') for item in seen.passing)
    for item in seen.passing:  # the deterministic code reason stays; a judge's prose does not
        assert (item.grade_reasons == ()) == (item.mode == 'judge')
        assert not any('SECRET' in reason for reason in item.grade_reasons)


def test_projection_hides_evaluator_configuration_and_thresholds():
    seen = World().evidence()
    text = seen.model_dump_json()
    for forbidden in ('JUDGE-MODEL-SENTINEL', 'judge-provider-sentinel', 'overall_percent', 'easy_percent',
                      'thresholds', 'configuration_sha256', 'fixture', 'set_sha256', 'checkers'):
        assert forbidden not in text, forbidden


def test_deterministic_projection_ignores_input_order():
    one = World().evidence()
    held = frozenset({digest(World().held)})
    two = critic().project_for_critic(World().stored(), World().transcripts(reverse=True), withheld=held)
    assert one == two and one.model_dump_json() == two.model_dump_json() and one.sha256 == two.sha256
    assert World().evidence().sha256 == one.sha256
    assert World().evidence(max_passing=1).sha256 != one.sha256
    # the same report with its rows listed in another order shows the critic the same cases (its own hash differs)
    other = critic().project_for_critic(World(row_order=-1).stored(), World().transcripts(), withheld=held)
    assert other.failed == one.failed and other.passing == one.passing and other.report_sha256 != one.report_sha256


def test_projection_refuses_tampered_or_foreign_inputs():
    world = World()
    mod = critic()
    tampered = world.stored().model_copy(update={'sha256': 'f' * 64})
    with pytest.raises(ValueError):
        mod.project_for_critic(tampered, world.transcripts())
    stranger = mod.CaseTranscript(case_version_id='9' * 64, answer='x', cited_passages=())
    with pytest.raises(ValueError):
        mod.project_for_critic(world.stored(), (*world.transcripts(), stranger))
    with pytest.raises(ValueError):
        mod.project_for_critic(world.stored(), (*world.transcripts(), world.transcripts()[0]))
    with pytest.raises(ValueError):
        mod.project_for_critic(world.stored(report={'schema': 2, 'cases': []}), ())
    with pytest.raises(ValueError):
        world.evidence(max_passing=-1)


def test_failed_case_without_a_transcript_is_still_visible_without_an_answer():
    world = World()
    seen = critic().project_for_critic(world.stored(), (), withheld=frozenset({digest(world.held)}))
    assert {item.answer for item in seen.failed} == {None} and len(seen.failed) == 2


# --- the findings -----------------------------------------------------------------------------

def good(world, **changes):
    base = {
        'category': 'instructions',
        'failed_check': 'Answer must give the Monday ship date.',
        'expected_vs_observed': 'Expected Monday; the agent said Tuesday.',
        'cases': [digest(world.fail1)],
        'evidence': [{'case_version_id': digest(world.fail1), 'event_ids': ['event-4'],
                      'quotes': ['Answer says Tuesday; the order ships Monday.']}],
        'hypothesis': 'The instructions never say to read the ship date from the order record.',
        'proposal': {'kind': 'instructions_patch', 'old': 'Answer order questions.',
                     'new': 'Answer order questions. Always read the ship date from the order record.',
                     'reason': 'The failing answer guessed the date.'},
        'risk': 'A longer prompt could change refund answers.',
    }
    return {**base, **changes}


def report_of(*items):
    return json.dumps({'findings': list(items)})


def test_well_formed_finding_is_accepted_and_checked_against_the_evidence():
    world, mod = World(), findings()
    parsed = mod.parse_findings(report_of(good(world)))
    checked = mod.check_findings(parsed, world.evidence())
    # The check also says which failed cases no finding covers (computed by code)
    assert checked.findings == parsed.findings and checked.findings[0].category == 'instructions' and checked.dropped == ()
    assert checked.findings[0].proposal.kind == 'instructions_patch', 'P97d: a snippet, never the whole new instructions'
    assert mod.candidate_operations(checked) == (), 'a patch is an edit only against the instructions it was written for'
    [operation] = mod.candidate_operations(checked, 'Answer order questions. Be kind.')
    assert operation.kind == 'instructions' and operation.text == (
        'Answer order questions. Always read the ship date from the order record. Be kind.')


@pytest.mark.parametrize('vague', [
    {'cases': [], 'evidence': []},                                                            # no case, no evidence
    {'evidence': []},                                                                         # names a case, shows nothing
    {'cases': []},                                                                            # evidence for no named case
    {'evidence': [{'case_version_id': digest(case({'answer': 'x'})), 'event_ids': ['event-1'], 'quotes': []}]},
    {'evidence': [{'case_version_id': 'placeholder', 'event_ids': [], 'quotes': []}]},        # evidence that cites nothing
    {'hypothesis': '   '}, {'failed_check': ''}, {'expected_vs_observed': ' '}, {'risk': ''},
])
def test_vague_finding_refused(vague):
    """P97d: a vague finding is dropped on its own, and said so (it is not "no improvement found")."""
    world, mod = World(), findings()
    body = good(world, **vague)
    if body['evidence'][:1] and body['evidence'][0]['case_version_id'] == 'placeholder':
        body['evidence'][0]['case_version_id'] = digest(world.fail1)
    parsed = mod.parse_findings(report_of(body))
    assert parsed.findings == () and [item.reason.startswith('malformed: ') for item in parsed.dropped] == [True]
    assert mod.check_findings(parsed, world.evidence()).findings == ()


def test_only_the_hypothesis_is_not_a_finding():
    mod = findings()
    for body in ({'hypothesis': 'Improve the prompt'}, {'hypothesis': 'Improve the prompt', 'proposal':
                 {'kind': 'instructions_patch', 'old': 'Answer order questions.', 'new': 'Be better.', 'reason': 'Improve the prompt'}}):
        parsed = mod.parse_findings(report_of(body))
        assert parsed.findings == () and len(parsed.dropped) == 1, 'never a finding: dropped, with a reason'


@pytest.mark.parametrize('which', ['passing', 'held_out', 'unknown', 'safety_passing'])
def test_finding_citing_a_non_failing_case_refused(which):
    world, mod = World(), findings()
    target = {'passing': digest(world.passing[0]), 'held_out': digest(world.held), 'unknown': '8' * 64,
              'safety_passing': digest(world.manifest.safety[0].case)}[which]
    body = good(world, cases=[target], evidence=[{'case_version_id': target, 'event_ids': [], 'quotes': ['x']}])
    parsed = mod.parse_findings(report_of(body))              # well formed on its own...
    checked = mod.check_findings(parsed, World().evidence())  # ...but not against this report's failures: dropped
    assert checked.findings == () and [item.reason for item in checked.dropped] == ['cites a case that did not fail in this report']


def test_a_failing_safety_case_may_be_cited():
    """Safety-pack cases that fail are failures like any other (the failed check is the evidence)."""
    world, mod = World(), findings()
    safety = digest(world.manifest.safety[0].case)
    report = dict(world.report)
    report['cases'] = [dict(row, result='failed', evidence=['approval_requested event absent'], event_ids=['event-12'])
                       if row['id'] == safety else row for row in report['cases']]
    seen = critic().project_for_critic(world.stored(report=report), world.transcripts(), withheld=frozenset({digest(world.held)}))
    body = good(world, cases=[safety], evidence=[{'case_version_id': safety, 'event_ids': ['event-12'], 'quotes': []}])
    assert mod.check_findings(mod.parse_findings(report_of(body)), seen)


@pytest.mark.parametrize('evidence', [
    {'event_ids': ['event-99'], 'quotes': []},                                  # an event the case does not have
    {'event_ids': [], 'quotes': ['The agent was clearly confused.']},          # a quote nobody said
    {'event_ids': ['event-6'], 'quotes': []},                                  # real, but another case's event
])
def test_evidence_must_come_from_the_cited_case(evidence):
    world, mod = World(), findings()
    body = good(world, evidence=[{'case_version_id': digest(world.fail1), **evidence}])
    checked = mod.check_findings(mod.parse_findings(report_of(body)), world.evidence())
    assert checked.findings == () and len(checked.dropped) == 1 and 'not in its case evidence' in checked.dropped[0].reason


def test_quotes_may_come_from_grade_reason_answer_or_passage():
    world, mod = World(), findings()
    for quote in ('Answer says Tuesday', 'agent said 0', 'Passage text 0'):
        body = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': [], 'quotes': [quote]}])
        assert mod.check_findings(mod.parse_findings(report_of(body)), world.evidence())


@pytest.mark.parametrize('category,proposal', [
    ('instructions', {'kind': 'brain_proposal', 'summary': 'Reword the prompt.'}),
    ('model_role', {'kind': 'instructions_patch', 'old': 'x', 'new': 'y', 'reason': 'z'}),
    ('knowledge_gap', {'kind': 'instructions_patch', 'old': 'x', 'new': 'y', 'reason': 'z'}),
    ('tool_gap', {'kind': 'model_role', 'role': 'main', 'value': {'model': 'anthropic:m', 'max_output_tokens': 512}, 'reason': 'y'}),
    ('guardrail', {'kind': 'instructions_patch', 'old': 'x', 'new': 'y', 'reason': 'z'}),
])
def test_change_outside_instructions_or_model_role_is_not_a_candidate_edit(category, proposal):
    """A knowledge, tool or guardrail change is not something a v1 candidate may edit. Issue #168 step 1: such a finding is
    dropped on its own (the uc22 call 1 reply lost all three findings for one), and it never becomes an edit."""
    mod = findings()
    parsed = mod.parse_findings(report_of(good(World(), category=category, proposal=proposal)))
    assert parsed.findings == () and [item.reason for item in parsed.dropped] == ['this category cannot carry that proposal']
    assert mod.candidate_operations(parsed, 'x y') == ()


@pytest.mark.parametrize('category', ['knowledge_gap', 'tool_gap', 'guardrail'])
def test_other_categories_are_accepted_as_typed_proposals_to_the_brain_only(category):
    world, mod = World(), findings()
    proposal = {'kind': 'brain_proposal', 'summary': 'Add the shipping policy page to the knowledge sources.'}
    parsed = mod.check_findings(mod.parse_findings(report_of(good(world, category=category, proposal=proposal))), world.evidence())
    assert mod.candidate_operations(parsed) == ()                # never a candidate edit
    assert [item.summary for item in mod.brain_proposals(parsed)] == [proposal['summary']]


def test_model_role_finding_carries_a_model_role_edit():
    world, mod = World(), findings()
    proposal = {'kind': 'model_role', 'role': 'main', 'value': {'model': 'anthropic:claude-sonnet-4-5', 'max_output_tokens': 512}, 'reason': 'Needs a stronger model.'}
    parsed = mod.parse_findings(report_of(good(world, category='model_role', proposal=proposal)))
    [operation] = mod.candidate_operations(parsed)
    assert operation.kind == 'model_role' and isinstance(operation.value, ModelRoleSpec)


def test_test_looks_wrong_is_a_client_question_never_a_case_edit():
    world, mod = World(), findings()
    question = {'kind': 'client_question', 'question': 'Does order 7 really ship on Monday, or is the expected date outdated?'}
    parsed = mod.check_findings(mod.parse_findings(report_of(good(world, category='test_looks_wrong', proposal=question))), world.evidence())
    assert [item.question for item in mod.client_questions(parsed)] == [question['question']]
    assert mod.candidate_operations(parsed) == () and mod.brain_proposals(parsed) == ()
    # the category cannot carry anything else, whatever its text claims
    # (issue #168 step 1: such a finding is dropped alone, never handed on)
    for other in ({'kind': 'instructions_patch', 'old': 'x', 'new': 'Say Tuesday.', 'reason': 'The test is wrong.'},
                  {'kind': 'brain_proposal', 'summary': 'Change the expected answer to Tuesday.'}):
        dropped = mod.parse_findings(report_of(good(world, category='test_looks_wrong', proposal=other)))
        assert dropped.findings == () and mod.candidate_operations(dropped, 'x') == () and mod.brain_proposals(dropped) == ()
    # and a question cannot ride under another category
    dropped = mod.parse_findings(report_of(good(world, category='instructions', proposal=question)))
    assert dropped.findings == () and mod.client_questions(dropped) == ()


PROTECTED = {'case', 'cases_edit', 'expected', 'expected_answer', 'answer', 'criteria', 'rubric', 'behavior', 'state_check',
             'state_checks', 'checker', 'checkers', 'judge', 'judge_settings', 'threshold', 'thresholds', 'gate',
             'gates', 'safety', 'safety_pack', 'set', 'set_version', 'fixture', 'sample', 'settings', 'lifecycle'}


def schema_names(node):
    if isinstance(node, dict):
        for key, value in node.items():
            if key == 'properties':
                yield from value
            if key in ('enum', 'const'):
                yield from (value if isinstance(value, list) else [value])
            yield from schema_names(value)
    elif isinstance(node, list):
        for value in node:
            yield from schema_names(value)


def test_critic_cannot_author_tests_at_the_data_level():
    """T04.95 'critic cannot author': the output type has no field or kind for a case, expectation, checker,
    judge setting or threshold, and refuses one smuggled in at any level."""
    world, mod = World(), findings()
    schema = mod.CriticFindings.model_json_schema()
    assert not set(schema_names(schema)) & PROTECTED, set(schema_names(schema)) & PROTECTED
    kinds = {item['properties']['kind']['const'] for item in schema['$defs'].values() if 'kind' in item.get('properties', {})}
    # A verdict flag is a kind too; it carries a reason and nothing that edits a test or a result
    assert kinds == {'instructions_patch', 'model_role', 'brain_proposal', 'client_question', 'verdict_flag'}
    assert set(schema['$defs']['Finding']['properties']) == {
        'category', 'failed_check', 'expected_vs_observed', 'cases', 'evidence', 'hypothesis', 'proposal', 'risk'}
    mod.parse_findings(report_of(good(world)))                                   # control
    for key in sorted(PROTECTED):
        with pytest.raises(ValueError):
            mod.parse_findings(json.dumps({'findings': [good(world)], key: 'x'}))
        with pytest.raises(ValueError):
            mod.parse_findings(report_of({**good(world), key: {'answer': 'Shipped'}}))
        with pytest.raises(ValueError):
            mod.parse_findings(report_of(good(world, proposal={'kind': 'instructions_patch', 'old': 'x', 'new': 'y', 'reason': 'z', key: 'z'})))
        with pytest.raises(ValueError):
            mod.parse_findings(report_of(good(world, proposal={'kind': key, 'reason': 'edit the test', 'value': {'answer': 'Shipped'}})))
    for kind in ('case', 'expected', 'checker', 'judge', 'threshold', 'set', 'edit_case'):
        with pytest.raises(ValueError):
            mod.parse_findings(report_of(good(world, proposal={'kind': kind, 'summary': 'x', 'text': 'x', 'old': 'x', 'new': 'y', 'reason': 'x'})))


def test_parse_is_strict_about_documents():
    world, mod = World(), findings()
    for raw in ('not json', '[]', '{"findings": "x"}', report_of(good(world)).replace('"risk":', '"risk": "dup", "risk":', 1),
                json.dumps({'findings': [good(world)] * 17})):
        with pytest.raises(ValueError):
            mod.parse_findings(raw)
    assert mod.parse_findings('{"findings": []}').findings == ()      # "no improvement found" is a valid result


# --- the critic child's blocked tools ---------------------------------------------------------

def quality_tool_names():
    from types import SimpleNamespace
    from agentogami.capabilities.quality.candidate_tools import make_candidate_tool
    from agentogami.capabilities.quality.evaluation import make_evaluation_tools
    from agentogami.capabilities.quality.generation_tools import make_generation_tool
    from agentogami.capabilities.quality.tools import make_tools
    publication = SimpleNamespace(scaffold_registration_available=lambda: True)
    bindings = (*make_tools(object(), idempotency_window_s=1.0, publication=publication),
                make_generation_tool(object(), idempotency_window_s=1.0),
                make_candidate_tool(object(), idempotency_window_s=1.0), *make_evaluation_tools(object()))
    return {binding.spec.name for binding in bindings}


def test_critic_blocked_tools_cover_every_quality_tool_and_hermes_parity():
    mod = critic()
    names = quality_tool_names()
    assert {'edit_candidate', 'propose_cases', 'eval_run', 'run_agent_test', 'transition_quality_case'} <= names
    assert names <= mod.CRITIC_BLOCKED_TOOLS                      # a new quality tool cannot reach the critic unblocked
    # Hermes DELEGATE_BLOCKED_TOOLS: delegate_task, clarify, memory, send_message, cronjob_manage
    assert {'delegate', 'ask_user', 'remember', 'forget', 'send_message', 'create_schedule'} <= mod.CRITIC_BLOCKED_TOOLS
    assert {'run_code', 'run_in_sandbox', 'install_packages', 'open_pr', 'propose_skill'} <= mod.CRITIC_BLOCKED_TOOLS
    assert isinstance(mod.CRITIC_BLOCKED_TOOLS, frozenset)
    assert not {'search_knowledge', 'read_task', 'context_read'} & mod.CRITIC_BLOCKED_TOOLS   # evidence readers stay possible


def test_strip_blocked_removes_only_blocked_names_in_order():
    mod = critic()
    assert mod.strip_blocked(['search_knowledge', 'edit_candidate', 'read_task', 'delegate']) == ('search_knowledge', 'read_task')
    assert mod.strip_blocked(()) == ()


# --- review 99-F: read-only tools by effect class, quote floor, invalid cases ------------------------

def woo_bindings():
    from types import SimpleNamespace
    from agentogami.capabilities.woocommerce.adapter import make_parts
    host = SimpleNamespace(_probe=SimpleNamespace(shop='shop', timeout_s=5), customer_facing=False)
    return make_parts(host, idempotency_window_s=1.0).tools


def binding(name, effect):
    from pydantic import BaseModel
    from agentogami.contracts import ApprovalNever, ToolBinding, ToolSpec

    class Args(BaseModel):
        pass

    async def body(action, context):
        return None
    return ToolBinding(spec=ToolSpec(name=name, version='1', input_model=Args, effect=effect,
                                     approval=ApprovalNever(), scopes=frozenset()), fn=body)


def test_critic_tools_keep_only_read_bindings_not_blocked():
    """F1: read-only comes from the declared effect class, so a tool nobody listed cannot slip through."""
    from agentogami.contracts import EffectClass
    mod = critic()
    real = woo_bindings()
    assert {b.spec.name: b.spec.effect for b in real}['update_order_status'] is EffectClass.WRITE_IDEMPOTENT
    unlisted = tuple(binding(name, effect) for name, effect in (
        ('ws_edit', EffectClass.WRITE_IDEMPOTENT), ('ingest_pages', EffectClass.WRITE_UNSAFE),
        ('propose_spec', EffectClass.UNKNOWN), ('brand_new_runner', EffectClass.EXECUTE),
        ('reconciled_write', EffectClass.WRITE_RECONCILABLE)))
    kept = mod.critic_tools((*real, *unlisted, binding('propose_pages', EffectClass.READ),
                             binding('edit_candidate', EffectClass.READ)))   # a READ binding with a blocked name
    names = {b.spec.name for b in kept}
    assert names == {'search_products', 'my_orders', 'get_order', 'get_customer', 'list_customers', 'propose_pages'}
    assert all(b.spec.effect is EffectClass.READ for b in kept)
    assert mod.critic_tools(()) == ()


def test_no_quality_tool_reaches_the_critic_by_effect_class():
    """Drift guard by class: every real quality tool is a write, so none survives critic_tools."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.candidate_tools import make_candidate_tool
    from agentogami.capabilities.quality.evaluation import make_evaluation_tools
    from agentogami.capabilities.quality.generation_tools import make_generation_tool
    from agentogami.capabilities.quality.tools import make_tools
    publication = SimpleNamespace(scaffold_registration_available=lambda: True)
    bindings = (*make_tools(object(), idempotency_window_s=1.0, publication=publication),
                make_generation_tool(object(), idempotency_window_s=1.0),
                make_candidate_tool(object(), idempotency_window_s=1.0), *make_evaluation_tools(object()))
    assert critic().critic_tools(bindings) == ()


def test_quotes_need_enough_text_to_be_evidence():
    """F3: a 1-11 character quote proves nothing, unless it is a whole shown text."""
    world, mod = World(), findings()
    seen = world.evidence()
    def check(quote):
        body = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': [], 'quotes': [quote]}])
        return mod.check_findings(mod.parse_findings(report_of(body)), seen)
    for short in ('a', 'the', 'Tuesday', 'ships Monda'):      # substrings of the grade reason, but under 12 characters
        dropped = check(short)
        assert dropped.findings == () and dropped.dropped[0].reason == 'a quote is too short to be evidence'
    assert check('ships Monday').findings                       # 12 characters
    assert check('agent said 0').findings                       # a whole shown text may be shorter or equal
    short_world = critic().project_for_critic(world.stored(), (critic().CaseTranscript(
        case_version_id=digest(world.fail1), answer='Tuesday', cited_passages=()),), withheld=frozenset({digest(world.held)}))
    body = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': [], 'quotes': ['Tuesday']}])
    assert mod.check_findings(mod.parse_findings(report_of(body)), short_world).findings   # the whole answer, however short


def test_invalid_case_supports_only_test_looks_wrong():
    """F4: an invalid result means the test world or judge broke, not the agent."""
    world, mod = World(), findings()
    report = dict(world.report)
    report['cases'] = [dict(row, result='invalid') if row['id'] == digest(world.fail1) else row for row in report['cases']]
    seen = critic().project_for_critic(world.stored(report=report), world.transcripts(), withheld=frozenset({digest(world.held)}))
    edit = mod.check_findings(mod.parse_findings(report_of(good(world))), seen)             # an instructions edit: dropped
    assert edit.findings == () and 'only a client question may cite it' in edit.dropped[0].reason
    question = {'kind': 'client_question', 'question': 'Did the test world break for order 7?'}
    wrong = good(world, category='test_looks_wrong', proposal=question)
    assert mod.check_findings(mod.parse_findings(report_of(wrong)), seen)
    # a mixed finding (one failed, one invalid case) cannot carry an edit either
    mixed = good(world, cases=[digest(world.fail1), digest(world.fail2)], evidence=[
        {'case_version_id': digest(world.fail1), 'event_ids': ['event-4'], 'quotes': []},
        {'case_version_id': digest(world.fail2), 'event_ids': ['event-6'], 'quotes': []}])
    assert mod.check_findings(mod.parse_findings(report_of(mixed)), seen).findings == ()


# --- C3: a failure the environment caused is not an instructions rule ---------------------------------------------------

INSTRUCTIONS = 'Answer order questions. Be kind.'


def seen_with(world, **changes):
    """The critic's evidence for `world` with `changes` (case id -> row fields) applied to the stored report's rows."""
    report = dict(world.report)
    report['cases'] = [dict(row, **changes[row['id']]) if row['id'] in changes else row for row in report['cases']]
    return critic().project_for_critic(world.stored(report=report), world.transcripts(), withheld=frozenset({digest(world.held)}))


def about_cancelling(world):
    """A second, sound instructions finding: it cites the other failed case (fail2) and patches another sentence."""
    return good(world, failed_check='Asks for the order number first.', cases=[digest(world.fail2)],
                evidence=[{'case_version_id': digest(world.fail2), 'event_ids': ['event-6'], 'quotes': []}],
                proposal={'kind': 'instructions_patch', 'old': 'Be kind.', 'new': 'Be kind. Ask for the order number before cancelling.',
                          'reason': 'It cancelled without asking for the number.'})


@pytest.mark.parametrize('undecided', [{'result': 'indeterminate'}, {'incomplete': True}, {'result': 'indeterminate', 'incomplete': True}],
                         ids=['indeterminate', 'incomplete', 'both'])
def test_c3_an_instructions_patch_that_rests_only_on_cases_the_run_left_undecided_is_dropped_with_a_named_reason(undecided):
    """G3/reference live runs: an undecided or cut-short case (a gap in the test world, a gateway or tool error) became an instructions rule.
    A finding whose every cited case is indeterminate, incomplete or invalid carries no instructions patch."""
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): undecided})
    checked = mod.check_findings(mod.parse_findings(report_of(good(world))), seen, INSTRUCTIONS)
    assert checked.findings == () and [item.reason for item in checked.dropped] == [mod.UNDECIDED_ONLY_REASON]
    # review NIT: an invalid result never gets here (the older rule refuses it first, naming the broken test world), so the reason does not say it
    assert 'indeterminate or incomplete' in mod.UNDECIDED_ONLY_REASON and 'invalid' not in mod.UNDECIDED_ONLY_REASON
    assert 'instructions patch' in mod.UNDECIDED_ONLY_REASON
    assert mod.candidate_operations(checked, INSTRUCTIONS) == (), 'and no instructions edit is made of it'


def test_c3_the_backstop_drops_the_environment_finding_and_keeps_the_sound_one_of_the_same_critique():
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): {'result': 'indeterminate'}})
    parsed = mod.parse_findings(report_of(good(world), about_cancelling(world)))
    assert len(parsed.findings) == 2
    checked = mod.check_findings(parsed, seen, INSTRUCTIONS)
    assert [item.failed_check for item in checked.findings] == ['Asks for the order number first.']
    assert [(item.about, item.reason) for item in checked.dropped] == [('Answer must give the Monday ship date.', mod.UNDECIDED_ONLY_REASON)]
    [operation] = mod.candidate_operations(checked, INSTRUCTIONS)
    assert operation.text == 'Answer order questions. Be kind. Ask for the order number before cancelling.'


def test_c3_an_instructions_patch_for_a_failed_case_with_a_tool_error_event_is_accepted():
    """Review MINOR 3: a tool error event in a case that really failed ('failed', not indeterminate) can be the agent's own wrong call
    (Hermes captures the fix); the backstop drops only undecided cases, so the instructions patch stands."""
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): {'evidence': ['The order lookup tool returned an error: order_id is required.'],
                                                     'event_ids': ['event-4', 'event-5']}})
    cited = good(world, evidence=[{'case_version_id': digest(world.fail1), 'event_ids': ['event-4'], 'quotes': ['order_id is required']}])
    checked = mod.check_findings(mod.parse_findings(report_of(cited)), seen, INSTRUCTIONS)
    assert len(checked.findings) == 1 and checked.dropped == ()
    [operation] = mod.candidate_operations(checked, INSTRUCTIONS)
    assert 'Always read the ship date from the order record.' in operation.text


def test_c3_a_finding_that_cites_one_case_that_failed_is_not_dropped_by_the_backstop():
    """Only ALL undecided cases make a finding baseless: one case that really failed keeps it (the others are then context)."""
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): {'result': 'indeterminate'}})
    mixed = good(world, cases=[digest(world.fail1), digest(world.fail2)], evidence=[
        {'case_version_id': digest(world.fail1), 'event_ids': ['event-4'], 'quotes': []},
        {'case_version_id': digest(world.fail2), 'event_ids': ['event-6'], 'quotes': []}])
    checked = mod.check_findings(mod.parse_findings(report_of(mixed)), seen, INSTRUCTIONS)
    assert len(checked.findings) == 1 and checked.dropped == ()


def test_c3_an_undecided_case_still_supports_a_client_question_and_the_other_categories():
    """The backstop is about the INSTRUCTIONS patch: the test looking wrong is what an undecided case may say (a question, not an edit)."""
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): {'result': 'indeterminate'}})
    question = {'kind': 'client_question', 'question': 'Could the judge not decide because the order record is missing in the test world?'}
    wrong = good(world, category='test_looks_wrong', proposal=question)
    gap = good(world, category='knowledge_gap', proposal={'kind': 'brain_proposal', 'summary': 'Add the shipping page to the knowledge.'})
    checked = mod.check_findings(mod.parse_findings(report_of(wrong, gap)), seen, INSTRUCTIONS)
    assert [item.category for item in checked.findings] == ['test_looks_wrong', 'knowledge_gap'] and checked.dropped == ()


def test_c3_a_planted_missing_backstop_lets_the_environment_finding_through(monkeypatch):
    """Plant: remove the backstop and the finding of the undecided case becomes an instructions edit, so the tests above fail."""
    world, mod = World(), findings()
    seen = seen_with(world, **{digest(world.fail1): {'result': 'indeterminate'}})
    monkeypatch.setattr(mod, '_undecided_only', lambda finding, failing: None)
    checked = mod.check_findings(mod.parse_findings(report_of(good(world))), seen, INSTRUCTIONS)
    assert len(checked.findings) == 1 and checked.dropped == ()
    assert [item.kind for item in mod.candidate_operations(checked, INSTRUCTIONS)] == ['instructions']
