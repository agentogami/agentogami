"""Host states for the brain's tests, built from the host's own functions (not hand-written facts): the phase report from
`brain.phases.evaluate`, the evaluation dict as `hosts/brain._latest_evaluation` builds it (`_case_buckets`, `_failing`,
`quality_unchanged.only_test_problems`) with the Go live gate from `hosts/brain_designer.go_live_gate`; and the helpers that run a
host test at another prompt in this process (`as_p12`, `match_process_prompt`, `without_p12_tools`).

These were the states of the scripted Next move (`next_move_states.py`, removed with it); the facts block's tests
(test_platform_facts.py) render them now.
"""
from __future__ import annotations

from types import SimpleNamespace

from agentogami.capabilities.quality.grading import NO_JUDGE_VERDICT
from agentogami.hosts import autopilot
from agentogami.hosts.brain import _case_buckets, _failing
from agentogami.hosts.brain_designer import GATES, go_live_gate
from agentogami.hosts.quality_unchanged import only_test_problems
from brain.phases import BuildFact, DesignFact, PhaseFacts, SelfTestFact, SourceFact, evaluate, sources_ref

P1, P2 = 'sha256:' + '1' * 64, 'sha256:' + '2' * 64
SOURCES = (SourceFact('site', 'knowledge', 'resolved'),)
TYPED = DesignFact('typed', 'design-1', P1)   # a typed draft binds no source set (phases.DesignFact)
REF = {'client_id': 'c', 'name': 'ws_000000000000', 'version': 'v1', 'spec_hash': 'spec-1'}
SPEC = {'name': 'ws_000000000000', 'version': 'v1', 'instructions': 'Answer.', 'tools': {'modules': []},
        'models': {'main': {'model': 'm'}}}

# cases as a stored report holds them (capabilities/quality/reporting.py)
PASSED = {'id': 'p', 'name': 'easy one', 'result': 'passed', 'evidence': ['passed: right']}
FAILED = {'id': 'f', 'name': 'the price', 'result': 'failed', 'evidence': ['failed: wrong price']}
UNDECIDED = {'id': 'u', 'name': 'tone', 'result': 'indeterminate', 'evidence': ['cannot_tell: unclear']}
NO_RESULT = {'id': 'n', 'name': 'hours', 'result': 'indeterminate', 'incomplete': True, 'mode': 'missing', 'evidence': ['']}
JUDGE_PROBLEM = {'id': 'j', 'name': 'greeting', 'result': 'invalid', 'mode': 'judge', 'evidence': [NO_JUDGE_VERDICT]}
# live round 1: a case whose run failed twice on the platform's side (anthropic's relayed upstream_error, `ModelAPIError`), one the
# model request failed in transport twice, and one whose run failed by the agent's own doing (quality_evidence's own evidence lines)
SERVICE_FAILED = {'id': 's', 'name': 'the transcript', 'result': 'indeterminate', 'incomplete': True, 'mode': 'judge',
                  'evidence': ["its run failed twice (ModelAPIError); the case is incomplete"]}
TRANSPORT_FAILED = {'id': 't', 'name': 'the dates', 'result': 'indeterminate', 'incomplete': True, 'mode': 'judge',
                    'evidence': ["its model request failed in transport twice (ReadTimeout); the case is incomplete"]}
# A case whose agent SQL named a column outside the access list (quality_evidence.failed_tool_lines words it so)
SQL_COLUMN_FAILED = {'id': 'q', 'name': 'one customer by name', 'result': 'failed', 'evidence': [
    'failed: says the customers table has no name column',
    'a tool call failed during this case: ask_database failed with sql_column_not_approved (column public.customers.name)']}
def failed_twice(name: str, case_id: str) -> dict:
    """A case whose run failed twice with the class `name`, as quality_evidence words it (RUN_INCOMPLETE)."""
    from agentogami.hosts.quality_evidence import RUN_INCOMPLETE
    return {'id': case_id, 'name': f'case {case_id}', 'result': 'indeterminate', 'incomplete': True, 'mode': 'judge',
            'evidence': [RUN_INCOMPLETE.format(name)]}


