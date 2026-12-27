"""05.37 / 04.99 F6: the brain's improvement tools: `improvement_step`, `ask_critic`, `record_weekly_check`.

The improvement loop's rules and stores are the 04.99 hosts'; these three tools are the brain's only doors to them, each
bound to the workspace the session belongs to (no argument names a workspace, an owner or a judge).

* `improvement_step` (READ): where the loop stands, derived from stored rows: critique, evaluate, or stop with its reason.
* `ask_critic` (READ, untrusted): the read-only critic's checked findings for one finished evaluation. It spends one run of the
  improvement task's own allowance and changes nothing; a repeat in the same run returns the first findings (B2-08). Its text
  is model-written, so it arrives as data.
* `get_sample_world` (READ, 05.25): the host-made invented sample world, for the client's "Try on sample data".
* `record_weekly_check` (WRITE_IDEMPOTENT): records the weekly check of a finished evaluation and, when a failure is new, the
  Inbox alert. Allowed only while the client's weekly schedule is stored and active. Replays return the same alert.

What a person decides is not a tool: starting a round on a candidate, and approving or rejecting a version, are routes.
"""
from __future__ import annotations

import asyncio
import json
from collections import OrderedDict
from functools import partial

from pydantic import BaseModel, ConfigDict, Field

from agentogami.api import NEVER, EffectClass, NativeToolLostResponseFixture, ToolOutcome, ToolSpec, tool
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S
from brain.ext.workspace import WorkspaceError

_NAME = Field(min_length=1, max_length=128)


class StepArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    task: str = _NAME                      # the improvement task whose candidates are the rounds
    baseline_evaluation_id: str = _NAME    # the finished evaluation of the committed build the rounds are measured against


class CriticArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    task: str = _NAME
    evaluation_id: str = _NAME             # the finished evaluation to read (the baseline, or the best candidate's)
    baseline_evaluation_id: str | None = Field(default=None, min_length=1, max_length=128)   # given: tried-and-dropped changes go in


class WeeklyArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    task: str = _NAME                      # the task the weekly run belongs to (the critic reads under its allowance)
    evaluation_id: str = _NAME


def _bound(ctx, need='improvement'):
    from brain.bound_services import _BoundBrain
    from brain.designer_destination import _BoundDesigner
    designer = ctx.deps.designer if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(designer, _BoundDesigner) or getattr(designer, need) is None:
        raise WorkspaceError('the improvement tools require the authenticated host binding')
    return designer


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


@tool(ToolSpec(name='improvement_step', version='1', input_model=StepArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True,
    # P97a: its result carries the agent's whole instructions (up to 16,000 characters) beside the history, never spilled
    max_result_tokens=40_000))
async def improvement_step(action, ctx):
    """Where the committed build's improvement loop stands, as stored: `critique` (ask the critic),
    `evaluate` (a candidate has no report card yet), or `stop` with why (`threshold_met`, `no_improvement`,
    `rounds_exhausted`, `pins_changed`, `not_comparable`) and the best candidate so far. task is the build's improvement
    task, named on the status line. Changes you already tried and
    dropped are listed (do not retry them), and so is the improvement history: why each earlier change was made and the case
    it fixed; read the lines of a part before you change it. current_instructions is the agent's
    instructions as they are now (their hash and text): copy `old` for edit_purpose from it. baseline_evaluation_id must be a FINISHED evaluation: while one
    runs this call is refused by name; its result will appear on the status line when it finishes, so call this only after it shows
    that evaluation's totals, never to check progress."""
    bound = _bound(ctx)
    args = action.prepared.args
    step = await bound.improvement.step(args['task'], args['baseline_evaluation_id'])
    if getattr(step, 'refused', None):     # P20: nothing was read past the refusal; the run goes on
        return ToolOutcome.no_effect_failure(model_result=_json({'ok': False, 'error': step.refused}))
    # 05.60 / the improvement history is shown with the step every improvement starts from
    history = await bound.improvement.history_text()
    # P97a: and the instructions as they are now, so a change to them is made to the text the brain has just read
    purpose = await bound.improvement.purpose_text()
    return ToolOutcome.success(model_result=_json({'step': step.model_dump(mode='json'),
        **({'improvement_history': history} if history else {}),
        **({'current_instructions': purpose} if purpose else {}), 'untrusted': True}))


@tool(ToolSpec(name='ask_critic', version='1', input_model=CriticArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER, untrusted=True,
    # P52: one critic run is a judge-role model attempt through a worker (about 37 s for 69k input tokens, app-log
    # 00:38:12-00:38:49), and the 30 s ToolSpec default cancelled it every time (3 of 3). 300 s is the largest per-attempt read cap
    # of the stale-timeout tiers (P30 / 180 s, 240 s above 50k and 300 s above 100k estimated input), so one attempt fits.
    timeout_s=300.0))
async def ask_critic(action, ctx):
    """Ask the read-only critic why the cases of one FINISHED evaluation failed. It returns findings, each with the failed
    check, expected against observed, evidence, a typed hypothesis and ONE typed proposal. It changes nothing and cannot touch
    a test: a finding that the test itself looks wrong comes back as a question for the client. A change the client takes live is a build they approve: the design (propose_agent_ops, the failed case as its
    evidence, "case:<case_version_id>") and brain.build_agent; a
    candidate (edit_candidate) is evaluated, never delivered. Costs one round of the build's improvement task (the status
    line shows the rounds left); asking again about the same evaluation in this run returns the same findings, free."""
    return await _ask_once(action.prepared.call_key[0], action.prepared.args, _bound(ctx).improvement)


