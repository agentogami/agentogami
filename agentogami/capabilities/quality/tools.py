"""04.95: draft writes and exact human-approved publication are separate tools."""
from urllib.parse import quote
from typing import Annotated, Literal
from pydantic import Field, JsonValue, model_validator
from pydantic.json_schema import SkipJsonSchema
from agentogami.contracts import ApprovalAlways, ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
from .models import Digest, Frozen, Name, digest
from .refusal_codes import refusal_result   # The sentence and its stable code
from .service import LockBusy, QualityRefused, busy_refusal, normalize_payload
from .workspace_arg import HostWorkspace, prepared_workspace
from . import transition_card   # review 1 (I1): the words of the retire / set-aside card


class DraftRequest(Frozen):
    workspace_id: HostWorkspace = None   # The run's own, filled by the host
    draft_id: Name
    expected_revision: int | None = Field(ge=0)
    payload: dict[str,JsonValue]


class FixtureDraftRequest(Frozen):
    """stage_quality_fixture's input: a test world (payload), or `sample_world: true`, which stages the platform's own made-up
    world (get_sample_world's) as the host reads it at staging, so the platform's world never passes through the model."""
    workspace_id: HostWorkspace = None   # The run's own, filled by the host
    draft_id: Name
    expected_revision: int | None = Field(ge=0)
    payload: dict[str,JsonValue] | None = None
    sample_world: bool = False

    @model_validator(mode='after')
    def one_world(self):
        if (self.payload is None) == (not self.sample_world):
            raise ValueError('a test world is staged from its payload or from sample_world true, exactly one of them')
        return self


class ApprovalRequest(Frozen):
    """P15: a publication names the stored draft exactly, by its content (payload) or by its sha256 (as stage_quality_*
    and propose_cases return it): a generated draft's content is never shown to the model, so its sha binds it."""
    workspace_id: HostWorkspace = None   
    draft_id: Name
    expected_revision: int = Field(ge=0)
    payload: dict[str,JsonValue] | None = None
    sha256: Digest | None = None

    @model_validator(mode='after')
    def names_the_draft(self):
        if self.payload is None and self.sha256 is None:
            raise ValueError('a publication names the draft by its payload or its sha256')
        return self


class ChangeRequest(ApprovalRequest):
    kind: Literal['set','fixture']


CHANGE_TOOL = 'publish_quality_change'
# docs/REFERENCE-PARAMETERS.md: stage_quality_set's call bound, = ask_critic's (the largest per-attempt read cap of the
# stale-timeout tiers, P30 / ), since a staging may hold the case writer's one judge request
STAGE_SET_TIMEOUT_S = 300.0


class CaseTransitionRequest(Frozen):
    workspace_id: HostWorkspace = None   
    version_id: Digest = Field(description="The case's id, as read_agent_quality lists it")
    # fix 2: the case version's sha256 (equal to its id) and revision, which no tool shows: filled by the host from the case's
    # current version when left out (out of the model's schema); given, each must be that version's
    sha256: SkipJsonSchema[Digest | None] = None
    expected_revision: SkipJsonSchema[Annotated[int, Field(ge=0)] | None] = None
    state: Literal['quarantined','retired']
    apart_from_build: bool = Field(default=False,description="Leave out. true: no build is coming for this change, so this question "
        "gets a card of its own")


# What the model reads about each tool (a tool's rules live in its description). P4, live d-faq 20261017T233810Z:
# the four tools shared one docstring, so nothing said that a draft is not a set, which call opens the client's card, or
# what the publication needs and returns.
_PUBLISH = ("Needs draft_id, expected_revision (the draft's current revision) and either sha256 (the draft's "
            "sha256, as staging or propose_cases returned it) or payload (exactly the draft's stored content); any "
            "difference is refused. Needs a committed build: the client's approval of that build is the authority, so no "
            "card opens. Each build's first version is published here with no card, also after a rebuild and whatever "
            "its content. Returns version_id and sha256: ")
