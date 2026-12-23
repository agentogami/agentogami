"""A tool call that failed inside a self-test case is named in the case's evidence.

Before, a read whose body raised became a `no_effect_failure` the model saw as `{"error": ...}` while the run went on
(kernel/dispatch/capability.py `failed_read`), and no grade looked at it: the report showed the case's result with no mark that
a call of its run failed, so neither the client nor the brain could see what to fix (live round 2: `list_knowledge` raised 29
times in one self-test, invisible).

Now each failed call the dispatch recorded (`tool.audited` with `no_effect_failure`, matched to the host's record of the call)
adds one line at the END of the case's evidence: the tool, the error's class and a bounded, redacted message read from the
return the platform stored for that call, never the call's arguments. The grade's result is unchanged (the case is annotated,
not failed or rerun): the first line, which every reader takes as the reason, stays the grade's own. Recorded by the engine from
what ran: the tool call records and the dispatch events, never the tested agent's words. A case with no failed call is
unchanged, and the judge path's rebuilt grade still matches the stored one.
"""
from types import SimpleNamespace

from quality_support import event, observed

from agentogami.capabilities.quality.grading import CaseGrade
from agentogami.capabilities.quality.models import SetSettings, digest, normalize_case
from agentogami.capabilities.quality.trace import ToolCall
from agentogami.hosts.quality_evidence import (MAX_TOOL_FAILURE_LINES, TOOL_FAILURE_HEAD, failed_tool_lines, grade_attempt,
                                             with_tool_failures, without_names_note)
from agentogami.kernel.dispatch.capability import failed_read

SECRET = 'sk-ant-' + 'api03-' + 'Q1w2E3r4T5y6U7i8O9p0A1s2'
CASE = normalize_case({'kind': 'task', 'input': 'Where is order A?', 'expected': {'answer': 'Order A is cancelled.'},
                       'difficulty': 'hard', 'source': 'client', 'provenance': 'approved:a', 'tile': 'orders',
                       'privacy': 'normal'})


def _starter(case=CASE):
    return SimpleNamespace(protected_case=case, settings=SetSettings(), visible=SimpleNamespace(version_id=digest(case)),
                           state_error=None, scope=None, before={}, after={},
                           pending=SimpleNamespace(claim=SimpleNamespace(session_id='session')))


def _failed_run(*calls):
    """A completed run whose calls (`(call id, tool, ToolOutcome, arguments)`) were each audited with the outcome's kind."""
    events, records = [event(1, 'run.admitted')], []
    for seq, (call_id, tool, outcome, args) in enumerate(calls, start=2):
        events.append(event(seq, 'tool.audited', {'tool': tool, 'tool_call_id': call_id, 'outcome': outcome.kind.value}))
        records.append(ToolCall(run_id='run', tool_call_id=call_id, tool=tool, args=args,
                                result=outcome.model_result if isinstance(outcome.model_result, str) else None))
    events.append(event(len(events) + 1, 'run.completed'))
    evidence = observed(events=tuple(events))
    return evidence.model_copy(update={'tool_calls': tuple(records)})


def _raised(message):
    return failed_read('lookup_order', RuntimeError(message))


def test_a_tool_that_raised_is_named_with_its_error_and_the_grade_is_otherwise_unchanged():
    clean = grade_attempt(_starter(), observed())
    evidence = _failed_run(('call-1', 'lookup_order', _raised('relation "quality_x.orders" does not exist'),
                            {'order_id': 'A-private-41'}))
    grade = grade_attempt(_starter(), evidence)
    assert grade.result == clean.result == 'passed', 'annotated, not failed: the agent answered correctly'
    assert grade.evidence[:len(clean.evidence)] == clean.evidence, 'the grade\'s own reason stays first'
    [line] = grade.evidence[len(clean.evidence):]
    assert line == TOOL_FAILURE_HEAD + 'lookup_order raised RuntimeError: relation "quality_x.orders" does not exist'
    assert 'A-private-41' not in line, 'never the call\'s arguments'


def test_the_attack_a_secret_in_the_exception_text_never_reaches_the_report():
    evidence = _failed_run(('call-1', 'lookup_order', _raised(f'auth failed with key {SECRET} for host db'), {}))
    grade = grade_attempt(_starter(), evidence)
    assert SECRET not in ' '.join(grade.evidence) and SECRET[:20] not in ' '.join(grade.evidence)
    assert grade.evidence[-1].startswith(TOOL_FAILURE_HEAD + 'lookup_order raised RuntimeError: auth failed with key ')


def test_a_long_message_is_bounded_and_many_failures_are_counted_not_listed():
    long = _failed_run(('call-1', 'lookup_order', _raised('x' * 5000), {}))
    [line] = failed_tool_lines(long)
    assert len(line) < 400 and line.endswith('…')
    many = _failed_run(*[(f'call-{n}', 'lookup_order', _raised(f'fault {n}'), {}) for n in range(MAX_TOOL_FAILURE_LINES + 3)])
    lines = failed_tool_lines(many)
    assert len(lines) == MAX_TOOL_FAILURE_LINES + 1
    assert lines[-1] == TOOL_FAILURE_HEAD + '3 more failed tool calls are not listed'


def test_a_failed_call_whose_return_is_not_the_platforms_error_is_named_without_a_message():
    """A connector's known failure, or a call whose return the host did not record: the tool and that it failed, nothing else."""
    from agentogami.contracts import OutcomeKind, ToolOutcome
    known = ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None, model_result='Order service said: closed today',
                        artifact_refs=(), usage=None)
    [line] = failed_tool_lines(_failed_run(('call-1', 'orders_api', known, {})))
    assert line == TOOL_FAILURE_HEAD + 'orders_api failed (no error detail recorded)'


