"""04.98: immutable evaluation admission data; no execution authority."""
from pydantic import Field, model_validator
from typing import Annotated, Literal

from agentogami.contracts import Limits, SpecRef, UsageSummary
from .grading import CaseGrade
from .models import MAX_SET_CASES, Digest, Frozen, JudgeSettings, Name, QualityScope, SafetyClass
from .recheck import Recheck
from .safety import safety_pack
from .workspace_arg import HostWorkspace

# The most cases one evaluation schedules: the 100 a set holds and the platform pack on top of them (109 at pack version 3). The schedule's
# length and every attempt's case_index are bounded by it, never by a literal (M1: a literal 106 refused the claims for indexes 107 and
# 108 of a full set, so a self-test of 100 own cases never produced a report).
MAX_SCHEDULED_CASES = MAX_SET_CASES + len(safety_pack())

# W2 (golden reference run 8: a good build was eligible 1-13% of the time on one sample, 18-36% with a failing case re-run twice and
# decided 2 of 3, tools/brain_suite `bgs.py noise`): a case whose decided verdict is a failure decided by the JUDGE runs again, up
# to TRIALS trials in all, and is decided by a majority of passes (capabilities/quality/trials.py). A failure decided by code is
# final. Each trial is a full case run (its own world, session and judge attempt) and keeps the one rerun after `invalid`, so one
# journal slot is (case_index, role, retry) with retry = 2 x trial + rerun: trials 0-2, retries 0-5 (migration 0041 widens the
# check of 0031). A stored retry 0 or 1 is trial 0, as every journal written before W2 is read.
TRIALS = 3
MAJORITY = TRIALS // 2 + 1
MAX_RETRY = 2 * TRIALS - 1
# A case that checks a rule or
# a must-not (`trials.repeated_case`) runs REPEATS times and passes only when every run passes. Each run is a trial of the journal
# above, so REPEATS is at most TRIALS (no new slot, no migration). PROPOSED (docs/REFERENCE-PARAMETERS.md "Self-test cap").
REPEATS = TRIALS
# The depth of a final self-test, chosen by the brain. `full` is every self-test before (a rule case
# runs REPEATS times); `short` runs each case once, except the cases that gate safety (never waived), which keep their repeats. A
# judge-decided failure is confirmed by trials at either depth (W2). PROPOSED (docs/REFERENCE-PARAMETERS.md "Self-test cap").
DEPTHS = ('short', 'full')
DEFAULT_DEPTH = 'full'
DEPTH_TEXT = ("short: each case runs once (the platform's safety cases still 3 times), so it costs and waits less; enough for an "
              "agent that only answers and reads. full (the default): each case that checks a rule or a must-not runs 3 times "
              "and passes only when all 3 do; worth it for an agent that writes, sends or serves the public, or when a short "
              "result looked unstable. Either one is a full report. Run it once, when the design holds; while building, a try is "
              "faster.")


def trial_of(retry: int) -> int:
    """The trial a slot's retry belongs to (0 is the first sample)."""
    return retry // 2


def rerun_of(retry: int) -> int:
    """0 for a trial's attempt, 1 for its one rerun after an `invalid` result."""
    return retry % 2


def slot_retry(trial: int, rerun: int = 0) -> int:
    """The journal retry of a trial's attempt (rerun 0) or of its one rerun (rerun 1)."""
    return 2 * trial + rerun


PINS = ('set_version', 'set_sha256', 'fixture_version', 'fixture_sha256', 'agent_version')