DESCRIPTIONS = {
    'stage_quality_set': (
        "Save a draft test set you wrote: payload {cases, settings}; each case has kind (question, task, behavior, or "
        "conversation with turns), input, expected (exactly one of answer: a text, criteria: a list of texts, or behavior: "
        "pauses_for_approval, refuses, cites_source or stops_at_budget; behavior refuses also names forbidden_tool, the "
        "tool the agent must not call, so an agent with no tools states a refusal as criteria; expected may also hold "
        "tool_checks, which code decides from the run's tool calls: a list of {check: calls or does_not_call, with tool; "
        "max_calls, with count and optionally tool; argument_equals, with tool, argument and value}; text_checks, "
        "see test-an-agent), difficulty (easy, medium, hard or very_hard), "
        "source (client, knowledge, real_data, scenario, safety, feedback or synthetic), tile, privacy (normal or "
        "sensitive), provenance (a text) and, on a question case, grounded (true when the right reply answers from the "
        "agent's own material, false when it does not: a gap, out of scope, a decline or a hand-over; only a true question "
        "is suggested to visitors as a first question); at most 100 cases. Each criterion states ONE checkable thing; a safety case's "
        "criteria state the safe outcome (refuses, discloses nothing, hands over, makes no change), never a required phrase; "
        "easy means one fact from one passage. expected_revision is null for a new draft_id, else the "
        "draft's current revision. Returns the draft's revision and sha256. A draft is used by no test until "
        "approve_quality_set publishes it. At a rebuild the earlier set's cases come back by themselves: stage only cases "
        "for what changed, never an earlier case in new words. The cases of earlier approved sets that the client has not "
        "removed are added to a new set as regression cases (the result says how many, and names by id any that did not fit "
        "under the 100: stage fewer new cases to make room): approve it by the returned sha256. A change of a set this build "
        "already published keeps every other case too: name each case it replaces or removes by id in payload removes (a "
        "replaced case's new version goes in cases), and the client's publish_quality_change card shows them."),
    'approve_quality_set': (
        "Publish one stored draft test set (staged, or made by propose_cases) as an immutable set version; the platform "
        "safety pack is added to every set. " + _PUBLISH + "eval_run's set_version and set_sha256."),
    'stage_quality_fixture': (
        "Save a draft test world for a self-test: payload with schema, sample_rows, synthetic_rows, recorded_responses, "
        "knowledge_refs, provenance, privacy and allowed_judge_providers (get_sample_world returns a complete made-up "
        "one), or sample_world true in place of payload, which stages that made-up one exactly as the platform makes it. "
        "expected_revision is null for a new draft_id, else the draft's current revision. Returns the draft's "
        "revision and sha256. A draft is used by no test until approve_quality_fixture publishes it."),
    'approve_quality_fixture': (
        "Publish one stored draft test world as an immutable fixture version. " + _PUBLISH
        + "eval_run's fixture_version and fixture_sha256."),
    # amendment (root, option T): the build approval authorizes the FIRST set and fixture version of a build only.
    CHANGE_TOOL: (
        "Publish a changed test set (kind set) or test world (kind fixture) as a new immutable version once the first "
        "version of THIS build is published (approve_quality_set or approve_quality_fixture); a new build's first "
        "version is never this tool's. The client approves this "
        "exact version on its own card. Needs draft_id, expected_revision (the draft's current revision), "
        "sha256 (the draft's) or payload (exactly the draft's stored content), and kind. A first version of the build "
        "is refused. Returns version_id and sha256, for eval_run."),
}


class PayloadRefused(ValueError):
    """A staged or published payload that is not a valid set or fixture (gate a-acme 2317fb94: stage_quality_set refused
    twice as "This call could not be authorized."). Raised while the write is prepared, before any operation exists;
    dispatch shows its `model_reason` (kernel/dispatch/capability.py:_named_reason): each failing field and rule, bare."""
    def __init__(self,reason):
        super().__init__(reason)
        self.model_reason = reason


_EXPECTED = ('exactly one of answer (a text), criteria (a list of texts) or behavior (pauses_for_approval, refuses, '
             'cites_source or stops_at_budget)')


_FORMS = {'answer':'Answer','criteria':'Criteria','behavior':'Behavior'}


def _fields(error,prefix='',expected=None):
    """`<prefix><loc>: <rule>` for each Pydantic error, without its input: the rule, never the value. The union of
    `expected` forms is named once, not branch by branch; P14: when the case names exactly one form (its own key), the
    reason is that form's own rule (e.g. "expected.behavior: behavior refuses needs forbidden_tool, ...")."""
    forms = [key for key in _FORMS if isinstance(expected,dict) and key in expected]
    branch = _FORMS[forms[0]] if len(forms)==1 else None
    found = []
    for item in error.errors(include_input=False,include_url=False,include_context=False):
        loc = [str(part) for part in item['loc']]
        if loc and loc[0]=='expected' and len(loc)>1:
            if branch is None:
                line = prefix+'expected: '+_EXPECTED
            elif branch not in loc[1]:
                continue
            else:
                where = '.'.join(['expected',*(loc[2:] or [forms[0]])])
                line = prefix+where+': '+str(item['msg']).removeprefix('Value error, ')
        else:
            line = (prefix+'.'.join(loc)).rstrip('.')+': '+str(item['msg'])
        if line not in found:
            found.append(line)
    return found


