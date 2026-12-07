"""05.55 / feedback on delivered answers, the per-agent switch and the review set's host routes.

| Route | Who | What |
|---|---|---|
| `POST /v1/feedback` | a bearer token of the deploy table | `{message_id, rating, comment?}`: rate a run's answer (the message id is the run's id) |
| `POST /widget/v1/feedback` | a widget visitor (token) | the same, for the chat page and the widget |
| `POST /api/feedback/flag` | client staff, or the owner of the run's agent | `{message_id, comment?, proper_answer?}`: the Flag button of Try & runs (the Studio host has no `/v1`); with the right answer, the item is raised for review |
| `GET/PUT /api/feedback/settings` | client staff; for one workspace also its owner | the on-by-default switch, per deployment or per workspace |
| `GET /api/feedback/review` | the same | the review set (and its count, for the Inbox's "N comments to review") |
| `POST /api/feedback/review/drop` | the same | drop review-set items |

- **Who may rate what.** The run must be visible to the caller through the runtime's own read (`Runtime.result`: another
  subject's run, another tenant's and an erased run are the same 404) and finished. An end user rates `up` or `down`;
  `flag` is the client's own (staff). A giver has one rating per run; it changes until the client's review takes it.
- **The switch.** Feedback is ON unless the deployment's or the workspace's switch says off (`feedback_settings`); off is 403
  and the chat page hides the thumbs. Only client staff change it.
- **Custody.** The row copies the run's 0027 origin pair (`workspace_id` and its owner), so the feedback custodian
  (`hosts/feedback_custody.py`) finds it with its workspace.
- **Hostile input.** A comment is redacted, bounded, stored quoted and never read as an instruction (`feedback_rows.py`).
- **Review set to cases** is the 04.95 path: the brain reads the set with `review_feedback`, drafts cases with
  `stage_quality_set` and the client approves the changed set on its own card (`publish_quality_change`, option T;
  the build's first set is `approve_quality_set`); `settle_draft` promotes inside that transaction.

"""

import logging
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy import select
from starlette.exceptions import HTTPException

from agentogami.capabilities.quality import feedback_rows as rows
from agentogami.contracts import TERMINAL_RUN_STATUSES, NotFound, Principal, PrincipalKind
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

__all__ = ["FeedbackBody", "FeedbackService", "feedback_router", "staff_feedback_router"]

logger = logging.getLogger(__name__)
_WORKSPACE = r"^ws_[0-9a-f]{12}$"


def _plain(value: str) -> str:
    if "\x00" in value:
        raise ValueError("must not contain a NUL character")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise ValueError("must be UTF-8 text (a lone surrogate is not)") from None
    return value


class FeedbackBody(BaseModel):
    """One rating: the run's id is the message id; `flag` is the client's own."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    message_id: Annotated[str, StringConstraints(pattern=r"\S", max_length=128), AfterValidator(_plain)]
    rating: Literal["up", "down", "flag"]
    comment: Annotated[str, StringConstraints(max_length=rows.MAX_COMMENT), AfterValidator(_plain)] | None = None


ProperAnswer = Annotated[str, StringConstraints(max_length=rows.MAX_PROPER_ANSWER), AfterValidator(_plain)]


class FlagBody(BaseModel):
    """The client's flag; `proper_answer` is the right answer they give when they raise the answer for review."""
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    message_id: Annotated[str, StringConstraints(pattern=r"\S", max_length=128), AfterValidator(_plain)]
    comment: Annotated[str, StringConstraints(max_length=rows.MAX_COMMENT), AfterValidator(_plain)] | None = None
    proper_answer: ProperAnswer | None = None


class SettingsBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    scope: Literal["deployment", "workspace"]
    workspace_id: Annotated[str, StringConstraints(pattern=_WORKSPACE)] | None = None
    enabled: bool = Field(strict=True)

    @model_validator(mode="after")
    def _scope_names_its_workspace(self) -> "SettingsBody":
        if (self.scope == "workspace") != (self.workspace_id is not None):
            raise ValueError("a workspace switch names its workspace, and the deployment's names none")
        return self


class DropBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    workspace_id: Annotated[str, StringConstraints(pattern=_WORKSPACE)] | None = None
    feedback_ids: Annotated[list[Annotated[str, StringConstraints(pattern=r"^fb_[0-9a-f]{32}$")]], Field(min_length=1, max_length=100)]


