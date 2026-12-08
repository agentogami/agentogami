"""A person's own path for a write whose outcome is unknown (invariants 1, 3 and 6).

A run that ends `needs_reconciliation` holds a write the platform cannot say landed. Before this, only the operator command
(`agentogami reconcile`, hosts/reconcile.py) could record what happened, so a client's conversation stayed stuck. Two routes:

| Route | Body | Answer |
|---|---|---|
| `GET /api/runs/{run_id}/unknown` | | 200 `[UnknownOperation]`: the unknown writes of the run's tree, what was tried and where |
| `POST /api/operations/{op_id}/resolve` | `{resolution: applied | not_applied, digest, note?}` | 200 `UnknownOperation` |

Who: a person (a USER principal the deployment knows now, never a service, a trigger or a model) who may act on the run's
workspace: the run is attributed to a workspace and the person is exactly its owner, the same person whose own run it is (as
`GET /api/runs/{run_id}`); an action that needs the client's staff to approve (EXECUTE, `requires_client_staff`) needs
staff here too, as `kernel/policy/decisions.py` asks of its approver. A website visitor is never a workspace's owner. Anything else
is the same 404 as an id that does not exist.

What: the declaration is the person's own HTTP request (a verified event, invariant 1), bound to the digest of the action they
were shown (invariant 3: another digest is 409 and records nothing), recorded by dispatch's one resolution writer
(`OperatorQueue.resolve_operation`). It records evidence only: nothing is sent again (invariant 6). The run goes on only by the
existing explicit `POST /api/runs/{run_id}/resume`, and the resumed model reads the person's answer with "do not repeat it without
asking"; a new attempt of the write is a new call, with a new approval when its tool asks for one. No tool reaches these routes:
they take a person's bearer token, which no model sees.
"""
# No `from __future__ import annotations`: FastAPI resolves the route-local annotations (RunId, the actor) at definition.
from typing import TYPE_CHECKING, Annotated, Literal, Optional

from fastapi import APIRouter, Depends, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, StringConstraints, ValidationError
from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.contracts import Conflict, EffectClass, NotFound, Operation, OperationResolution, Principal, PrincipalKind
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope, run_tree

if TYPE_CHECKING:
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.wiring import Kernel

# NET-NEW (docs/REFERENCE-PARAMETERS.md): the person's note, as long as an approval's note (MAX_NOTE_CHARS).
from agentogami.kernel.policy.decisions import MAX_NOTE_CHARS as MAX_RESOLUTION_NOTE_CHARS

_Digest = Annotated[str, StringConstraints(strict=True, pattern=r"^[0-9a-f]{64}$")]


class UnknownOperation(BaseModel):
    """One unknown write as the person is shown it: what the platform tried (the tool and its reviewer text, the words an
    approval card shows) and where (the system its resource names), with the digest a resolution must name. Never its
    arguments, its receipt or a value beyond what the card showed."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    op_id: str
    run_id: str
    tool: str
    description: str
    destination: Optional[str]
    digest: str
    status: Literal["unknown", "resolved"]
    resolution: Optional[Literal["applied", "not_applied", "compensated"]] = None


def _view(operation: Operation) -> UnknownOperation:
    system = (operation.resource_key or "").split(":", 1)[0] or None
    return UnknownOperation(op_id=operation.op_id, run_id=operation.run_id, tool=operation.tool,
                            description=operation.description, destination=system, digest=operation.digest,
                            status=operation.status.value,
                            resolution=None if operation.resolution is None else operation.resolution.value)


class ResolveBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    resolution: Literal["applied", "not_applied"]
    digest: _Digest
    note: Optional[Annotated[str, StringConstraints(max_length=MAX_RESOLUTION_NOTE_CHARS)]] = None


async def _may_act(uow, authority: "Authenticator", actor: Principal, run_id: str, operation: Optional[Operation] = None) -> None:
    """'s rule (the module docstring), read from trusted state only; `NotFound` otherwise."""
    if actor.kind is not PrincipalKind.USER:
        raise NotFound("no run")
    try:
        current = await authority.current(actor.client_id, actor.tenant_id, actor.subject_id)
    except Exception:
        current = None
    if current is None or (current.principal.client_id, current.principal.tenant_id, current.principal.subject_id,
                           current.principal.kind) != (actor.client_id, actor.tenant_id, actor.subject_id, actor.kind):
        raise NotFound("no run")
    runs = tables.runs
    row = (await uow.session.execute(select(runs.c.principal, runs.c.workspace_id, runs.c.workspace_owner_subject_id).where(
        runs.c.run_id == run_id, *in_scope(runs, uow.scope)))).mappings().first()
    if (row is None or row["workspace_id"] is None or row["workspace_owner_subject_id"] != actor.subject_id
            or row["principal"].get("subject_id") != actor.subject_id or row["principal"].get("kind") != "user"):
        raise NotFound("no run")
    if operation is not None and (operation.effect is EffectClass.EXECUTE or operation.preconditions.get(
            "requires_client_staff") is True) and current.client_staff is not True:
        raise NotFound("no run")


def unknown_router(kernel: "Kernel", authenticator: "Authenticator") -> APIRouter:
    from agentogami.hosts.api import RunId, _json_body, bearer
    from agentogami.kernel.dispatch.resolution import OperatorQueue

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    queue = OperatorQueue(kernel.host.units, authenticator, clock=kernel.clock)
    router = APIRouter(prefix="/api")

    async def body(request: Request, _principal: actor) -> ResolveBody:
        try:
            data = _json_body(await request.body(), request.headers.get("content-type"))
        except ValueError:
            raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
        try:
            return ResolveBody.model_validate(data)
        except ValidationError as refused:
            raise RequestValidationError([
                {**error, "loc": ("body", *error["loc"])}
                for error in refused.errors(include_url=False, include_input=False, include_context=False)
            ]) from None

    @router.get("/runs/{run_id}/unknown")
    async def unknown(run_id: RunId, principal: actor) -> JSONResponse:
        ops = tables.operations
        async with kernel.host.units(scope_of(principal)) as uow:
            await _may_act(uow, authenticator, principal, run_id)
            # The run's tree, as the stopping rule reads it: a delegated child's unknown write stops this run too, so
            # the person sees it here (each one is resolved by its own op id, the child run's owner checked by `resolve`).
            rows = (await uow.session.execute(select(ops).where(
                ops.c.run_id.in_(run_tree(run_id, uow.scope)), ops.c.status == "unknown", ops.c.effect != EffectClass.READ.value,
                *in_scope(ops, uow.scope)).order_by(ops.c.created_at, ops.c.op_id))).mappings().all()
            found = [Operation.model_validate(dict(row)) for row in rows]
            for operation in found:
                await _may_act(uow, authenticator, principal, run_id, operation)
        return JSONResponse([_view(operation).model_dump(mode="json") for operation in found])

    @router.post("/operations/{op_id}/resolve")
    async def resolve(op_id: RunId, principal: actor, decision: Annotated[ResolveBody, Depends(body)]) -> JSONResponse:
        async def authorize(uow, operation):
            await _may_act(uow, authenticator, principal, operation.run_id, operation)
        evidence = {"source": "person", **({} if decision.note is None else {"note": decision.note})}
        try:
            result = await queue.resolve_operation(op_id, OperationResolution(decision.resolution), evidence, principal,
                                                   authorize=authorize, digest=decision.digest)
        except Conflict:
            raise HTTPException(409, "the operation is not unknown, or it is not the one shown") from None
        return JSONResponse(_view(result).model_dump(mode="json"))

    return router
