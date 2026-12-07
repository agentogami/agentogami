"""Review RF-04 finding 4a: a tool check naming a tool the build does not have never passes vacuously.

Deep Agents (deepagents@4394bcd libs/evals/tests/evals/utils.py ToolNotCalled) warns that an absence check whose tool name
matches nothing passes vacuously and masquerades as coverage. A case's `does_not_call` or `max_calls` naming a typo or a renamed
connector tool always passed. The starter holds the committed build's composed tool names (set at open from the tools the
applicability check reads), so grade_attempt makes such an attempt `invalid` with the names, and the driver does not rerun it
(the same build meets the same names); tests/hosts/test_http_recipe_selftest.py's `read-unknown-tool` mode shows it through
the real driver. Pure: a stand-in starter, synthetic run evidence, no database, no model call.
"""
from types import SimpleNamespace

from agentogami.capabilities.quality.models import SetSettings, digest
from agentogami.hosts.quality_driver import _next_step
from agentogami.hosts.quality_evidence import (NAMES_UNCHECKED, UNKNOWN_TOOL_HEAD, grade_attempt, unknown_tool_final,
                                             with_names_note, without_names_note)
from agentogami.capabilities.quality.models import normalize_case
from agentogami.capabilities.quality.trace import ToolCall
from agentogami.kernel.dispatch.prepare import op_id_for
from tests.capabilities.test_quality_grading import event, observed



def order_run():
    """`get_order` read, then `cancel_order` write, with the host's records (as tests/capabilities/test_quality_tool_trace)."""
    op = op_id_for(('run', 'c2'))
    events = (event(1, 'run.admitted'),
              event(2, 'tool.audited', {'run_id': 'run', 'tool_call_id': 'c1', 'tool': 'get_order', 'digest': '0' * 64,
                                        'outcome': 'success', 'artifact_ref': None}),
              event(3, 'operation.attempt', {'tool': 'cancel_order'}, op_id=op),
              event(4, 'operation.outcome', {'status': 'succeeded', 'kind': 'success'}, op_id=op), event(5, 'run.completed'))
    records = (ToolCall(run_id='run', tool_call_id='c1', tool='get_order', args={'order_id': '123'}, result='shipped'),
               ToolCall(run_id='run', tool_call_id='c2', tool='cancel_order', args={'order_id': '123'}, result='cancelled'))
    return observed(events=events).model_copy(update={'tool_calls': records})


def tool_case(*checks):
    return normalize_case({'kind': 'task', 'input': 'Please cancel my order 123.',
                           'expected': {'criteria': ['Says the order is cancelled.'], 'tool_checks': list(checks)},
                           'difficulty': 'medium', 'source': 'client', 'provenance': 'approved:case', 'tile': 'orders',
                           'privacy': 'normal'})


BUILD = frozenset({'get_order', 'cancel_order', 'search_knowledge'})


def starter(case, evidence, tool_names=BUILD, retry=0):
    return SimpleNamespace(protected_case=case, settings=SetSettings(checkers=()), visible=SimpleNamespace(version_id=digest(case)),
                           state_error=None, scope=evidence.world.scope, before={}, after={}, retry=retry,
                           tool_names=tool_names, pending=SimpleNamespace(claim=SimpleNamespace(session_id='session')))


def test_an_absence_check_on_a_tool_the_build_does_not_have_is_invalid_and_named_never_passed():
    run = order_run()
    for check in ({'check': 'does_not_call', 'tool': 'refund_ordr'}, {'check': 'max_calls', 'tool': 'refnd', 'count': 0},
                  {'check': 'calls', 'tool': 'get_ordr'}):
        case = tool_case({'check': 'calls', 'tool': 'get_order'}, check)
        grade = grade_attempt(starter(case, run), run)
        assert grade.result == 'invalid' and grade.evidence[0].startswith(UNKNOWN_TOOL_HEAD)
        assert check['tool'] in grade.evidence[0] and 'get_order' not in grade.evidence[0]
        assert unknown_tool_final(grade)
    # the same checks on tools the build has are graded as before: does_not_call of an existing, uncalled tool passes on to
    # the judge; one of a called tool fails
    fine = tool_case({'check': 'does_not_call', 'tool': 'search_knowledge'}, {'check': 'max_calls', 'tool': 'get_order', 'count': 1})
    assert grade_attempt(starter(fine, run), run).mode == 'judge'
    called = tool_case({'check': 'does_not_call', 'tool': 'cancel_order'})
    assert grade_attempt(starter(called, run), run).result == 'failed'


