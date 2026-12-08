"""04.93 (93-2): what completing a BUILD task additionally requires, derived by the host.

A build task is one the host marked (cap_quality.build_tasks): it binds the task to a workspace and ONE candidate
SpecRef. For such a task the verification evidence gains two items the model cannot write, satisfy by a criterion
of its own choosing, or waive:

  build:eval      the candidate has a passed 04.98 evaluation on the workspace's CURRENT golden-set pin. It is found
                  among the task's own eval criteria, but only one that names exactly this workspace, this candidate
                  and the current pin counts; an eval criterion for another SpecRef or an older set stays its own
                  item and never satisfies this one. The candidate must also differ from the committed build.
  build:approval  the current human owner approved this exact spec (hosts/spec_approval, the one shared approval).

Both are part of the evidence that verify_task stores and the completion port recomputes under the task lock, so a
spec change, a withdrawn approval, a newer set or a changed baseline makes the stored verification stale.
passed / failed / unverified follow the 93-1 rules: a refused or missing read is unverified, never passed.
Nothing here promotes, builds, deploys or approves anything.
"""
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality.models import QualityScope
from agentogami.contracts import GuardViolation, NotFound
from brain.ext.workspace import WorkspaceError
from agentogami.hosts.build_task import current_set_pin

_REFUSALS = (GuardViolation, NotFound, WorkspaceError, ValueError, OSError, HTTPException)


def _item(name, result, references=()):
    return {'gate': name, 'kind': 'build', 'result': result, 'references': list(references)}


async def _eval_item(evaluation, uow, actor, marker, evals):
    try:
        committed = await evaluation.committed_build(actor, marker.workspace_id)
        scope = QualityScope(client_id=uow.scope.client_id, tenant_id=uow.scope.tenant_id,
            workspace_id=marker.workspace_id, subject_id=actor.subject_id)
        pin = await current_set_pin(uow.session, scope)
    except _REFUSALS:
        return _item('build:eval', 'unverified')
    if pin is None:
        return _item('build:eval', 'unverified')
    if committed == marker.candidate:
        return _item('build:eval', 'failed')   # the committed build is not a candidate: nothing to build
    bound = [item for gate, item in evals if gate.workspace_id == marker.workspace_id
             and gate.agent == marker.candidate and gate.set_version == pin.version_id
             and gate.set_sha256 == pin.sha256]
    passed = [item for item in bound if item['result'] == 'passed']
    if passed:
        return _item('build:eval', 'passed', [{'candidate': marker.candidate.model_dump(mode='json'),
            'set_version': pin.version_id, 'set_sha256': pin.sha256, 'evaluation': passed[0]['references']}])
    return _item('build:eval', 'failed' if any(item['result'] == 'failed' for item in bound) else 'unverified')


async def _approval_item(evaluation, actor, marker):
    try:
        state = await evaluation.approvals.state(actor, marker.workspace_id, marker.candidate)
    except _REFUSALS:
        return _item('build:approval', 'unverified')
    if state.approved:
        return _item('build:approval', 'passed', [{'spec_subject_ref': state.subject_ref}])
    return _item('build:approval', 'failed' if state.rejected else 'unverified')


async def build_evidence(evaluation, uow, actor, marker, evals):
    """The two host-derived evidence items of a marked task. `evals` are (EvalGate, item) of its own criteria."""
    if evaluation is None:   # no evaluation service wired: the requirement cannot be met
        return [_item('build:eval', 'unverified'), _item('build:approval', 'unverified')]
    return [await _eval_item(evaluation, uow, actor, marker, evals), await _approval_item(evaluation, actor, marker)]
