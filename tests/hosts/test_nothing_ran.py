"""A self-test where no case could run is never told as "0 of N passed".

Build 1 had memory ("shared notes"); the test world cannot build an agent with it, so all 16 cases were `invalid` and marked
`could_not_run`, and the brain told the client "The first self-test finished with 0 of 16 passed", the project record's
own words ("Self-test: 0 of 16 passed", "Self-test of build v1 finished: 0 of 16 passed."). Now (1) the brain's facts, the project
record and the design-phases line lead with one fixed sentence that nothing ran and why; (2) the Next move says so and forbids the
"0 of N passed" reading; (3) the design operation that adds a part the test world cannot build says, before the build, that the
self-test cannot run this agent's cases and what the client's options are. No database, no model.
"""
from datetime import datetime, timezone

from agentogami.hosts.quality_evidence import CANNOT_BUILD_LINE, nothing_ran

WHY = 'unsupported test world target or adapter: capability memory'
ROW = {'result': 'invalid', 'could_not_run': True, 'mode': 'checks', 'name': 'the export split',
       'evidence': [CANNOT_BUILD_LINE.format(why=WHY)]}
SENTENCE = ('None of the 16 cases could run in the test world, so none passed and none failed. Why: the test world cannot build '
            'this agent (unsupported test world target or adapter: capability memory); change the agent and build again. This '
            'self-test says nothing about the agent yet.')


def test_a_report_where_no_case_could_run_is_said_with_the_fixed_sentence_and_why():
    assert nothing_ran([ROW] * 16) == SENTENCE
    assert nothing_ran([ROW] * 15 + [{'result': 'failed', 'evidence': ['wrong total']}]) is None, 'one ran: the counts are true'
    assert nothing_ran([{**ROW, 'could_not_run': False}] * 3) is None, 'an ordinary invalid is not "could not run"'
    assert nothing_ran([]) is None


def test_the_project_record_never_says_0_of_n_passed_when_nothing_ran():
    """The live words came from here: the facts and the timeline the brain reads in PROJECT.md."""
    import brain.project_record as pr
    from agentogami.hosts.project_record import assemble
    ref = {'client_id': 'client', 'name': 'agent', 'version': 'v1', 'spec_hash': 'a' * 64}
    part = {'name': 'Nurture helper', 'purpose': 'Follow up webinar leads', 'confirmed': None, 'confirmed_at': None,
            'receipts': {'op-key-1': {'version': 1, 'spec_ref': ref}}, 'current_version': 1, 'current_ref': ref, 'delivered': [],
            'live': 'none', 'notes': pr.Notes(), 'legacy': pr.Legacy()}
    build = {'idempotency_key': 'op-key-1', 'approval_id': 'appr_1', 'status': 'consumed',
             'decided_at': datetime(2026, 11, 23, 23, 45, tzinfo=timezone.utc)}
    report = {'evaluation_id': 'eval_1', 'phase': 'completed', 'report': {'completed_at': '2026-11-23T23:50:00+00:00',
              'pins': {'agent_spec_ref': ref}, 'cases': [ROW] * 16}}
    facts, _, _ = assemble(part, [build], [report])
    [fact] = [item for item in facts.timeline if item.kind == 'selftest']
    assert fact.text == ('Self-test of build v1 finished: none of the 16 cases could run in the test world, so none passed and '
                         'none failed.')
    assert facts.self_test == ('none of the 16 cases could run in the test world, so none passed and none failed '
                               '(build v1, eval_1)')
    assert '0 of 16' not in pr.render_project(facts, pr.Notes(), pr.Legacy())


def test_the_design_phases_line_leads_with_the_sentence():
    from brain.phases import _evaluation_fact
    totals = {'passed': 0, 'failed': 0, 'undecided': 0, 'no_result': 0, 'invalid': 16, 'could_not_run': 16, 'of': 16}
    line = _evaluation_fact({'nothing_ran': SENTENCE, 'evaluation_id': 'eval_1', 'phase': 'completed', 'totals': totals,
                             'build_number': 1, 'platform_safety': 2})
    assert line.startswith('Self-test evaluation eval_1 of build v1: completed. ' + SENTENCE + ' Counts: no test was graded · 16 could not run'), line