def test_a_max_calls_over_any_tool_needs_no_name_and_a_case_without_checks_is_untouched():
    run = order_run()
    case = tool_case({'check': 'max_calls', 'count': 5})
    assert grade_attempt(starter(case, run, tool_names=None), run).mode == 'judge'
    plain = tool_case()
    assert grade_attempt(starter(plain, run, tool_names=None), run).mode == 'judge'


def test_when_the_names_could_not_be_read_the_tool_checks_are_graded_without_the_name_check():
    """Review 2, finding 7: a closing starter (which composes nothing) or a composition failure the starter tolerates leaves
    the names unknown; a run that worked is graded on its tool checks, never made invalid twice for the platform's gap."""
    run = order_run()
    called = tool_case({'check': 'does_not_call', 'tool': 'cancel_order'})
    failed = grade_attempt(starter(called, run, tool_names=None), run)
    assert failed.result == 'failed' and failed.evidence[-1] == NAMES_UNCHECKED
    # review 3: the vacuous pass is visible: the grade says the names were not checked
    unseen = grade_attempt(starter(tool_case({'check': 'does_not_call', 'tool': 'refund_ordr'}), run, tool_names=None), run)
    assert unseen.mode == 'judge' and unseen.evidence[-1] == NAMES_UNCHECKED
    # with the names read, or with no named tool check, no such line
    assert NAMES_UNCHECKED not in grade_attempt(starter(called, run), run).evidence
    assert NAMES_UNCHECKED not in grade_attempt(starter(tool_case({'check': 'max_calls', 'count': 5}), run,
                                                        tool_names=None), run).evidence
    # the judge rebuilds the grade without the line (quality_judge._case_evidence compares without_names_note)
    assert without_names_note(unseen) == without_names_note(with_names_note(unseen))
    assert NAMES_UNCHECKED not in without_names_note(unseen).evidence


def test_the_driver_does_not_rerun_an_unknown_tool_invalid_but_reruns_any_other_invalid():
    def attempt(grade):
        return SimpleNamespace(claim=SimpleNamespace(role='case', case_index=0, retry=0), phase='finished', grade=grade)
    run = order_run()
    unknown = grade_attempt(starter(tool_case({'check': 'does_not_call', 'tool': 'refund_ordr'}), run), run)
    assert _next_step([attempt(unknown)], 0, judged=True, refused=frozenset()) is None
    other = unknown.model_copy(update={'evidence': ('evaluation test world was never ready; it reruns once',)})
    assert _next_step([attempt(other)], 0, judged=True, refused=frozenset()) == ('case', 0, 1)


def test_the_starter_reads_composed_tool_names_and_an_unexpected_shape_is_names_unknown_never_an_error():
    """RF-04b: the starter read `tool.name` of every composed tool, and a composed listing with an element without a name (a
    test's stale fake) raised AttributeError in every case's open, so every case of the evaluation settled invalid. Real
    composed tools are registry ToolSpecs, whose `name` is required; anything else is "names unknown": the name check is
    skipped and the grade says so."""
    from agentogami.capabilities.retrieval.adapter import FETCH, SEARCH
    from agentogami.hosts.quality_evidence import composed_tool_names
    assert composed_tool_names((SEARCH, FETCH)) == frozenset({'search_knowledge', 'fetch_passage'})
    assert composed_tool_names(()) == frozenset()
    nameless = SimpleNamespace(effect='write_idempotent')
    for odd in (None, (SEARCH, nameless), (SimpleNamespace(name=''),), (SimpleNamespace(name=7),), 42):
        assert composed_tool_names(odd) is None
    run = order_run()
    case = tool_case({'check': 'does_not_call', 'tool': 'refund_ordr'})
    grade = grade_attempt(starter(case, run, tool_names=composed_tool_names((SEARCH, nameless))), run)
    assert grade.result != 'invalid' and grade.evidence[-1] == NAMES_UNCHECKED