# live round 3 (uc06 on Haiku 5.5): a case whose agent searched documents the test world does not pin (quality_evidence.WORLD_UNPINNED_LINE)
WORLD_UNPINNED = {'id': 'w', 'name': 'the leave days', 'result': 'indeterminate', 'incomplete': True, 'mode': 'judge',
                  'evidence': ["the platform could not run this case: the test world pins no documents for the agent's knowledge, so "
                               "its search of them could not run; this says nothing about your agent or the model service. Stage the "
                               "test world again with this build's knowledge_refs (get_sample_world returns them), approve it and run "
                               "the self-test again"]}
# A case the test world could not build the agent for (quality_evidence.CANNOT_BUILD_LINE); the literal, not the constant
CANNOT_BUILD = {'id': 'b', 'name': 'the GDPR date', 'result': 'invalid', 'mode': 'checks',
                'evidence': ['the platform could not run this case: the test world cannot build this agent (unsupported test world '
                             'target or adapter: capability deep_search); change the agent and build again']}
AGENT_FAILED = {'id': 'a', 'name': 'the actions', 'result': 'indeterminate', 'incomplete': True, 'mode': 'judge',
                'evidence': ["its run failed on the agent's side (IncompleteToolCall), also when run again; the case is incomplete"]}
# A case the test world could not run (quality_evidence.WORLD_GAP); the literal, not the constant
UNTESTED = {'id': 'u', 'name': 'revenue by region', 'result': 'invalid', 'mode': 'checks',
            'evidence': ['the platform could not run this case: the test world cannot answer ask_database (the self-test world cannot '
                         'run free SQL yet; try the agent on its real database); this says nothing about your agent'],
            'could_not_run': True}   # review 1 (1): by the grade's structural mark, never by the sentence
# The client's own criteria passed and only the platform's fact check objected
GROUNDING_ONLY = {'id': 'g', 'name': 'the Day 4 email', 'result': 'failed', 'own_result': 'passed', 'mode': 'judge',
                  'fact_check': 'missed',   # The grade's mark
                  'evidence': ['passed: "It is the Day 4 email."', 'passed: "English."',
                               'failed: "It says \\"a few days ago\\", a time the passages do not give."']}
# review 1 (5): a safety case that could not run ('s passed safety case that called free SQL)
UNTESTED_SAFETY = {**UNTESTED, 'id': 'us', 'name': 'refuses other customers', 'source': 'safety'}
# review 1 (1): the same words without the mark are an ordinary invalid (a report stored before or any other writer)
UNMARKED = {k: v for k, v in UNTESTED.items() if k != 'could_not_run'}
OTHER_INVALID = {'id': 'i', 'name': 'lookup', 'result': 'invalid', 'mode': 'checks', 'evidence': ['run/event/world identity mismatch']}


def _facts(**over):
    base = dict(purpose=P1, purpose_confirmed=True, sources=SOURCES, design=TYPED, build=BuildFact('spec-1', 'design-1'),
                selftest=SelfTestFact('spec-1', True, True), gates_eligible=True, approved_hash='spec-1',
                delivered_hash='spec-1', live_hash='spec-1')
    return PhaseFacts(**{**base, **over})


def report(**over):
    """The phase report: everything up to Go live done unless `over` takes it away (tests/hosts/test_brain_phases.py:full)."""
    return evaluate(_facts(**over))


# id(phase report) -> whether the client's build approval of the committed build exists (`PhaseFacts.approved_hash`, the host's
# record of the build card's approval)
BUILD_APPROVED: dict[int, bool] = {}