class FeedbackService:
    """The recording and the switch, over the host's engine; the routes are thin."""

    def __init__(self, kernel: Any, authenticator: Any) -> None:
        self.kernel, self.authenticator = kernel, authenticator

    async def is_staff(self, principal: Principal) -> bool:
        current = await self.authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
        return current is not None and current.client_staff

    async def is_person(self, principal: Principal) -> bool:
        """A person the deployment knows now (a USER principal whose identity is current), staff or not. With the
        workspace's ownership (`ProductServices.owned`: exactly this client, tenant and subject) it is the test of the agent's
        own owner: the routes of one agent's conversations, numbers, live Inbox and notices. A service principal (a model's or a
        tool's run, an integration's token) is never one, whatever it owns."""
        if principal.kind is not PrincipalKind.USER:
            return False
        current = await self.authenticator.current(principal.client_id, principal.tenant_id, principal.subject_id)
        return current is not None and current.principal.kind is PrincipalKind.USER

    async def record(self, principal: Principal, *, giver_kind: str, body: FeedbackBody, once: bool = False,
                     switch: bool = True, proper_answer: str | None = None, owner_check: Any = None) -> dict:
        """Record one rating. `once` and `switch=False` are the staff import's (05.58 (d)): an item that exists is never
        changed (409), and the agent's switch for end users' ratings does not stop the client's own act. `proper_answer`
        is the client's right answer: staff only, kept in the item's origin (`feedback_rows.raised_origin`).
        `owner_check` (a person who is not staff flagging): awaited with the run's workspace id once the run is found, it
        refuses unless that workspace is the caller's own."""
        if body.rating == "flag" and giver_kind != "staff":
            raise HTTPException(403, "a flag is the client's own")
        if proper_answer is not None and (giver_kind != "staff" or body.rating != "flag"):
            raise HTTPException(403, "a proper answer is the client's own")
        await self.kernel.runtime.result(body.message_id, principal)  # the runtime's own visibility: 404 / 503
        async with self.kernel.host.units(scope_of(principal)) as uow:
            row = (await uow.session.execute(select(tables.runs.c.spec_hash, tables.runs.c.status,
                tables.runs.c.workspace_id, tables.runs.c.workspace_owner_subject_id).where(
                *in_scope(tables.runs, scope_of(principal)), tables.runs.c.run_id == body.message_id))).mappings().first()
        if row is None:
            raise NotFound("no run")
        if owner_check is not None:
            await owner_check(row["workspace_id"])
        if row["status"] not in {status.value for status in TERMINAL_RUN_STATUSES}:
            raise HTTPException(409, "the answer is not finished")
        async with self.kernel.host.engine.begin() as conn:
            if switch and not await rows.is_enabled(conn, principal.client_id, principal.tenant_id, row["workspace_id"]):
                raise HTTPException(403, "feedback is off")
            try:
                return await rows.record(conn, client_id=principal.client_id, tenant_id=principal.tenant_id, run_id=body.message_id,
                    spec_hash=row["spec_hash"], subject_id=principal.subject_id, giver_kind=giver_kind, rating=body.rating,
                    comment=body.comment, workspace_id=row["workspace_id"],
                    workspace_owner_subject_id=row["workspace_owner_subject_id"], once=once,
                    origin=rows.raised_origin(proper_answer))
            except rows.FeedbackLocked:
                raise HTTPException(409, "this feedback is already in review") from None
            except rows.AlreadyInReview:
                raise HTTPException(409, "this answer is already in the review set") from None

    async def import_live(self, principal: Principal, *, workspace_id: str, spec_hash: str, session_id: str, run_id: str,
                          rating: str, giver_kind: str, comment: str | None, question: str, answer: str,
                          proper_answer: str | None = None) -> dict:
        """05.58 (d): the client's act of turning one answer of a LIVE conversation into a review item. The answer is not a run of
        this deployment, so nothing is read from `runs`: the item is named `live:<served run id>` (the unique key refuses a second
        import and no Studio run shares the name), carries its workspace and owner like every item (so the quality custodian erases
        it with the agent), and keeps `origin`, the provenance and the one exchange, redacted and cut. `giver_kind` is the rating's
        own giver (the end user's thumbs down stays theirs) and the subject is the importing person, never the visitor. the
        importing person's `proper_answer` is kept beside the exchange, never the end user's comment."""
        origin = rows.raised_origin(proper_answer, {"source": "live", "session": session_id, "run": run_id,
                                                    "question": rows.excerpt(question), "answer": rows.excerpt(answer)})
        async with self.kernel.host.engine.begin() as conn:
            try:
                return await rows.record(conn, client_id=principal.client_id, tenant_id=principal.tenant_id, run_id=f"live:{run_id}",
                    spec_hash=spec_hash, subject_id=principal.subject_id, giver_kind=giver_kind, rating=rating, comment=comment,
                    workspace_id=workspace_id, workspace_owner_subject_id=principal.subject_id, once=True, origin=origin)
            except rows.AlreadyInReview:
                raise HTTPException(409, "this answer is already in the review set") from None

    async def import_file(self, principal: Principal, *, workspace_id: str, lines: list) -> dict:
        """The client's upload of a raised-answers file (`capabilities/quality/raised_file.py`, every line already checked
        and redacted). Each line is one item named `file:<id>`, the workspace's and the importing person's, like a live import;
        a line with a right answer is a raised answer, so the host makes its case and holds one in four out. The
        whole file is one transaction; an id this person imported before is left as it is (`already`)."""
        imported = raised = already = 0
        async with self.kernel.host.engine.begin() as conn:
            for line in lines:
                origin = rows.raised_origin(line.right_answer, {
                    "source": "file", "item": line.id, "question": rows.excerpt(line.question), "answer": rows.excerpt(line.answer),
                    **({"agent": line.agent} if line.agent else {}), **({"at": line.at} if line.at else {})})
                try:
                    await rows.record(conn, client_id=principal.client_id, tenant_id=principal.tenant_id, run_id=f"file:{line.id}",
                        spec_hash=line.spec_hash or "unknown", subject_id=principal.subject_id,
                        giver_kind="staff" if line.rating == "flag" else "end_user", rating=line.rating, comment=line.comment,
                        workspace_id=workspace_id, workspace_owner_subject_id=principal.subject_id, once=True, origin=origin)
                except rows.AlreadyInReview:
                    already += 1
                    continue
                imported += 1
                raised += bool(origin and origin.get("raised"))
        return {"imported": imported, "raised": raised, "already": already}

    async def enabled(self, principal_scope: tuple[str, str], workspace_id: str | None = None) -> bool:
        async with self.kernel.host.engine.connect() as conn:
            return await rows.is_enabled(conn, principal_scope[0], principal_scope[1], workspace_id)