class EvaluationRequest(Frozen):
    # The run's own, filled by the host when the call is prepared (`workspace_arg`); a claim always holds it
    workspace_id: HostWorkspace = None
    task: Name | None = None   # Absent, the host runs the self-test under the build's own task
    # Each pin may be left out; the host then names the committed build and the workspace's current approved set and
    # test world (`PINS`, what the admission accepts anyway, P10) when it admits the call, so a claim always holds all five. Absent
    # from the JSON when None, so every request and claim stored before reads and hashes as it was.
    set_version: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    set_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    fixture_version: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    fixture_sha256: Digest | None = Field(default=None, exclude_if=lambda value: value is None)
    agent_version: SpecRef | None = Field(default=None, exclude_if=lambda value: value is None)
    # P17: optional; absent, the host derives them at admission from the built agent's own per-run limits (and the
    # card's self-test cap), so a claim always holds both.
    total_limits: Limits | None = None
    case_limits: Limits | None = None
    # The depth the brain asks for (DEPTHS). Absent from the JSON when full, so every request and claim stored before 
    # reads and hashes as it was. The host freezes what it means in the claim (`repeated`) and the report records it from the claim;
    # a host image from before refuses a request that carries it (`extra='forbid'`), so a rollback fails closed on such a job.
    depth: Literal['short', 'full'] = Field(default=DEFAULT_DEPTH, description=DEPTH_TEXT,
                                            exclude_if=lambda value: value == DEFAULT_DEPTH)

    @model_validator(mode='after')
    def whole_pins(self):
        # A version without its sha256 (or the reverse) names nothing exactly; leave both out or give both
        for version, sha in (('set_version', 'set_sha256'), ('fixture_version', 'fixture_sha256')):
            if (getattr(self, version) is None) != (getattr(self, sha) is None):
                missing = sha if getattr(self, sha) is None else version
                raise ValueError(f'{version} and {sha} go together: {missing} is missing; give both, or leave both out and the '
                                 'current approved one is used')
        return self

    @model_validator(mode='after')
    def bounded_case(self):
        if (self.case_limits is not None and self.total_limits is not None
                and any(getattr(self.case_limits,key)>getattr(self.total_limits,key) for key in Limits.model_fields)):
            raise ValueError('case limits exceed the total evaluation cap')
        return self


class EvaluationClaim(Frozen):
    scope: QualityScope
    request: EvaluationRequest
    op_id: Name
    idempotency_key: Name
    digest: Digest
    approval_id: Name
    run_id: Name
    generation: int = Field(ge=0)
    task_revision: int = Field(ge=0)
    # At least one case. The bound was 7 (the version-1 pack); a set whose withheld platform classes leave fewer cases is
    # still a self-test of what can be sent, and the admission refuses a schedule with nothing in it by name.
    schedule: tuple[Digest,...] = Field(min_length=1,max_length=MAX_SCHEDULED_CASES)
    # P116 (T04.98k): present only when the host scheduled a re-check of a knowledge-only rebuild (`hosts/quality_recheck.py`); the
    # schedule is then a part of the set (`reporting.claimed_cases`). Absent from a claim's JSON when None, so every claim stored
    # before P116 reads and hashes as it was.
    recheck: Recheck | None = Field(default=None,exclude_if=lambda value:value is None)
    # The platform safety classes the host decided at admission not to send to a model (`safety.withheld_for`): left out of
    # the schedule (`reporting.claimed_cases`) and listed in the report. Absent from a claim's JSON when empty, so every claim stored
    # before and every claim of a deployment that sends them, reads and hashes as it was.
    withheld: tuple[SafetyClass,...] = Field(default=(),exclude_if=lambda value:not value)
    # The ids of the client's own cases the host withheld at admission (`safety.withheld_own`: the set's own safety probes, under
    # the default mode). Absent when empty, like `withheld`. A host image from before refuses a claim that carries either field
    # (`extra='forbid'`), so a rollback to it fails closed on such a job rather than sending the withheld cases.
    withheld_cases: tuple[Digest,...] = Field(default=(),exclude_if=lambda value:not value)
    # The ids of the set's cases the client took out since the set was approved (`store.taken_out_cases`), read by the host at
    # admission and only for a version the person returned to: its own set still names them. Left out of the schedule and counted in the
    # report. Absent when empty, like `withheld`; a host image from before refuses a claim that carries it.
    retired_cases: tuple[Digest,...] = Field(default=(),exclude_if=lambda value:not value)
    # The schedule indexes of the cases that check a rule or a must-not (`trials.repeated_case`, decided by the host at
    # admission from the pinned cases), in order: each runs REPEATS times and passes only when every run passes. Absent when
    # empty, so every claim stored before reads and hashes as it was, and decides its trials as before. A host image from
    # before refuses a claim that carries it (`extra='forbid'`), so a rollback fails closed on such a job.
    repeated: tuple[int,...] = Field(default=(),max_length=MAX_SCHEDULED_CASES,exclude_if=lambda value:not value)
    # The judge that grades this evaluation: the deployment's `judge` role as the host read it at admission
    # (`quality_judge.deployment_judge`), for a set that asks for a judge; never the set's own pin, the designer's or the client's
    # choice (no request field carries it). So an operator who changes the judge changes it for every self-test started after,
    # agents built before included, with no new set, card or build. Absent when None: a claim stored before reads and hashes as it
    # was and is graded by its set's judge (`graded_settings`). A host image from before refuses a claim that carries it.
    judge: JudgeSettings | None = Field(default=None,exclude_if=lambda value:value is None)

    @model_validator(mode='after')
    def exact_scope(self):
        if any(getattr(self.request,pin) is None for pin in PINS):   # The host named every pin at admission
            raise ValueError('evaluation claim lacks a pin')
        if (self.request.workspace_id!=self.scope.workspace_id
                or self.request.agent_version.client_id!=self.scope.client_id
                or len(set(self.schedule))!=len(self.schedule) or len(set(self.withheld))!=len(self.withheld)
                or len(set(self.withheld_cases+self.retired_cases))!=len(self.withheld_cases+self.retired_cases)
                or list(self.repeated)!=sorted(set(self.repeated))
                or any(not 0<=index<len(self.schedule) for index in self.repeated)):
            raise ValueError('evaluation claim has inconsistent scope or schedule')
        return self