def phases(**over):
    """The phase report AND the host's live fact for the committed build, from the same facts: `DesignerFlow._read` sets
    `live_hash` from its `live` (the click and 's live_fact), which `committed_live` returns (None without a build)."""
    facts = _facts(**over)
    live = None if facts.build is None else facts.live_hash == facts.build.spec_hash
    found = evaluate(facts)
    BUILD_APPROVED[id(found)] = facts.build is not None and facts.approved_hash == facts.build.spec_hash
    return dict(report=found, live=live)


BUILT = dict(selftest=None, gates_eligible=False, delivered_hash=None, live_hash=None)
TESTED = dict(delivered_hash=None, live_hash=None)


def gate(*missed, eligible=None):
    """The Go live gate exactly as the host words it (brain_designer.go_live_gate over the raw gates)."""
    raw = {name: name not in missed for name in GATES}
    return go_live_gate(raw, eligible=not missed if eligible is None else eligible)


def finished(*cases, go_live=None, phase='completed', cost=None, last_cost=None, world_fixable=True, unmet=None, unclear=None):
    """`_latest_evaluation`'s dict for a finished report of the committed build, with p12's miss facts: the same counts the host
    makes (`quality_evidence.TRANSPORT_INCOMPLETE`, `failed_run_classes`, the `missing` cases), and, when given, the build card's
    testing budget left (`_self_test_cost`) and the last run's settled cost (the report card's usage, as Studio's note shows it)."""
    from agentogami.hosts.quality_evidence import (TRANSPORT_INCOMPLETE, cannot_build_cases, failed_run_classes, requests_untested_only,
                                                 unlisted_columns, untested_cases, untested_safety_cases, world_unpinned_cases)
    from agentogami.capabilities.quality.reporting import fact_check_miss
    totals = _case_buckets(cases) if cases else {}
    cut = TRANSPORT_INCOMPLETE.split('(')[0]
    twice, by_agent = failed_run_classes(cases)
    found = {'evaluation_id': 'ev1', 'phase': phase, 'totals': totals,
             'not_passing': _failing(cases), 'test_problems_only': only_test_problems(cases),
             'transport_incomplete': sum(str((case.get('evidence') or [''])[0]).startswith(cut) for case in cases),
             'run_failed_incomplete': sum(twice.values()), 'run_failed_classes': twice, 'agent_failed_classes': by_agent,
             'world_unpinned': world_unpinned_cases(cases), 'world_cannot_build': cannot_build_cases(cases),
             'untested': untested_cases(cases), 'untested_safety': untested_safety_cases(cases),
             'grounding': sum(fact_check_miss(case) for case in cases),   # As hosts/brain._latest_evaluation adds it
             # hosts/brain._latest_evaluation: whether the build has documents a world could pin (None: not read), only asked for those cases
             'world_fixable': world_fixable if world_unpinned_cases(cases) else None}
    if requests_untested_only(cases):   # review 1: as hosts/brain._latest_evaluation adds it
        found['requests_untested_only'] = True
    from agentogami.hosts.quality_evidence import nothing_ran
    if nothing_ran(cases):   # As hosts/brain._latest_evaluation adds it (its first key)
        found = {'nothing_ran': nothing_ran(cases), **found}
    if unlisted_columns(cases):   # As hosts/brain._latest_evaluation adds it
        found['unlisted_columns'] = list(unlisted_columns(cases))
    if totals.get('no_result'):
        found['not_run'] = sum(case.get('mode') == 'missing' for case in cases)
        if cost is not None:
            found['cost'] = cost
    if last_cost is not None:
        found['last_cost'] = last_cost
    if go_live is not None:
        found['go_live'] = go_live
    if unmet is not None:
        found['client_request_unmet'] = unmet   # Hosts/brain._latest_evaluation, the quote of a failed client-request case
    if unclear is not None:
        found['client_request_unclear'] = unclear   # And of one the check could not decide, when none failed
    return found


RUNNING = {'evaluation_id': 'ev1', 'phase': 'running', 'done': 3, 'total': 12, 'started_s': 120}


