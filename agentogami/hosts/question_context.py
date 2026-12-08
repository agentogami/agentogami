"""05.15: read a terminal question's authenticated, immutable session binding."""
from typing import Annotated, Literal

from fastapi import APIRouter, Depends
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from agentogami.contracts import NotFound, Principal, RunStatus
from agentogami.kernel.compose.questions import QuestionAnswer
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.request_keys import request_key_digest


class QuestionContext(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    session_id: str
    mode: Literal["chat", "work"]
    output: QuestionAnswer
    answerable: bool
    continuation_run_id: str | None = None


async def read_question_context(kernel, run_id: str, principal: Principal) -> QuestionContext:
    # Runtime owns subject/operator visibility; a second scoped read exposes
    # only immutable identity. Query/model data cannot select session or mode.
    result = await kernel.runtime.result(run_id, principal)
    if result.status is not RunStatus.COMPLETED:
        raise NotFound("no completed question")
    try:
        output = QuestionAnswer.model_validate(result.output)
    except ValidationError:
        raise NotFound("no completed question") from None
    async with kernel.host.units(scope_of(principal)) as uow:
        run = await uow.runs.get(run_id)
        latest = await uow.runs.session_holder(run.session_id)
        requests, runs = tables.run_requests, tables.runs
        # Read the same durable, identity-scoped key used by native start's
        # Runtime._reserve; a session's latest run is not a reply binding.
        continuation = (await uow.session.execute(select(runs.c.run_id).select_from(
            requests.join(runs, (requests.c.run_id == runs.c.run_id)
                & (requests.c.client_id == runs.c.client_id)
                & (requests.c.tenant_id == runs.c.tenant_id))
        ).where(
            requests.c.client_id == run.client_id,
            requests.c.tenant_id == run.tenant_id,
            requests.c.subject_id == run.principal.subject_id,
            requests.c.request_key == request_key_digest(f"question:{run_id}"),
            runs.c.principal["client_id"].astext == run.principal.client_id,
            runs.c.principal["tenant_id"].astext == run.principal.tenant_id,
            runs.c.principal["subject_id"].astext == run.principal.subject_id,
            runs.c.principal["kind"].astext == run.principal.kind.value,
            runs.c.session_id == run.session_id,
            runs.c.mode == run.mode,
            runs.c.run_id != run_id,
            runs.c.parent_run_id.is_(None),
            runs.c.root_run_id == runs.c.run_id,
        ))).scalar_one_or_none()
    if continuation is not None:
        # The durable association is not a visibility grant. Runtime owns
        # current subject/operator visibility for the successor as well.
        await kernel.runtime.result(continuation, principal)
    return QuestionContext(run_id=run_id, session_id=run.session_id, mode=run.mode,
        output=output, answerable=latest is not None and latest.run_id == run_id,
        continuation_run_id=continuation)


def question_context_router(kernel, authenticator):
    from agentogami.hosts.api import RunId, bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api/runs", tags=["questions"])

    @router.get("/{run_id}/question-context")
    async def context(run_id: RunId, principal: actor) -> QuestionContext:
        return await read_question_context(kernel, run_id, principal)

    return router