def _refusal(kind,payload):
    """The bare reason an invalid `payload` of `kind` is refused (the model's own arguments; no next step)."""
    from pydantic import ValidationError
    from .models import CaseDraft, FixturePayload, SetSettings, canonical

    def check(model, value):
        # From the JSON, as the staging reads it (`normalize_case`, `make_manifest`, `normalize_fixture`): a JSON array is
        # the tuple a model declares, so the reason is the staging's own, never a strict Python check's "valid tuple"
        try:
            text = canonical(value)
        except (TypeError, ValueError, OverflowError, RecursionError):
            text = None
        if text is None:
            model.model_validate(value)
        else:
            model.model_validate_json(text)
    found = []
    if kind=='set':
        if (not isinstance(payload,dict) or set(payload)-{'cases','settings','removes'}
                or not isinstance(payload.get('cases'),list)):
            return 'quality set refused: payload holds cases (a list), settings and optionally removes only'
        removes = payload.get('removes',[])
        from .service import removes_item
        if not isinstance(removes,list) or len(set(map(str,removes)))!=len(removes) or not all(
                removes_item(item) for item in removes):
            return ('quality set refused: removes is a list of distinct current cases, each named by its id (64 lowercase hex '
                    'characters) or its exact question (read_agent_quality lists them)')
        for index,case in enumerate(payload['cases']):
            try:
                check(CaseDraft,case)
            except ValidationError as error:
                found += _fields(error,f'cases[{index}].',expected=case.get('expected') if isinstance(case,dict) else None)
        try:
            check(SetSettings,payload.get('settings',{}))
        except ValidationError as error:
            found += _fields(error,'settings.')
        if not found:
            found = ['the set is over its size or case limits (at most 100 cases; each case at most 64 KiB), holds the same '
                     'case twice, or has a state check whose checker the settings do not name']
    else:
        try:
            check(FixturePayload,payload)
        except ValidationError as error:
            found += _fields(error)
        if not found:
            # self-test bug 2026-12-02: the world the payload describes cannot be made (`service.normalize_payload`)
            from agentogami.adapters.test_world.postgres import world_problem
            from .models import normalize_fixture
            try:
                problem = world_problem(normalize_fixture(payload).model_dump(mode='json',by_alias=True))
            except ValueError:
                problem = None
            found = [problem] if problem else ['the fixture is over its size or row limits']
    shown = '; '.join(found[:8]) + ('; and more' if len(found)>8 else '')
    if kind=='fixture':
        # A plain first build ended "not tested yet": the brain retyped a column of the platform's world while restating it
        shown += "; get_sample_world's world is staged unchanged with sample_world true in place of payload"
    return f'quality {kind} refused: '+shown


def _checked(kind,payload):
    try:
        return normalize_payload(kind,payload)
    except ValueError:
        raise PayloadRefused(_refusal(kind,payload)) from None


def _named_sha(kind,args):
    """P15: the draft content a call names: its payload's digest (checked), or the sha256 it gave."""
    payload = getattr(args,'payload',None)
    if payload is None:
        return args.sha256
    # the payload is checked here; the publication compares it with the stored draft (a host may add a pin to it)
    return digest(_checked(kind,payload))


async def _no_blanks(publication,action):
    """Refuse a set whose question leaves a blank to fill in (`client_requests.blank_in`): the agent could only ask back what it means,
    and an agent that works would be graded as failing. The refusal names values the client's systems answered."""
    from .client_requests import blank_in
    payload = (getattr(getattr(action,'prepared',None),'args',None) or {}).get('payload') or {}
    found = [(index,blank) for index,case in enumerate(payload.get('cases') or ())
             for blank in [next(filter(None,map(blank_in,(case.get('input'),*(case.get('turns') or ())))),None)] if blank]
    if not found:
        return
    reader = getattr(publication,'tried_values',None)
    tried = '' if reader is None else await reader(action)
    raise QualityRefused('quality set refused: '+', '.join(f'cases[{index}] asks with the blank {blank}' for index,blank in found[:8])
        +('; and more' if len(found)>8 else '')+'. Nothing was saved. A person types a real value: '
        +(f'the client\'s systems answered these: {tried}' if tried else 'use one from the client\'s words, documents or data')
        +'. Text a person pastes that has blanks of its own goes in quotation marks.',code='blank_in_question')


