"""05.31: owner-only original request projection on existing workspace results."""
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from agentogami.contracts import RunResult
from agentogami.hosts.run_citations import Citation, run_citations
from agentogami.kernel.context.work import WorkRecommendation
from agentogami.kernel.events.registry import SHOWN_FAILURE_REASONS, ShownFailureReason
from agentogami.kernel.policy import scope_of
from agentogami.kernel.policy.conversation import MAX_ATTACHMENTS_ELEVATED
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


async def _failure_reason(kernel, principal, run_id) -> str | None:
    """The reason code of the run's last `run.failed` event, when it is one of the registry's fixed codes, else `None`."""
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        payload = (await uow.session.execute(select(events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "run.failed")
            .order_by(events.c.seq.desc()).limit(1))).scalar_one_or_none()
    reason = payload.get("reason") if isinstance(payload, dict) else None
    return reason if isinstance(reason, str) and reason in SHOWN_FAILURE_REASONS else None


async def workspace_run_result(kernel, principal, workspace_id, run_id, *, cited=False):
    """The run's result for its owner. `cited` (the agent run read) adds the sources of a completed answer (P39); a failed run
    names its fixed failure reason when it has one."""
    result = await kernel.runtime.result(run_id, principal)
    raw = result.model_dump(mode="json")
    if result.status.value == "failed":
        reason = await _failure_reason(kernel, principal, run_id)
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
