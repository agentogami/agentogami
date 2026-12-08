"""04.95 / 05.38: reviewed source metadata; execution remains a separate action."""
from pydantic import Field

from agentogami.contracts import ApprovalAlways, EffectClass, ToolBinding, ToolSpec
from .models import Frozen, Name


class ScaffoldApproval(Frozen):
    workspace_id: Name
    name: str = Field(pattern=r'^[a-z][a-z0-9_]{0,63}$')
    version: int = Field(ge=1)
    approval_hash: str = Field(pattern=r'^sha256:[0-9a-f]{64}$')
    test_op_id: Name


def make_scaffold_registration_tool(publication, *, idempotency_window_s):
    async def register(action, context):
        """Register the exact reviewed scaffold after its native test and human approval."""
        return await publication.register_scaffold(action)
    spec = ToolSpec(name='approve_scaffold_tool',version='1',input_model=ScaffoldApproval,
        effect=EffectClass.WRITE_IDEMPOTENT,scopes=('workspace.propose',),approval=ApprovalAlways(),
        resolve_resource=lambda args,ctx:'scaffold:workspace:'+args.workspace_id+':'+args.name,
        resolve_preconditions=lambda args,ctx:{**args.model_dump(mode='json'),'requires_client_staff':True},
        # review 1: the card says what it registers (it read only the tool's generic verb); the args the digest binds
        describe=lambda args:(f"Register the reviewed tool {args.name} version {args.version} for this agent "
                              f"(reviewed code {args.approval_hash[:19]}, tested in run {args.test_op_id[:12]})"),
        idempotency_window_s=idempotency_window_s)
    from agentogami.capabilities.quality.fixture import QualityLostResponseFixture
    return ToolBinding(spec=spec,fn=register,fixtures=(QualityLostResponseFixture(spec,register,publication),))
