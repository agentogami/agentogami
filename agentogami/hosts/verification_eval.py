"""04.93 (slice 93-1): the `eval` done-criterion, read from the stored 04.98 report card.

Hermes `hermes_cli/kanban_db.py:complete_task` completes a task only on stored evidence; here the
evidence is the one native evaluation producer (no legacy bridge): `completion_card` is the
read-only roll-up of the owner's stored report. This module never runs, admits, promotes or approves
anything, and "eligible" is a report, not an approval: 93-2 adds the client's approval of the exact spec
(hosts/verification_build.py, for tasks the host marked as build tasks).

A criterion names the workspace, the agent SpecRef, the pinned set version and digest and the evaluation. It
proves only what it names; which SpecRef and set a build task needs is the host's decision. The gate answers:
  passed      the card is for exactly that, completed, complete (not incomplete) and gates.eligible is True;
  failed      the card is for exactly that and complete, but a gate does not clear (golden case, safety,
              overall threshold, regression); a named risk the client recorded is already part of eligible;
  unverified  anything else: no service wired, no report, a report that is not the owner's or is for
              another SpecRef, set version or digest, an incomplete report, a refused read.
Only refusals of the report read are caught here; infrastructure errors propagate, never a pass.
"""
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, NotFound
from brain.ext.workspace import WorkspaceError

UNVERIFIED = {'result': 'unverified', 'references': []}


async def eval_evidence(evaluation, actor, gate):
    """The evidence item fields (`result`, `references`) of one EvalGate for the acting human."""
    if evaluation is None:
        return dict(UNVERIFIED)
    try:
        tiles = await evaluation.configured_tiles(actor, gate.workspace_id)   # G1: the report lists untested tiles
        card, request = await evaluation.completion_card(actor, gate.workspace_id, gate.evaluation_id,
                                                         configured_tiles=tiles)
    except (GuardViolation, NotFound, WorkspaceError, ValueError, HTTPException):   # HTTPException: products.owned's 404
        return dict(UNVERIFIED)
    pins = card['pins']
    if (request.workspace_id != gate.workspace_id
            or request.agent_version != gate.agent or pins['agent_spec_ref'] != gate.agent.model_dump(mode='json')
            or request.set_version != gate.set_version or request.set_sha256 != gate.set_sha256
            or pins['set_sha256'] != gate.set_sha256):
        return dict(UNVERIFIED)
    if card['phase'] != 'completed' or card['incomplete'] is not False:
        return dict(UNVERIFIED)
    baseline = None if card['baseline'] is None else card['baseline']['report_sha256']
    if card['gates']['eligible'] is not True:
        return {'result': 'failed', 'references': []}
    return {'result': 'passed', 'references': [{'evaluation_id': card['evaluation_id'],
        'report_sha256': card['report_sha256'], 'baseline_report_sha256': baseline}]}