async def _parsed(request: Request, model: type[BaseModel]) -> Any:
    from agentogami.hosts.api import _json_body
    try:
        data = _json_body(await request.body(), request.headers.get("content-type"))
    except ValueError:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
    try:
        return model.model_validate(data)
    except ValidationError as refused:
        errors = refused.errors(include_url=False, include_input=False, include_context=False)
        raise RequestValidationError([{**error, "loc": ("body", *error["loc"])} for error in errors]) from None


def feedback_router(kernel: Any, authenticator: Any, service: FeedbackService, *, widget_gate: Any = None,
                    limiter: Any = None, api: bool = True) -> APIRouter:
    """`POST /v1/feedback` (a table token) and, with a widget gate, `POST /widget/v1/feedback` (a visitor token)."""
    router = APIRouter(tags=["feedback"])

    def rate(kind: str):
        async def check(request: Request) -> None:
            if limiter is not None:
                allowed, wait = limiter.check(request, kind)
                if not allowed:
                    raise HTTPException(429, "too many requests", headers={"Retry-After": str(wait)})
        return check

    async def body(request: Request) -> FeedbackBody:
        return await _parsed(request, FeedbackBody)

    if api:
        from agentogami.hosts.api import bearer
        actor = Annotated[Principal, Depends(bearer(authenticator))]

        @router.post("/v1/feedback", status_code=201, summary="Rate an answer", dependencies=[Depends(rate("feedback"))])
        async def api_feedback(principal: actor, feedback: Annotated[FeedbackBody, Depends(body)]) -> JSONResponse:
            giver = "staff" if await service.is_staff(principal) else "end_user"
            await service.record(principal, giver_kind=giver, body=feedback)
            return JSONResponse({"status": "recorded", "rating": feedback.rating}, status_code=201)

    if widget_gate is not None:
        async def visitor(request: Request) -> Principal:
            return await widget_gate.visitor(request)

        @router.post("/widget/v1/feedback", status_code=201, summary="Rate an answer", dependencies=[Depends(rate("feedback"))])
        async def widget_feedback(principal: Annotated[Principal, Depends(visitor)],
                                  feedback: Annotated[FeedbackBody, Depends(body)]) -> JSONResponse:
            if feedback.rating == "flag":
                raise HTTPException(403, "a flag is the client's own")
            await service.record(principal, giver_kind="end_user", body=feedback)
            return JSONResponse({"status": "recorded", "rating": feedback.rating}, status_code=201)

    return router


