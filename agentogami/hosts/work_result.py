"""05.31: owner-only original request projection on existing workspace results."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from agentogami.contracts import RunResult
from agentogami.hosts.run_citations import Citation, run_citations
from agentogami.hosts.run_refusal import shown_failure_reason
from agentogami.kernel.context.work import WorkRecommendation
from agentogami.kernel.events.registry import ShownFailureReason
from agentogami.kernel.policy.conversation import MAX_ATTACHMENTS_ELEVATED
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.workspace_reads import read_workspace_run_input
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope


class OriginalRunInput(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    run_id: str
    session_id: str
    input: Annotated[str, Field(min_length=1, strict=True)]
    mode: Literal["chat", "work"]
    attachment_refs: list[Annotated[str, Field(strict=True, pattern=r"^[0-9a-f]{32}$")]] = Field(max_length=MAX_ATTACHMENTS_ELEVATED)


class WorkspaceRunResult(RunResult):
    """Additive host projection; plain kernel RunResult remains unchanged."""
    original_request: OriginalRunInput | None = None
    # P39: the sources of a completed agent answer (hosts/run_citations.py); set by the agent run read only.
    citations: list[Citation] | None = None
    # Why a failed run failed, when its `run.failed` event names a fixed reason (`provider_auth`: the provider refused the
    # account or the key); absent otherwise. Studio reads it when the page opens after the run ended and saw no event.
    failure_reason: ShownFailureReason | None = None
    # A completed run the platform drove itself (`host_body` in its admission, never read from its text): its output is the platform's
    # own note and no message of the conversation. Set by the design conversation's run read only; absent for every turn.
    host_started: bool = False


async def host_started(kernel, principal, run_id) -> bool:
    """Whether the platform drove run `run_id` itself, by its own admission record, in the principal's scope."""
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        payload = (await uow.session.execute(select(events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "run.admitted"))).scalars().first()
    return isinstance(payload, dict) and payload.get("host_body") is not None


async def workspace_run_result(kernel, principal, workspace_id, run_id, *, cited=False):
    """The run's result for its owner. `cited` (the agent run read) adds the sources of a completed answer (P39); a failed run
    names its fixed failure reason when it has one."""
    result = await kernel.runtime.result(run_id, principal)
    raw = result.model_dump(mode="json")
    if result.status.value == "failed":
        reason = await shown_failure_reason(kernel, principal, run_id)
        if reason is not None:
            raw["failure_reason"] = reason
        return raw
    if result.status.value != "completed":
        return raw
    if cited:
        raw["citations"] = [citation.model_dump(mode="json") for citation in await run_citations(kernel, principal, run_id)]
    try:
        WorkRecommendation.model_validate(result.output)
    except ValidationError:
        return raw
    original = await read_workspace_run_input(kernel.host.units, principal, workspace_id, run_id,
        max_input_bytes=kernel.host.settings.max_body_bytes)
    if original is not None:
        raw["original_request"] = OriginalRunInput.model_validate(original).model_dump(mode="json")
    return WorkspaceRunResult.model_validate(raw).model_dump(mode="json", exclude_unset=True)
