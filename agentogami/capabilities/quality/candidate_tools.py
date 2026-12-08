"""04.99/05.37: the single typed candidate edit tool, with no oracle API."""
from urllib.parse import quote

from agentogami.contracts import ApprovalNever, EffectClass, GuardViolation, NotFound, ToolBinding, ToolOutcome, ToolSpec
from .candidate import CandidateRequest
from .models import digest
from .workspace_arg import prepared_workspace
from .service import LockBusy, busy_refusal


def make_candidate_tool(publication, *, idempotency_window_s):
    async def callback(action, context):
        """Make a candidate version of the committed build: the given instructions or model-role edits, with reasons. A
        candidate is a draft only: it is neither self-tested under the build's own tasks nor delivered. A change the
        client takes live is a new build they approve (propose_agent_ops, brain.build_agent), whose card shows what
        changed. Needs the build's improvement task (the status line names it)."""
        try:
            return await publication.edit_candidate(action)
        except LockBusy as refused:
            return busy_refusal(refused)   # a snapshot read, then one unit (`busy_refusal`)
        except (GuardViolation, NotFound, ValueError) as refused:
            # P20 (live s-gate8-faq): every refusal here precedes the candidate's commit (its transaction rolls back), so
            # it is a no-effect failure with its named reason, never an uncertain outcome that sticks the run.
            text = ' '.join(str(refused).split())[:1000] or type(refused).__name__   # P58: a refusal is read whole
            return ToolOutcome.no_effect_failure(model_result=text)
    spec = ToolSpec(name='edit_candidate',version='1',input_model=CandidateRequest,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),approval=ApprovalNever(),
        resolve_resource=lambda args,ctx:'quality:workspace:'+quote(prepared_workspace(publication,args,'edit_candidate'),safe='')+':candidate',
        resolve_preconditions=lambda args,ctx:{'request_sha256':digest(args),
                                               'workspace_id':prepared_workspace(publication,args,'edit_candidate')},
        idempotency_window_s=idempotency_window_s)
    from agentogami.capabilities.quality.fixture import QualityLostResponseFixture
    return ToolBinding(spec=spec,fn=callback,fixtures=(QualityLostResponseFixture(spec,callback,publication),))