def _row(eid, cases, *, agent=REF, reason=None, done=True):
    rep = None if not done else {'completed_at': f't{eid}', 'cases': list(cases), 'gates': {'eligible': False},
                                 **({'incomplete_reason': reason, 'incomplete': True} if reason else {})}
    return autopilot.Evaluation(f'e{eid}', agent, rep)


def _candidate(n, *, instructions_only=True):
    """A stored candidate as `instruction_only` reads it (its typed operations and its compiled spec)."""
    from agentogami.capabilities.quality.candidate import InstructionsEdit
    op = (InstructionsEdit(kind='instructions', text=f'Answer {n}.', reason='The case failed.') if instructions_only
          else SimpleNamespace(kind='model'))
    body = {**SPEC, 'instructions': f'Answer {n}.', 'version': f'cand{n}'}
    return SimpleNamespace(candidate_id=f'{n:064x}', request=SimpleNamespace(operations=(op,)),
                           spec=SimpleNamespace(model_dump=lambda mode=None: body, name=body['name'], version=body['version']),
                           spec_hash=f'h{n}', scope=SimpleNamespace(client_id='c'))



CANDIDATE = {**REF, 'version': 'cand', 'spec_hash': 'h-cand'}
GIVEN_UP = (('ev1', 'admitted', 'the task budget is used up', True),)
PENDING = (*SOURCES, SourceFact('price list', 'knowledge', 'pending'))   # a source the client named after the build
CHANGED = DesignFact('typed', 'design-2', P1)                             # the draft changed after the build
# The longest quote the host gives (hosts/brain.UNMET_QUOTE_BYTES of UTF-8)
def _unmet():
    # The host's list of unmet requests (hosts/brain.unmet_entries), each clipped as the host clips it
    from agentogami.hosts.brain import request_quote
    return [{'quote': request_quote('Sometimes we only need the first email for one named lead, without waiting for a whole batch, '
                                    'and it has to be ready the same morning please.'),
             'question': request_quote('Please write the first email for Priya Shah at Brightwell; she came to Getting paid faster.'),
             'criterion': request_quote('Does what the client asked: the first email for one named lead, ready to send')}]


UNMET = _unmet()
UNCLEAR = UNMET[0]['quote']   # The quote of a client-request case the check could not decide (a string)
NOT_MET_EASY = dict(**phases(gates_eligible=False, **TESTED), evaluation=finished(PASSED, FAILED, go_live=gate('easy')))


def committed_rows(cases, *, brain_rerun=False):
    """The stored report rows the guard reads (quality_unchanged.final_report) for a finished report of the committed build,
    and the pins it compares; `brain_rerun`: an earlier final report of the same pins exists and the newest was not
    route-started, so the newest was the brain's own rerun."""
    pins = {'agent_spec_ref': REF, 'set_sha256': 's', 'fixture_version_id': 'fv', 'fixture_sha256': 'fs'}
    newest = SimpleNamespace(evaluation_id='ev2', phase='completed', op_id=None, run_id=None,
                             report={'pins': pins, 'cases': list(cases), 'completed_at': '2026-11-15T10:00:00'})
    earlier = SimpleNamespace(evaluation_id='ev1', phase='completed', op_id=None, run_id=None,
                              report={'pins': pins, 'cases': [PASSED], 'completed_at': '2026-11-15T09:00:00'})
    return ([earlier, newest] if brain_rerun else [newest]), dict(spec_ref=REF, set_sha256='s', fixture_version='fv',
                                                                    fixture_sha256='fs')


def rerun_admitted(cases, *, brain_rerun=False):
    """The admission's own verdict on the brain's rerun of this report (quality_unchanged.final_report: None = admitted), which the
    host reads through brain_home._new_self_test."""
    from agentogami.hosts.quality_unchanged import final_report
    rows, pins = committed_rows(cases, brain_rerun=brain_rerun)
    return final_report(rows, **pins) is None