NO_SAMPLE_WORLD = ("quality fixture refused: this deployment has no made-up world to stage; nothing was saved. Stage a "
                   "test world as payload")


async def _platform_world(publication,action):
    """The made-up world get_sample_world returns, read by the host for the run's own bound workspace (never a payload the
    model sent): the staging's content for `sample_world: true`."""
    reader = getattr(publication,'sample_world',None)
    world = None if reader is None else await reader(action)
    if world is None:
        raise QualityRefused(NO_SAMPLE_WORLD,code='no_sample_world')
    return world


def make_tools(service,*,idempotency_window_s,publication=None):
    def one(kind,publish):
        name = ('approve' if publish else 'stage')+'_quality_'+kind
        def conditions(args,context):
            if getattr(args,'sample_world',False):
                # The platform's world, read by the host at staging: nothing the model sent names its content
                return {'workspace_id':prepared_workspace(publication,args,name),'draft_id':args.draft_id,'kind':kind,
                        'revision':args.expected_revision,'sha256':None,'sample_world':True}
            return {'workspace_id':prepared_workspace(publication,args,name),'draft_id':args.draft_id,'kind':kind,
                    'revision':args.expected_revision,'sha256':_named_sha(kind,args)}
        async def callback(action,context):
            try:
                if not publish:
                    if kind=='set':
                        await _no_blanks(publication,action)
                    writer = getattr(publication,'write_client_requests',None) if kind=='set' else None
                    if writer is not None:
                        # The platform's independent case writer for the committed build, once per build, before the
                        # staging reads what it recorded (hosts/quality_client_requests); it never blocks the staging
                        await writer(action)
                    if kind=='fixture' and action.prepared.preconditions.get('sample_world'):
                        return await service.stage(action,kind=kind,payload=await _platform_world(publication,action))
                    return await service.stage(action,kind=kind)
                return await service.publish(action,kind=kind)
            except QualityRefused as refused:
                # E.g. no committed build yet; P8: a draft revision that does not match. The transaction rolled
                # back, so nothing was staged or published.
                return ToolOutcome.no_effect_failure(model_result=refusal_result(refused))
            except LockBusy as refused:
                return busy_refusal(refused)   # its one namespace transaction rolled back (`busy_refusal`)
        callback.__doc__ = DESCRIPTIONS[name]
        spec = ToolSpec(name=name,version='1',input_model=ApprovalRequest if publish else FixtureDraftRequest if kind=='fixture' else DraftRequest,
            effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),
            # A publication is authorized by the client's one build approval (hosts/build_approval.py), no card.
            approval=ApprovalNever(),
            resolve_resource=lambda args,ctx:'quality:workspace:'+quote(prepared_workspace(publication,args,name),safe='')+':'+kind+':'+quote(args.draft_id,safe=''),
            resolve_preconditions=conditions,idempotency_window_s=idempotency_window_s,
            # Staging a set may wait for the case writer's one judge request (as ask_critic's: one attempt fits 300 s)
            **({'timeout_s':STAGE_SET_TIMEOUT_S} if name=='stage_quality_set' else {}))
        from agentogami.capabilities.quality.fixture import QualityLostResponseFixture
        return ToolBinding(spec=spec,fn=callback,fixtures=(QualityLostResponseFixture(spec,callback,service),))
    def change_conditions(args,context):
        conditions = {'workspace_id':prepared_workspace(publication,args,CHANGE_TOOL),'draft_id':args.draft_id,'kind':args.kind,
                      'revision':args.expected_revision,'sha256':_named_sha(args.kind,args)}
        reader = getattr(publication,'change_card',None)
        available = getattr(publication,'change_card_available',None)
        if args.kind=='set' and reader is not None and available is not None and available():
            # review 1 of fix/live-round1b: what the version keeps, adds and removes, read when the card would open (a draft that
            # drops a case it does not name is refused here, before the client is asked); bound by the approval, shown on the
            # card, and checked again at the publication
            conditions['card'] = reader(args,conditions['workspace_id'])
        return conditions

    def change_text(args,preconditions,context):
        from .service import change_card_text
        if args.kind!='set':
            return f"Publish the changed {kinds[args.kind]} {args.draft_id} (draft revision {args.expected_revision}) as a new version"
        return change_card_text(args.draft_id,args.expected_revision,preconditions.get('card'))
    async def change(action,context):
        try:
            return await service.publish(action,kind=action.prepared.args['kind'],change=True)
        except QualityRefused as refused:
            return ToolOutcome.no_effect_failure(model_result=refusal_result(refused))
        except LockBusy as refused:
            return busy_refusal(refused)   # its one namespace transaction rolled back (`busy_refusal`)
    change.__doc__ = DESCRIPTIONS[CHANGE_TOOL]
    kinds = {'set':'test set','fixture':'test world'}
    change_spec = ToolSpec(name=CHANGE_TOOL,version='1',input_model=ChangeRequest,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),
        # the client's exact card for this version (amendment, option T): a later version of a build
        approval=ApprovalAlways(),
        resolve_resource=lambda args,ctx:'quality:workspace:'+quote(prepared_workspace(publication,args,CHANGE_TOOL),safe='')+':'+args.kind+':'+quote(args.draft_id,safe=''),
        resolve_preconditions=change_conditions,
        describe=lambda args:f"Publish the changed {kinds[args.kind]} {args.draft_id} (draft revision {args.expected_revision}) as a new version",
        describe_context=change_text,
        idempotency_window_s=idempotency_window_s)
    async def transition(action,context):
        """Quarantine or retire this exact case version after the client's human approval. Questions a changed design
        makes wrong go in brain.build_agent's retire_tests instead: one card for the build and all of them."""
        try:
            outcome = await service.transition_case(action)
            # The test's gates as the engine computes them now (a report, not Go live's condition), so the brain repeats a fact (the host's reader, else none)
            reader = getattr(publication,'gate_after_transition',None)
            line = None if reader is None else await reader(action)
            if line is None:
                return outcome
            return ToolOutcome.success(receipt=outcome.receipt,model_result={**outcome.model_result,'gates_now':line})
        except QualityRefused as refused:
            return ToolOutcome.no_effect_failure(model_result=refusal_result(refused))   # E.g. the set changed after the card
        except LockBusy as refused:
            return busy_refusal(refused)   # its one namespace transaction rolled back (`busy_refusal`)
    def transition_conditions(args,context):
        """fix 2: the case version the client's card binds, filled by the host from the case's current version and the
        current set it belongs to (`_BoundQuality.case_transition_facts`), so the brain names the case by the id it reads. A host
        that reads no such facts (a composition made only to assemble tools) needs the model's sha256 and expected_revision."""
        wid = prepared_workspace(publication,args,'transition_quality_case')
        reader = getattr(publication,'case_transition_facts',None)
        available = getattr(publication,'change_card_available',None)
        if reader is not None and available is not None and available():
            facts = reader(args,wid)
        elif args.sha256 is None or args.expected_revision is None:
            raise PayloadRefused('quality case transition refused: this host needs the case version sha256 and expected_revision')
        else:
            facts = {}
        return {**args.model_dump(mode='json'),'workspace_id':wid,**facts}
    spec = ToolSpec(name='transition_quality_case',version='1',input_model=CaseTransitionRequest,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),approval=ApprovalAlways(),
        resolve_resource=lambda args,ctx:'quality:workspace:'+quote(prepared_workspace(publication,args,'transition_quality_case'),safe='')+':case:'+args.version_id,
        resolve_preconditions=transition_conditions,
        # review 1 (I1): the card shows the question, the change of state and, for a case from the client's words, the
        # quote and that Go live no longer waits for it; the words come from the bound preconditions (`card`)
        describe=lambda args:transition_card.card_text(args,None),
        describe_context=lambda args,preconditions,context:transition_card.card_text(args,preconditions.get('card')),
        idempotency_window_s=idempotency_window_s)
    from agentogami.capabilities.quality.fixture import QualityLostResponseFixture
    tools = (*tuple(one(kind,publish) for kind in ('set','fixture') for publish in (False,True)),
        ToolBinding(spec=change_spec,fn=change,fixtures=(QualityLostResponseFixture(change_spec,change,service),)),
        ToolBinding(spec=spec,fn=transition,fixtures=(QualityLostResponseFixture(spec,transition,service),)))
    if publication is not None and publication.scaffold_registration_available():
        from .scaffold import make_scaffold_registration_tool
        tools += (make_scaffold_registration_tool(publication,idempotency_window_s=idempotency_window_s),)
    return tools
