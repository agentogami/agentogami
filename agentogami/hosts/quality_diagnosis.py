"""After a self-test that did not meet the gate, the platform asks the critic why, by itself, once.

uc22 on brain-vision-5: the critic was optional and late (the Next move said "fix the cause of all the failures in one redesign" and
never named it), so the brain patched failures from the judge's reasons alone, and the lines it added to silence false verdicts
caused 5 to 6 of the outside set's 11 failures. Now the host runs the critic (`ImprovementHost.critique`) once for a finished,
complete self-test whose report card misses the gate and has a failed case, under the committed build's improvement task, so the
run is paid from the build card's one testing cap like every critic run: a cap that cannot hold it refuses it, and
the refusal is recorded in words, never retried in a loop. Never for a report that met the gate, and never for a focused re-check
(its next step is the full test).

What is kept: one workspace-ledger event per evaluation (`quality_diagnosis`, the weekly check's pattern), with the compact
diagnosis the brain reads in `read_agent_quality.latest_self_test.diagnosis`: at most DIAGNOSIS_FINDINGS findings (category, cases,
a one-line hypothesis, the proposal in a line), the failed cases no finding covers and the cases a verdict flag marks "do not
change". Nothing here writes a report, a result, a case or a gate.
"""
from __future__ import annotations

import asyncio
import json
import logging

from agentogami.capabilities.quality.models import canonical

DIAGNOSIS_EVENT = 'quality_diagnosis'
DIAGNOSIS_SUBJECT = 'quality-diagnosis'
# OBSERVED (the critic brief's own "Return at most 8 findings", capabilities/quality/critic_brief.CRITIC_INSTRUCTIONS)
DIAGNOSIS_FINDINGS = 8
HYPOTHESIS_CHARS = 200     # NET-NEW: one line of the brain's read; the full evidence stays behind ask_critic
# A case that looks wrong leaves the test set only on the client's own card; the brain opens it and never retires a case itself
RETIRE_POINTER = (" (if the client agrees the case is wrong, transition_quality_case with state retired opens their card to take it "
                  "out; only their approval does)")
_log = logging.getLogger(__name__)


def _proposal_line(proposal) -> str:
    kind = proposal.kind
    if kind == 'instructions_patch':
        return 'instructions patch: ' + ' '.join(proposal.reason.split())[:HYPOTHESIS_CHARS]
    if kind == 'model_role':
        return f'model role {proposal.role}'
    if kind == 'client_question':
        return 'ask the client: ' + ' '.join(proposal.question.split())[:HYPOTHESIS_CHARS] + RETIRE_POINTER
    if kind == 'verdict_flag':
        return 'the verdict looks wrong: ' + ' '.join(proposal.reason.split())[:HYPOTHESIS_CHARS]
    return ' '.join(proposal.summary.split())[:HYPOTHESIS_CHARS]


def compact(critique) -> dict:
    """The brain's view of a checked critique: the findings in a line each, and the code's own coverage facts."""
    parsed = critique.findings
    # The tool errors of the failed cases, read by code from their traces whatever the critic wrote (findings.tool_errors)
    errors = [item.model_dump(mode='json') for item in parsed.tool_errors[:DIAGNOSIS_FINDINGS]]
    return {'findings': [{'category': item.category, 'cases': list(item.cases),
                          'hypothesis': ' '.join(item.hypothesis.split())[:HYPOTHESIS_CHARS],
                          'proposal': _proposal_line(item.proposal)} for item in parsed.findings[:DIAGNOSIS_FINDINGS]],
            'uncovered': list(parsed.uncovered), 'do_not_change': list(parsed.do_not_change), 'dropped': len(parsed.dropped),
            **({'tool_errors': errors} if errors else {})}