def staff_feedback_router(kernel: Any, products: Any, authenticator: Any, service: FeedbackService, *,
                          before_review: Any = None) -> APIRouter:
    """The client's switch and review set. Client staff only; a workspace is checked against its owner."""
    import asyncio

    from agentogami.hosts.api import bearer
    router = APIRouter(prefix="/api/feedback", tags=["feedback"])
    actor = Annotated[Principal, Depends(bearer(authenticator))]

    async def staff(principal: Principal, workspace_id: str | None) -> None:
        # One agent's switch and review set are its owner's, staff or not (the workspace first: another owner's and an
        # unknown one are the same 404); the account-wide ones (no workspace) stay the client staff's.
        if workspace_id is not None:
            await asyncio.to_thread(products.owned, principal, workspace_id)  # NotFound / authority errors as elsewhere
            if await service.is_person(principal):
                return
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            raise HTTPException(403, "feedback settings are the client's staff's")

    def own_workspace(principal: Principal):
        """A person who is not staff flags only an answer of their own agent (the run's workspace is theirs)."""
        async def check(workspace_id: str | None) -> None:
            if workspace_id is None:
                raise HTTPException(403, "a flag is the agent owner's")
            await asyncio.to_thread(products.owned, principal, workspace_id)
        return check

    @router.get("/settings")
    async def get_settings(principal: actor, workspace_id: Annotated[str | None, Query(pattern=_WORKSPACE)] = None) -> JSONResponse:
        await staff(principal, workspace_id)
        async with kernel.host.engine.connect() as conn:
            deployment = await rows.is_enabled(conn, principal.client_id, principal.tenant_id)
            effective = await rows.is_enabled(conn, principal.client_id, principal.tenant_id, workspace_id)
        return JSONResponse({"deployment": deployment, "effective": effective})

    async def flag_body(request: Request, _principal: actor) -> FlagBody:
        return await _parsed(request, FlagBody)

    @router.post("/flag", status_code=201)
    async def flag(principal: actor, body: Annotated[FlagBody, Depends(flag_body)]) -> JSONResponse:
        owner_check = None
        if principal.kind is not PrincipalKind.USER or not await service.is_staff(principal):
            if not await service.is_person(principal):
                raise HTTPException(403, "feedback settings are the client's staff's")
            owner_check = own_workspace(principal)
        # "staff" as the giver is the client's own act (a flag, a right answer), here the agent's owner's
        await service.record(principal, giver_kind="staff", body=FeedbackBody(
            message_id=body.message_id, rating="flag", comment=body.comment), proper_answer=body.proper_answer,
            owner_check=owner_check)
        return JSONResponse({"status": "recorded", "rating": "flag"}, status_code=201)

    async def settings_body(request: Request, _principal: actor) -> SettingsBody:
        return await _parsed(request, SettingsBody)

    @router.put("/settings")
    async def put_settings(principal: actor, body: Annotated[SettingsBody, Depends(settings_body)]) -> JSONResponse:
        await staff(principal, body.workspace_id)
        key = "deployment" if body.scope == "deployment" else f"workspace:{body.workspace_id}"
        async with kernel.host.engine.begin() as conn:
            row = await rows.set_enabled(conn, principal.client_id, principal.tenant_id, key, body.enabled, principal.subject_id)
        return JSONResponse({"scope": body.scope, "enabled": row["enabled"], "revision": row["revision"]})

    @router.get("/review")
    async def review(principal: actor, workspace_id: Annotated[str | None, Query(pattern=_WORKSPACE)] = None,
                     limit: Annotated[int, Query(ge=1, le=200)] = 50) -> JSONResponse:
        await staff(principal, workspace_id)
        if before_review is not None:      # 05.58: an imported live answer the served agent has erased is purged before it is read
            try:
                await before_review(principal, workspace_id)
            except Exception as failed:   # noqa: BLE001 - what cannot be found out leaves the items as they are
                logger.warning("live items could not be checked: %s", type(failed).__name__)
        async with kernel.host.engine.connect() as conn:
            items = await rows.review_items(conn, principal.client_id, principal.tenant_id, workspace_id,
                                            limit=limit)
            count = await rows.count_review(conn, principal.client_id, principal.tenant_id, workspace_id)
        return JSONResponse({"count": count, "items": items})

    async def drop_body(request: Request, _principal: actor) -> DropBody:
        return await _parsed(request, DropBody)

    @router.post("/review/drop")
    async def drop(principal: actor, body: Annotated[DropBody, Depends(drop_body)]) -> JSONResponse:
        await staff(principal, body.workspace_id)
        async with kernel.host.engine.begin() as conn:
            dropped = await rows.drop(conn, principal.client_id, principal.tenant_id, body.workspace_id, body.feedback_ids)
        return JSONResponse({"dropped": dropped})

    return router