def test_the_design_op_that_adds_memory_says_before_the_build_that_the_self_test_cannot_run_it():
    """The smallest honest form: a part the test world cannot build gets the fixed line in the op's result. the world has
    a memory of its own now (`world:<case session>`), so the example is memory's agent-wide notes, whose staff-approved writes
    the world still cannot run; a person's own memory is built and self-tested."""
    from types import SimpleNamespace
    from agentogami.hosts.quality_evidence import SELF_TEST_CANNOT_RUN, self_test_cannot_run, world_unsupported
    plain = SimpleNamespace(capabilities={'retrieval': {}, 'code_sandbox': {}}, skills=())
    noted = SimpleNamespace(capabilities={'memory': {'agent_notes': True}, 'code_sandbox': {}}, skills=())
    personal = SimpleNamespace(capabilities={'memory': {}, 'code_sandbox': {}}, skills=())
    assert world_unsupported(plain) == [] and self_test_cannot_run(plain) is None
    assert world_unsupported(personal) == [] and self_test_cannot_run(personal) is None   
    assert world_unsupported(noted) == ['capability memory with agent notes']
    assert self_test_cannot_run(noted) == SELF_TEST_CANNOT_RUN.format(parts='capability memory with agent notes')
    assert "cannot run this agent's cases" in self_test_cannot_run(noted)


def test_the_add_capability_op_carries_the_line_and_an_ordinary_one_does_not():
    """The real `apply_ops` on the brain's own deployment (as test_code_sandbox_task_controls drives it): adding memory, the live
    design, gives the batch the line the destination relays as `self_test` (with its agent notes; a person's own memory the
    world now builds); adding the code sandbox does not."""
    from test_code_sandbox_task_controls import WORDS, _draft, _validate
    from agentogami.hosts import brain_designer_ops as engine
    from agentogami.hosts.quality_evidence import SELF_TEST_CANNOT_RUN
    from brain import designer_ops as ops

    def added(capability, config=None):
        request = ops.OpsRequest.model_validate({'ops': [
            {'op': 'add_capability', 'capability': capability, 'config': config or {}, 'evidence': WORDS}]})
        return engine.apply_ops(_draft({}, profile='act'), request, validate=_validate())
    assert added('memory', {'agent_notes': True}).self_test == SELF_TEST_CANNOT_RUN.format(
        parts='capability memory with agent notes')
    assert added('memory').self_test is None   
    assert added('code_sandbox').self_test is None


def test_a_rerun_that_is_lost_again_never_promises_another_rerun():
    """Proof round 2 (2026-12-02, T3): every case's attempt and its one rerun were stopped before the first model request; both
    grades said "...; it reruns once", so the report read as if a rerun were still to come when it had already run (the journal
    allows one: quality_driver). A rerun's own `invalid` now says it was the rerun; a first attempt's still says it reruns once."""
    from types import SimpleNamespace
    from agentogami.capabilities.quality.evaluation import slot_retry
    from agentogami.hosts.quality_starter import QualityCaseStarter
    lost = 'evaluation run was interrupted before its attempt was recorded; it reruns once'
    for trial in (0, 1):
        first = object.__new__(QualityCaseStarter)
        first.visible, first.retry = SimpleNamespace(version_id='a' * 64), slot_retry(trial)
        assert first._invalid(lost).evidence == (lost,)
        again = object.__new__(QualityCaseStarter)
        again.visible, again.retry = SimpleNamespace(version_id='a' * 64), slot_retry(trial, 1)
        [said] = again._invalid(lost).evidence
        assert 'reruns once' not in said and said == ('evaluation run was interrupted before its attempt was recorded; this was '
                                                      'its one rerun, so the case has no result'), said
    # a reason that promises nothing is kept as it is
    again = object.__new__(QualityCaseStarter)
    again.visible, again.retry = SimpleNamespace(version_id='a' * 64), slot_retry(0, 1)
    assert again._invalid('evaluation was closed before this attempt started').evidence == (
        'evaluation was closed before this attempt started',)


def test_the_cannot_run_line_never_says_go_live_is_blocked():
    """Proof round 2 (2026-12-02, T2): the agent had a skill, which the test world cannot build, and this line told the designer
    "Go live stays blocked"; the designer told the client they "can't put it live here", while Studio offered Go live and it worked.
    The self-test is a report, never a condition, so the line says the agent can go live untested by the client's click."""
    from types import SimpleNamespace
    from agentogami.hosts.quality_evidence import self_test_cannot_run
    line = self_test_cannot_run(SimpleNamespace(capabilities={'retrieval': {}}, skills=('weekly-report',)))
    assert 'blocked' not in line and 'cannot be self-tested or put live' not in line, line
    assert 'can still go live untested' in line and "the client's click" in line, line
