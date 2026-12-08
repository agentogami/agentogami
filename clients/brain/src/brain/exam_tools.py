"""(lean brain trial, package C): `run_exam`, the final self-test in one call, offered only in prompt pack p14.

The brain writes the cases of the final self-test in `work/agent/exam.yaml` on its workbench and calls this tool with no
arguments. The host (agentogami/hosts/brain_exam.py) reads the file and runs today's own tools for it, as dispatched child calls of
this one operation: stage_quality_set, approve_quality_set, stage_quality_fixture, approve_quality_fixture and eval_run. So every
rule of those tools holds as it is: the platform's cases are added, a published set or world of the same build is changed only on
the client's card (publish_quality_change), and eval_run's own refusals (no build, the same pins already ran, the
cap) are its words. The result is eval_run's, written by the engine from what ran; read the report with read_agent_quality.
"""
from __future__ import annotations

import json

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, tool
from brain.ext.workspace import WorkspaceError
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S


class ExamArgs(BaseModel):
    """The one argument, the depth the brain chooses (eval_run's own `depth`, passed through); left out, the full exam, as
    every run_exam call before ."""
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    depth: Literal['short', 'full'] = Field(default='full', description=(
        "short: each case once (the platform's safety cases 3 times); enough for an agent that only answers and reads. full: each "
        "case that checks a rule 3 times, all must pass; for an agent that writes, sends or serves the public, or after an "
        "unstable short result. Either is a full report."))


def _bound(ctx):
    from brain.bound_services import _BoundBrain
    from brain.designer_destination import _BoundDesigner
    designer = ctx.deps.designer if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(designer, _BoundDesigner) or designer.exam is None:
        raise WorkspaceError('run_exam requires the authenticated host binding')
    return designer


def _resource(args, ctx):
    designer = _bound(ctx)
    return f'brain:workspace:{designer.destination.workspace_id}:exam'


@tool(ToolSpec(name='run_exam', version='1', input_model=ExamArgs, scopes=('workspace.propose', 'workspace.evaluate'),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_resource,
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S,
    # stage_quality_set may wait for the client-request writer's one judge request (300 s, STAGE_SET_TIMEOUT_S); the other
    # four steps are short reads and writes
    timeout_s=420.0))
async def run_exam(action, ctx):
    """Run the final self-test of the committed build from work/agent/exam.yaml (the system prompt shows the file's form), once,
    when the design holds; while building, try_agent is faster. depth: short or full (its description says which suits). The
    platform adds its safety cases, the cases written from the client's own words and the held-out ones; you cannot remove them.
    Needs the client's build card first. A file with problems is refused with every problem at once. A changed set or test world
    for a build that already has one needs the client's card: the result names it. Returns the evaluation's identity and the
    gates the report card shows (a report: Go live is the client's click); the result comes later: read it with read_agent_quality."""
    # no designer.check() here: it blocks on the host's loop (a resource-time check), and each step below is a child call that
    # runs its own run, owner and policy fence
    found = await _bound(ctx).exam(depth=action.prepared.args.get('depth', 'full'))
    body = json.dumps(found['result'], ensure_ascii=False, sort_keys=True)
    if not found['ok'] and not found.get('effect'):
        return ToolOutcome.no_effect_failure(model_result=body)
    # a step that ran (a staged draft, a published version) is recorded by its own child operation; this one only completes
    return ToolOutcome.success(receipt=found.get('receipt'), model_result=body)


def _exam_loss(*args, **kwargs):
    from brain.tests.exam_setup import setup
    return setup(*args, **kwargs)


from agentogami.api import NativeToolLostResponseFixture  # noqa: E402

run_exam = run_exam.model_copy(update={'fixtures': (NativeToolLostResponseFixture(run_exam.spec, run_exam.fn, _exam_loss),)})

# The turn guards (guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
run_exam = guarded(run_exam, reads_workbench=True)   # It reads work/agent/exam.yaml