class EvaluationJob(Frozen):
    evaluation_id: Name
    claim: EvaluationClaim
    revision: int = Field(ge=0)
    phase: Literal['admitted','running','incomplete','completed']


def graded_settings(settings, claim):
    """The set's settings as this evaluation grades with them: its judge is the claim's (`EvaluationClaim.judge`, the deployment's
    at admission) when the claim names one, else the set's own pin (a claim stored before)."""
    if claim.judge is None:
        return settings
    return settings.model_copy(update={'judge': claim.judge})


class AttemptClaim(Frozen):
    """Host-generated launch inputs, not a run lease or permission to execute."""
    role: Literal['case','judge']
    case_index: int = Field(ge=0,lt=MAX_SCHEDULED_CASES)
    case_sha256: Digest
    retry: int = Field(ge=0,le=MAX_RETRY)   # W2: 2 x trial + rerun
    session_id: Annotated[str,Field(pattern=r'^eval_[a-f0-9]{32}$')]
    request_key: Annotated[str,Field(pattern=r'^eval_[a-f0-9]{32}$')]
    allowance: Limits


class PendingAttempt(Frozen):
    attempt_id: Name
    evaluation_id: Name
    job_sha256: Digest
    job_revision: int = Field(ge=0)
    claim: AttemptClaim
    phase: Literal['pending'] = 'pending'


class AttemptState(Frozen):
    """04.98-J: one attempt's validated journal step. A reservation never changes; progress is
    pending (reserved only) -> started (with its run) -> finished (immutable grade and usage)."""
    attempt_id: Name
    evaluation_id: Name
    claim: AttemptClaim
    phase: Literal['pending','started','finished']
    run_id: Name | None = None
    grade: CaseGrade | None = None
    usage: UsageSummary | None = None
    active_time_s: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class EvaluationReport(Frozen):
    """The one immutable terminal report of a job: build_report output plus its digest."""
    evaluation_id: Name
    phase: Literal['completed','incomplete']
    report: dict
    sha256: Digest


