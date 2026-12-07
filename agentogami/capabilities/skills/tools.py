"""04.24: declaration only; durable pending approval is the staged proposal."""
from pydantic import BaseModel, ConfigDict, Field
from urllib.parse import quote

from agentogami.contracts import ApprovalAlways, EffectClass, GuardViolation, ToolBinding, ToolSpec


class Proposal(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)
    name: str = Field(min_length=1, max_length=64)
    files: dict[str, str] = Field(min_length=1, max_length=256)


def conditions(args, context):
    facts = getattr(context, '_skill_facts', None)
    if facts is None or facts['name'] != args.name:
        raise GuardViolation('skill proposal requires its trusted owned project')
    return facts


def make_tool(binding, *, timeout_s, idempotency_window_s):
    def resource(args,context):
        facts=conditions(args,context)
        return ('skill:repository:'+quote(facts['repository'],safe='')+':'+args.name
            if 'task_id' in facts else 'skill:workspace:'+facts['workspace_id']+':'+args.name)
    async def propose_skill(action, context):
        """Propose SKILL.md and scripts; inactive until the project's owner approves.

        Keep reusable non-trivial workflows here. Scripts run only through
        run_in_sandbox or run_code, never when the skill is loaded.
        Shared/brain playbooks require an associated active repository task;
        after approval use verify_task and the existing owner-approved open_pr.
        """
        return await binding.publish(action)

    spec = ToolSpec(name='propose_skill', version='1', input_model=Proposal,
        effect=EffectClass.WRITE_IDEMPOTENT, scopes=('tasks.write',), approval=ApprovalAlways(),
        timeout_s=timeout_s, idempotency_window_s=idempotency_window_s,
        resolve_resource=resource,
        resolve_preconditions=conditions)
    from agentogami.capabilities.skills.fixture import SkillLostResponseFixture
    return ToolBinding(spec=spec, fn=propose_skill,
        fixtures=(SkillLostResponseFixture(spec, propose_skill, binding),))
