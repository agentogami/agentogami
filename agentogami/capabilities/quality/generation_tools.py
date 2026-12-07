"""04.96: generation writes through the single native quality draft service."""
from urllib.parse import quote

from agentogami.contracts import ApprovalNever, EffectClass, ToolBinding, ToolOutcome, ToolSpec
from .refusal_codes import refusal_result   # (2)
from .service import LockBusy, QualityRefused, busy_refusal
from .generation import GenerationRequest
from .models import digest
from .workspace_arg import prepared_workspace


def make_generation_tool(service, *, idempotency_window_s, publication=None):
    async def propose(action, context):
        """Generate draft test cases in code from the sources you name (an upload; a passage's quality_source, passed unchanged; an approved SQL sample; a recorded shop read) and the tiles to cover, saved as one draft set (draft_id; expected_revision null for a new draft). With several tiles each source names its own tile. Returns the draft's revision and sha256, not its cases: approve_quality_set publishes it by draft_id, expected_revision and that sha256; a draft is used by no test until it is published."""
        try:
            return await service.propose(action)
        except QualityRefused as refused:
            # P8: a draft revision that does not match is refused in the draft's own transaction (rolled back): no effect.
            return ToolOutcome.no_effect_failure(model_result=refusal_result(refused))
        except LockBusy as refused:
            return busy_refusal(refused)   # read-only preparation, then one stage transaction (`busy_refusal`)

    spec = ToolSpec(name='propose_cases',version='1',input_model=GenerationRequest,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),approval=ApprovalNever(),
        resolve_resource=lambda args,ctx:'quality:workspace:'+quote(prepared_workspace(publication,args,'propose_cases'),safe='')+':set:'+quote(args.draft_id,safe=''),
        resolve_preconditions=lambda args,ctx:{'workspace_id':prepared_workspace(publication,args,'propose_cases'),'draft_id':args.draft_id,
            'kind':'set','revision':args.expected_revision,'request_sha256':digest(args)},
        idempotency_window_s=idempotency_window_s)
    from agentogami.capabilities.quality.fixture import QualityLostResponseFixture
    return ToolBinding(spec=spec,fn=propose,fixtures=(QualityLostResponseFixture(spec,propose,service),))