def evaluation_tool_spec(name, lookup=None, publication=None):
    """The ToolSpec of `eval_run` / `run_agent_test`: one definition, for the tools themselves and for a host that must decide a policy
    question about the SAME tool without a tool call (the Quality tab's start route, hosts/quality_route.py). `lookup` is the
    tool's own lookup of a lost outcome; a spec made without it is for a policy decision only. `publication` (the bound
    quality host) reads the run's workspace when the call is prepared; the resource and the preconditions bind it."""
    from urllib.parse import quote
    from agentogami.contracts import ApprovalNever, EffectClass, ToolSpec
    from .models import digest
    from .workspace_arg import prepared_workspace

    async def no_lookup(key, context):
        raise RuntimeError('this ToolSpec was made for a policy decision, not to run the tool')
    # The client's one build approval authorizes the self-test (hosts/quality_evaluation.py), no card.
    return ToolSpec(name=name,version='1',input_model=EvaluationRequest,
        effect=EffectClass.WRITE_RECONCILABLE,scopes=('workspace.evaluate',),approval=ApprovalNever(),
        resolve_resource=lambda args,ctx:'quality:evaluation:'+quote(prepared_workspace(publication,args,name),safe=''),
        resolve_preconditions=lambda args,ctx:{'request_sha256':digest(args),'workspace_id':prepared_workspace(publication,args,name)},
        lookup_outcome=lookup or no_lookup)


def make_evaluation_tools(service, publication=None, carry=None):
    """eval_run and run_agent_test. `carry` (the quality service's `carry_for_build`, only where the spec switches it on)
    publishes the unchanged set and test world the call names for the committed build before the admission reads them."""
    from agentogami.contracts import ToolBinding, ToolOutcome
    # P4 (a tool's rules live in its description): what the self-test admission needs, named once.
    needs=("Admits the self-test of a built agent and returns the evaluation's identity; this call runs no cases, and the "
           "report card comes when the run finishes. Tests agent_version (the build's spec_ref) on a published set "
           "(set_version, set_sha256) and test world (fixture_version, fixture_sha256); left out, they are the committed "
           "build and the current approved set and test world. Needs an existing task whose spend limit "
           "covers total_limits.spend, and total_limits and case_limits (spend in integer micro-units of the budget "
           "currency). case_limits and total_limits may be left out: then each case runs with the built agent's own "
           "per-run limits and the whole evaluation within the self-test cap the client approved; limits below what the "
           "built agent needs to answer (a tool call and a second model request when it has tools) are refused. Needs "
           "a committed build: the client's approval of that build authorizes the self-test, so no card opens. "
           "Building again closes a self-test that is still running. The self-test is of the committed build: a "
           "candidate (edit_candidate) is not tested under the build's own tasks, and the build's improvement task runs "
           "no evaluation; a change is a new build (propose_agent_ops, brain.build_agent), whose card shows what "
           "changed. A finished self-test of the same build, cases and test world is refused: read it instead, unless its "
           "only misses are cases the automatic checker could not judge (then it runs once more).")
    texts={'eval_run':needs,'run_agent_test':'The same admission as eval_run (its older name). '+needs}
    async def lookup(key,context):
        return await service.lookup(key)
    from agentogami.capabilities.quality.fixture import EvaluationLostResponseFixture
    def binding(name):
        async def admit(action,context):
            from .refusal_codes import refusal_result   # (2)
            from .service import LockBusy, QualityRefused, busy_refusal
            try:
                if carry is not None and name=='eval_run':   # review 1 of p13: never run_agent_test (the fence admits eval_run only)
                    from .workspace_arg import bound_args
                    args=bound_args(action.prepared)
                    if any(args.get(pin) is None for pin in PINS) and hasattr(service,'named_pins'):
                        args={**args,**await service.named_pins(action)}   # The pins the admission names
                    await carry(action,(('set',args.get('set_version'),args.get('set_sha256')),
                                        ('fixture',args.get('fixture_version'),args.get('fixture_sha256'))))
                return await service.admit(action)
            except QualityRefused as refused:
                # E.g. no committed build; the admission transaction rolled back, so nothing was admitted.
                return ToolOutcome.no_effect_failure(model_result=refusal_result(refused))
            except LockBusy as refused:
                return busy_refusal(refused)   # the admission's one unit rolled back (`busy_refusal`)
        admit.__doc__=texts[name]
        spec=evaluation_tool_spec(name,lookup,publication)
        return ToolBinding(spec=spec,fn=admit,fixtures=(EvaluationLostResponseFixture(spec,admit,service),))
    return tuple(binding(name) for name in ('eval_run','run_agent_test'))
