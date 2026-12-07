"""05.17/D134 native READ draft consumer over the exact bound note snapshot."""
import asyncio
import json
from pydantic import BaseModel, ConfigDict
from agentogami.api import EffectClass, NEVER, ToolSpec, ToolOutcome, tool
from brain.bound_services import _BoundBrain
from brain.draft_check import check_draft
from brain.ext.workspace import WorkspaceError


class _Draft(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    draft: str
    full: bool = False


def compact_report(report) -> str:
    """Pass or fail, and the failing items only. The full report (validation, composition, catalog) is large and
    a pass needs none of it; `full: true` returns it whole. Ported
    (compact JSON tool returns, clipped before they enter the transcript), with changes: the failing items keep the
    report's own fields (rule, where, message, hint)."""
    failing = [item.model_dump(mode="json", exclude_none=True) for item in report.refusals]
    if report.validation is not None:
        failing += [item.model_dump(mode="json", exclude_none=True) for item in report.validation.refusals]
    body = {"ok": bool(report.ok)}
    if not report.ok and not failing:
        failing = [{"rule": "validation", "where": "draft", "message": "no validation report was produced for this draft"}]
    if failing:
        body["failing"] = failing
    return json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False)


@tool(ToolSpec(name="check_spec", version="1", input_model=_Draft,
    scopes=("tools.read",), effect=EffectClass.READ, approval=NEVER))
async def check_spec(action, ctx):
    """Check a draft against this deployment, authentic notes and complete research reads."""
    if not isinstance(ctx.deps, _BoundBrain):
        raise WorkspaceError("draft checks require the authenticated brain workspace")
    report = await asyncio.to_thread(check_draft, action.prepared.args["draft"],
        messages=ctx._messages, _notes=ctx.deps.notes)
    
    if action.prepared.args.get("full"):
        return ToolOutcome.success(model_result=json.dumps(report.model_dump(mode="json"), indent=2, sort_keys=True))
    return ToolOutcome.success(model_result=compact_report(report))


check_spec.fn._agentogami_platform_history_consumer = True


from brain.tool_text import describe  # noqa: E402  (Lane P: p11 rules live in the description)
# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
check_spec = describe(guarded(check_spec))