def test_a_case_with_no_failed_call_is_unchanged_and_a_successful_call_is_not_named():
    from agentogami.contracts import ToolOutcome
    ok = ToolOutcome.success(model_result='{"status": "cancelled"}', receipt=None)
    plain = grade_attempt(_starter(), observed())
    assert grade_attempt(_starter(), _failed_run(('call-1', 'lookup_order', ok, {}))) == plain
    assert failed_tool_lines(observed()) == ()


def test_the_judge_path_compares_without_the_lines_and_adds_them_again():
    """quality_judge rebuilds the case attempt's grade from durable records and compares it with the stored one: the stored grade
    carries the failure lines, the rebuilt one does not, so the comparison strips them (`without_names_note`), and the judged grade
    gets them again (`with_tool_failures`)."""
    evidence = _failed_run(('call-1', 'lookup_order', _raised('boom'), {}))
    stored = grade_attempt(_starter(), evidence)
    from agentogami.capabilities.quality.grading import grade_case
    assert without_names_note(stored) == grade_case(CASE, evidence, settings=SetSettings())
    judged = CaseGrade(case_version_id='a' * 64, result='failed', mode='judge', evidence=('failed: "Names the order."',))
    again = with_tool_failures(judged, evidence)
    assert again.evidence == ('failed: "Names the order."', TOOL_FAILURE_HEAD + 'lookup_order raised RuntimeError: boom')
    assert with_tool_failures(again, evidence) == again, 'once'


def test_the_brains_facts_count_the_failed_calls_by_tool_from_the_report_lines():
    """hosts/brain.py `_latest_evaluation` adds `tool_failures` from the stored report's case lines (the count line is no tool)."""
    from agentogami.hosts.quality_evidence import tool_failure_counts
    from agentogami.contracts import OutcomeKind, ToolOutcome
    known = ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None, model_result='closed', artifact_refs=(), usage=None)
    lines = failed_tool_lines(_failed_run(*[(f'call-{n}', 'lookup_order', _raised('boom'), {}) for n in range(2)],
                                          ('call-9', 'orders_api', known, {})))
    many = failed_tool_lines(_failed_run(*[(f'call-{n}', 'lookup_order', _raised('x'), {}) for n in range(MAX_TOOL_FAILURE_LINES + 2)]))
    cases = [{'evidence': ['exact answer match after code checks', *lines]}, {'evidence': ['passed: "x"', *many]}, {}]
    assert tool_failure_counts(cases) == {'lookup_order': 2 + MAX_TOOL_FAILURE_LINES, 'orders_api': 1}


def test_d634_a_free_sql_failure_is_named_by_its_fixed_code_and_sqlstate():
    """follow-up: the brain tells "my query is wrong" (sql_statement_failed with its SQLSTATE) from "the database dropped"
    (database_unavailable) or "the login lacks a grant" (credential_grant_missing) without rebuilding for nothing. Only a fixed code
    and a five-character SQLSTATE are written; any other text in `error` is no detail."""
    import json
    from agentogami.contracts import OutcomeKind, ToolOutcome
    from agentogami.hosts.quality_evidence import tool_failure_counts

    def sql(error, **more):
        body = {'ok': False, 'error': error, 'rows': [], 'columns': [], 'capped': False, 'untrusted': True, **more}
        return ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None, model_result=json.dumps(body), artifact_refs=(),
                           usage=None)
    lines = failed_tool_lines(_failed_run(
        ('call-1', 'ask_database', sql('sql_statement_failed', sqlstate='42803'), {}),
        ('call-2', 'ask_database', sql('database_unavailable'), {}),
        ('call-3', 'ask_database', sql('credential_grant_missing'), {}),
        ('call-4', 'ask_database', sql('column "salary" of staff_salaries is 90000'), {}),
        ('call-5', 'ask_database', sql('sql_statement_failed', sqlstate='bad state with data'), {})))
    assert lines == tuple(TOOL_FAILURE_HEAD + line for line in (
        'ask_database failed with sql_statement_failed (SQLSTATE 42803)',
        'ask_database failed with database_unavailable',
        'ask_database failed with credential_grant_missing',
        'ask_database failed (no error detail recorded)',
        'ask_database failed with sql_statement_failed'))
    assert tool_failure_counts([{'evidence': list(lines)}]) == {'ask_database': 5}   # the brain's facts still count them


def test_a_failed_web_search_is_named_with_the_searchs_own_error():
    """A failed search returns `{"success": false, "error": <the platform's sentence>}`, not the failed-read shape, so the case said
    "no error detail recorded" and the reason was lost. Attack: the same shape from another tool is a connector's own text and stays
    out of the report, and a secret in a search's error is hidden."""
    import json
    from agentogami.contracts import OutcomeKind, ToolOutcome
    from agentogami.hosts.quality_evidence import tool_failure_counts

    def failed(error):
        return ToolOutcome(kind=OutcomeKind.NO_EFFECT_FAILURE, receipt=None, artifact_refs=(), usage=None,
                           model_result=json.dumps({'success': False, 'error': error}))
    lines = failed_tool_lines(_failed_run(('call-1', 'web_search', failed('Web search request failed'), {}),
                                          ('call-2', 'web_search', failed(f'refused for key {SECRET}'), {}),
                                          ('call-3', 'orders_api', failed('customer Ana owes 90000'), {})))
    assert lines[0] == TOOL_FAILURE_HEAD + 'web_search failed with Web search request failed'
    assert SECRET[:20] not in lines[1] and lines[1].startswith(TOOL_FAILURE_HEAD + 'web_search failed with refused for key ')
    assert lines[2] == TOOL_FAILURE_HEAD + 'orders_api failed (no error detail recorded)'
    assert tool_failure_counts([{'evidence': list(lines)}]) == {'web_search': 2, 'orders_api': 1}