def diagnosis_of(store, workspace_id, evaluation_id) -> dict | None:
    """The recorded diagnosis of `evaluation_id` ({evaluation_id, diagnosis} or {evaluation_id, refused}), or None."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            payload = event.get('payload') or {}
            if (event.get('type') == DIAGNOSIS_EVENT and event.get('subject') == DIAGNOSIS_SUBJECT
                    and payload.get('evaluation_id') == evaluation_id):
                return dict(payload)
    return None


def record_diagnosis(store, workspace_id, payload) -> str:
    """Append the diagnosis of one evaluation once (a replay returns the existing event id)."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == DIAGNOSIS_EVENT and event.get('subject') == DIAGNOSIS_SUBJECT
                    and (event.get('payload') or {}).get('evaluation_id') == payload['evaluation_id']):
                return event['event_id']
        return store.record_event(workspace_id, DIAGNOSIS_EVENT, payload, subject=DIAGNOSIS_SUBJECT)


def diagnosis_due(card) -> bool:
    """Whether a report card asks for the diagnosis: complete, not a focused re-check, the Go live gate missed, a failed case."""
    gates = card.get('gates') or {}
    return (not card.get('incomplete') and not gates.get('eligible') and not gates.get('focused')
            and int((card.get('totals') or {}).get('failed') or 0) > 0)


async def _second_look(improvement, actor, workspace_id, task, evaluation_id, shown, refusals, refusal_text) -> dict:
    """The flagged cases get a second look (hosts/quality_second_look). An `upheld` failure leaves `do_not_change` (the
    agent's to fix); a `disputed` one stays there and is listed in `disputed`, the cases to ask the client about; an `unclear` one
    keeps the critic's flag. Nothing here passes a case: the report is not read again, let alone written."""
    flagged = shown['do_not_change']
    if not flagged:
        return shown
    try:
        looks = await improvement.second_look(actor, workspace_id, task, evaluation_id, tuple(flagged))
    except refusals as refusal:   # the cap cannot hold it: the flags stand as the critic wrote them, and the refusal is said
        return {**shown, 'second_look_refused': refusal_text(refusal)[:300]}
    upheld = {item['case'] for item in looks if item['outcome'] == 'upheld'}
    return {**shown, 'second_look': looks, 'do_not_change': [case for case in flagged if case not in upheld],
            'disputed': [item['case'] for item in looks if item['outcome'] == 'disputed']}


async def diagnose(improvement, products, actor, workspace_id, evaluation_id) -> dict | None:
    """Run the diagnosis of one finished evaluation once and record it; the recorded payload, or None when none is due.
    `improvement` is the host's `ImprovementHost` (its `evaluation`, `improvement_task` and `critique`)."""
    from agentogami.hosts.brain_improvement import REFUSALS, refusal_text
    store = await asyncio.to_thread(products.owned, actor, workspace_id)
    done = await asyncio.to_thread(diagnosis_of, store, workspace_id, evaluation_id)
    if done is not None:
        return done
    card = await improvement.evaluation.report_card(actor, workspace_id, evaluation_id)
    if not diagnosis_due(card):
        return None
    task = await improvement.improvement_task(actor, workspace_id)
    if task is None:
        payload = {'evaluation_id': evaluation_id, 'refused': 'this build has no improvement task, so nothing paid for it'}
    else:
        try:
            critique = await improvement.critique(actor, workspace_id, task, evaluation_id, diagnosis=True)
            payload = {'evaluation_id': evaluation_id, 'diagnosis': compact(critique)}
        except REFUSALS as refusal:   # the cap or the allowance cannot hold it, no credits, an unusable reply: said in words
            payload = {'evaluation_id': evaluation_id, 'refused': refusal_text(refusal)[:300]}
        else:
            payload['diagnosis'] = await _second_look(improvement, actor, workspace_id, task, evaluation_id,
                                                      payload['diagnosis'], REFUSALS, refusal_text)
    payload = json.loads(canonical(payload))
    await asyncio.to_thread(record_diagnosis, store, workspace_id, payload)
    return payload