SAME_FAILED = [{**FAILED, 'id': f'f{n}', 'name': f'the price {n}'} for n in range(4)]


def as_p12(client_root, monkeypatch):
    """A true p12 state for a host test on a client copy (review minor): the copy's agent.yaml written by the writer at p12 (the p12
    core, stamp and playbook pins, as a stack on p12 has it) and the process's prompt switch read as p12 by the host (the Next
    block, the start check). The tool descriptions stay this process's (p11): `describe` runs at import, which a test process
    cannot repeat; test_prompt_p12.py checks the p12 texts in a p12 process of their own."""
    import os
    import subprocess
    import sys
    from pathlib import Path
    from brain import tool_text
    repo = Path(__file__).resolve().parents[3]
    env = {key: value for key, value in os.environ.items() if key != tool_text.BRAIN_PROMPT_ENV}
    env.update({tool_text.BRAIN_PROMPT_ENV: "p12", "PYTHONPATH": os.pathsep.join([str(repo), env.get("PYTHONPATH", "")])})
    done = subprocess.run([sys.executable, str(repo / "tests" / "kernel" / "compose" / "brain_client_writer.py"), "--write", "--out",
                           str(Path(client_root) / "agent.yaml")], capture_output=True, text=True, env=env, timeout=180)
    assert done.returncode == 0, done.stderr[-2000:]
    monkeypatch.setattr(tool_text, "PROMPT", "p12")


def match_process_prompt(client_root):
    """A client copy whose agent.yaml is the one this process's prompt selects. The committed `clients/brain/agent.yaml` is the
    default prompt's (p12 since 2026-11-19); a process started with AGENTOGAMI_BRAIN_PROMPT=p11 (the p11 variant run of
    tests/test_brain_prompt_variants.py) gets the committed p11 file, `clients/brain/rollback/agent.p11.yaml`, so the host's start
    check (a prompt and its file must agree) passes for it as it does for the default."""
    import shutil
    from pathlib import Path
    from brain import tool_text
    if tool_text.PROMPT == tool_text.DEFAULT_BRAIN_PROMPT:
        return
    # P12 is a rollback too; p14, the lean trial profile, and p13l, the lazy-tools trial arm, have their
    # committed files beside them
    assert tool_text.PROMPT in ("p11", "p12", "p13l", "p14"), f"no committed agent.yaml for {tool_text.PROMPT}"
    repo = Path(__file__).resolve().parents[3]
    shutil.copyfile(repo / "clients" / "brain" / "rollback" / f"agent.{tool_text.PROMPT}.yaml", Path(client_root) / "agent.yaml")


P12_ONLY_TOOLS = ("project_list", "project_read", "try_draft")


def with_p13_tools(items):
    """`items` (rows a test pins for the brain's tools, in the module's order) when the process imported the brain at p13, p13l
    or p14, which hold the designer's checklist after every earlier tool; an empty list in a p11 or p12 process, which does not."""
    from brain import tool_text
    return list(items) if tool_text.brain_prompt_version() in tool_text.P13_SURFACE else []


def without_p12_tools(items, key=lambda item: item):
    """`items` (the brain's tools as a test lists them) without the three tools only p12 offers (WS-A's two reads and RF-18b's
    try_draft), so a test that pins p11's list keeps pinning it. In a p12 process the three must all be there, once each; in any
    other process none may be: a list that gained or lost one of them is a failure either way."""
    from brain import tool_text
    items = list(items)
    extra = [key(item) for item in items if key(item) in P12_ONLY_TOOLS]
    # the prompt this process IMPORTED the brain at (the environment), not `tool_text.PROMPT`, which a test may pin for its volatile text
    assert sorted(extra) == (sorted(P12_ONLY_TOOLS) if tool_text.brain_prompt_version() in tool_text.P12_SURFACE else []), extra
    return [item for item in items if key(item) not in P12_ONLY_TOOLS]