# B2-08: one critic run for each (task, evaluation, baseline) in a run. The tool is a READ (its result is data and it
# stores no operation), but each real call starts a durable critic run, spends a judge-model call and a round, and its run key
# is a fresh uuid4, so a repeat (a second identical call, two at once, a model that asks again) spent again. The findings of
# the first call answer the repeat; a refusal is not kept (nothing was spent). Kept for this process only: a worker that
# restarts mid-call can still ask once more, and the task's own allowance bounds that.
_ASKED: OrderedDict[tuple, str] = OrderedDict()   # key -> the result text
_ASKING: dict[tuple, list] = {}   # key -> [lock, callers waiting or running]
_ASKED_KEPT = 64


async def _ask_once(run_id, args, improvement):
    key = (run_id, args['task'], args['evaluation_id'], args.get('baseline_evaluation_id'))
    slot = _ASKING.setdefault(key, [asyncio.Lock(), 0])
    slot[1] += 1
    try:
        async with slot[0]:
            if key in _ASKED:
                return ToolOutcome.success(model_result=_ASKED[key])
            critique = await improvement.critique(args['task'], args['evaluation_id'], baseline=args.get('baseline_evaluation_id'))
            if getattr(critique, 'refused', None):     # nothing was run or spent
                return ToolOutcome.no_effect_failure(model_result=_json({'ok': False, 'error': critique.refused}))
            text = _json({'critique': critique.model_dump(mode='json'),
                          'no_improvement_found': critique.no_improvement_found, 'untrusted': True})
            _ASKED[key] = text
            while len(_ASKED) > _ASKED_KEPT:
                _ASKED.popitem(last=False)
            return ToolOutcome.success(model_result=text)
    finally:
        slot[1] -= 1
        if slot[1] == 0:
            del _ASKING[key]


class _NoArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)


@tool(ToolSpec(name='get_sample_world', version='1', input_model=_NoArgs, scopes=('tools.read',),
    effect=EffectClass.READ, approval=NEVER))
async def get_sample_world(action, ctx):
    """The test world for a self-test or "Try on sample data": a small invented shop database (orders) with
    no credential or live system in it, plus, once built, its own documents (knowledge_refs; an agent that searches documents finds only these). For a client's shop it records the shop's reads for one made-up customer. For named queries it replays the sample of each exact call the built
    agent's own runs recorded (query_samples); samples says what each holds: rows,
    columns, each numeric column's minimum, maximum and sum. A call with no recorded sample reads the invented rows (one
    table, or tables joined by plain equalities); `cannot_read` lists a query the world cannot answer and why: its cases come
    back invalid, never failed. Stage exactly this payload with stage_quality_fixture and publish it with
    approve_quality_fixture (a changed world after the first with publish_quality_change, on the client's card). Never write
    other data into it or call the invented rows the client's real data."""
    bound = _bound(ctx, need='sample')
    world = await bound.sample()
    unread = world.get('unread')     # P110: the visitor-bound queries the world cannot answer, each with why
    own = world.get('own_data')      # the saved questions the self-test asks the client's own database, not this world
    return ToolOutcome.success(model_result=_json({'fixture': world['fixture'], 'samples': world['samples'],
        'made_up': True, **({'cannot_read': unread} if unread else {}), **({'own_data': own} if own else {}),
        'note': 'Invented rows, the built agent\'s own documents and the recorded samples. Stage it with '
                'stage_quality_fixture sample_world true (no payload): the platform stages this exact world. Its orders, customers and shop reads are made-up data, not the client\'s: '
                'a case you write from them has source scenario and privacy normal, never real_data.' + (
                    ' The self-test cannot read the queries in cannot_read: the world holds no rows for them, so a case that '
                    'calls one and fails is marked invalid and says nothing about the agent. To have that data tested, '
                    'propose a query over one table (or a view) instead, or tell the client the self-test does not cover it.'
                    if unread else '') + (
                    ' The queries in own_data read the client\'s own database in the self-test, read only, when the question names '
                    'no person: a case for one says what the answer must tell, never a value from this world.' if own else '')}))


def _weekly_resource(args, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return f'brain:workspace:{bound.improvement.workspace_id}:weekly:{args.evaluation_id}'


@tool(ToolSpec(name='record_weekly_check', version='1', input_model=WeeklyArgs, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_weekly_resource,
    resolve_preconditions=lambda args, ctx: {'task': args.task, 'evaluation_id': args.evaluation_id},
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S))
async def record_weekly_check(action, ctx):
    """Record the weekly check of a FINISHED evaluation of the committed build. A failure that the previous weekly check did not
    have is new: it is alerted to the client's Inbox with the critic's findings. Only while the client's weekly schedule is
    stored and active; the same evaluation recorded twice is the same alert."""
    bound = _bound(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('improvement run binding changed')
    check = None if bound.check is None else partial(bound.check, action)
    return await asyncio.to_thread(partial(bound.improvement.execute, action, check=check, loop=asyncio.get_running_loop()))


def _weekly_loss():
    from brain.proposal import _lost_response_setup as seam
    return seam(note='record_weekly_check')


record_weekly_check = record_weekly_check.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(record_weekly_check.spec, record_weekly_check.fn, _weekly_loss),)})


# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
improvement_step = guarded(improvement_step)
# P14 offers ask_critic with its own text (tool_text.P14_DESCRIPTIONS); every other pack keeps this docstring byte for byte
from brain.tool_text import describe  # noqa: E402
ask_critic = describe(guarded(ask_critic))
record_weekly_check = guarded(record_weekly_check)
get_sample_world = guarded(get_sample_world)
