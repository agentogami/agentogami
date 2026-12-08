"""05.10 product routers; product-ux sections 2-5, /and I11.

Moved from agentogami/ext/server.py:Handler._ws_get/_ws_post/do_PUT; services
and path authority remain WorkspaceStore's. Authentication precedes body
processing; synchronous filesystem/vault calls use FastAPI's worker pool.
"""

import asyncio
from typing import Annotated, Literal, TypeVar

from fastapi import APIRouter, Depends, Path, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, SecretStr, ValidationError
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices
from agentogami.hosts.product_wire import (
    ConnectionVerdict, CurrentSpec, ScaffoldedToolList, SpecDiff, SpecDiffIds, SpecVersion, VaultSecretList)
from brain.ext.workspace import WorkspaceStore


class ProductBody(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class FileBody(ProductBody):
    content: str


class FeedbackBody(ProductBody):
    rating: Literal["up", "down"]
    comment: str = ""
    run_ref: str | None = None


# P66: the vault's own kinds (brain.ext.vault._KINDS; a test keeps the two equal). A free string reached the vault, which refused it
# with one fixed sentence; the request schema now says which kinds exist, and a misspelt kind is a 422 before anything is read.
SecretKind = Literal["api_key", "token", "basic", "oauth", "db_dsn"]


class SecretBody(ProductBody):
    name: str
    value: SecretStr
    kind: SecretKind
    scopes: tuple[str, ...] = ()
    destination: str | None = None


class RotateBody(ProductBody):
    value: SecretStr


class ConnectionBody(ProductBody):
    name: str


class ConnectionTestBody(ConnectionBody):
    base_url: str | None = None
    auth_header: str = "Authorization"
    auth_scheme: str = "Bearer"


_Body = TypeVar("_Body", bound=ProductBody)

# Product schemas use these built-in errors. Neither a submitted mapping key
# nor a validator's raw message belongs in a response (I11).
_BODY_ERRORS = {
    "extra_forbidden": "Extra inputs are not permitted",
    "missing": "Field required",
    "string_type": "Input should be a valid string",
    "tuple_type": "Input should be a valid tuple",
    "literal_error": "Input should match a declared choice",
    "model_type": "Input should be a valid object",
}


async def read_body(request: Request, model: type[_Body]) -> _Body:
    from agentogami.hosts.api import _json_body
    try:
        data = _json_body(await request.body(), request.headers.get("content-type"))
    except ValueError:
        raise RequestValidationError([{"type": "json_invalid", "loc": ("body",), "msg": "JSON decode error"}]) from None
    try:
        return model.model_validate(data)
    except ValidationError as refused:
        errors = []
        for error in refused.errors(include_url=False, include_input=False, include_context=False):
            loc = error["loc"]
            field = loc[0] if loc and loc[0] in model.model_fields else None
            kind = error["type"] if error["type"] in _BODY_ERRORS else "value_error"
            errors.append({"loc": ("body", field) if field is not None else ("body",),
                           "type": kind, "msg": _BODY_ERRORS.get(kind, "Invalid value")})
        raise RequestValidationError(errors) from None


def product_routers(services: ProductServices, authenticator: Authenticator, *, kernel=None) -> tuple[APIRouter, ...]:
    from agentogami.hosts.api import bearer

    actor = Annotated[Principal, Depends(bearer(authenticator))]

    async def owned(ws_id: str, principal: actor) -> WorkspaceStore:
        return await asyncio.to_thread(services.owned, principal, ws_id)

    workspace = Annotated[WorkspaceStore, Depends(owned)]

    async def empty_body(request: Request, _principal: actor) -> ProductBody:
        return await read_body(request, ProductBody)

    async def file_body(request: Request, _workspace: workspace) -> FileBody:
        return await read_body(request, FileBody)

    async def feedback_body(request: Request, _workspace: workspace) -> FeedbackBody:
        return await read_body(request, FeedbackBody)

    async def secret_body(request: Request, _workspace: workspace) -> SecretBody:
        return await read_body(request, SecretBody)

    async def rotate_body(request: Request, _workspace: workspace) -> RotateBody:
        return await read_body(request, RotateBody)

    async def scoped_empty_body(request: Request, _workspace: workspace) -> ProductBody:
        return await read_body(request, ProductBody)

    async def connection_body(request: Request, _workspace: workspace) -> ConnectionBody:
        return await read_body(request, ConnectionBody)

    async def connection_test_body(request: Request, _workspace: workspace) -> ConnectionTestBody:
        return await read_body(request, ConnectionTestBody)

    # Ported from hermes-agent@0a374d167 hermes_cli/web_server.py:app
    # (L356-363), with changes: area routers attach to the existing kernel
    # app; its immutable bearer-token Principal replaces session-token auth.
    workspaces = APIRouter(prefix="/api/workspaces", tags=["workspaces"])

    @workspaces.post("")
    async def create(principal: actor, _body: Annotated[ProductBody, Depends(empty_body)]) -> JSONResponse:
        from agentogami.hosts.workspace_binding import binding_guard, finish_thread
        from agentogami.hosts.workspace_sessions import register_owned_workspace
        workspace_id = await finish_thread(services.create, principal)
        if kernel is not None:
            units = kernel.host.units
            async with binding_guard(units, principal, workspace_id) as binding_uow:
                await register_owned_workspace(services, units, principal, workspace_id,
                    binding_uow=binding_uow)
        # File-only construction has no runtime admission; first native use
        # registers through the same authenticated producer in SpecRoutes.
        return JSONResponse({"workspace_id": workspace_id}, status_code=201)

    @workspaces.get("")
    def listing(principal: actor) -> dict:
        return {"workspaces": services.list(principal)}

    @workspaces.get("/{ws_id}/status")
    def status(ws_id: str, principal: actor) -> dict:
        return services.owned(principal, ws_id).status(ws_id)

    @workspaces.get("/{ws_id}/files/{path:path}")
    def read_file(ws_id: str, path: str, store: workspace, optional: bool = False) -> dict:
        from brain.ext.workspace import WorkspaceFileMissing
        try:
            return {"path": path, "content": store.read_file(ws_id, path)}
        except WorkspaceFileMissing:
            if optional:
                # `?optional=true`: the caller treats "not written yet" as a normal state (the Design tab's saved proposal), so
                # it gets an empty answer, not a 404 that every browser prints to the console as an error.
                return {"path": path, "content": None}
            # A file that was never written is a 404 (a typed-draft design saves no design/proposed-spec.json: the UI
            # reads that as "no saved proposal yet"); every other refusal stays the 400 of the product handler.
            raise HTTPException(404, "no such file") from None

    @workspaces.put("/{ws_id}/files/{path:path}")
    def write_file(ws_id: str, path: str, request: Request, store: workspace, principal: actor,
                   body: Annotated[FileBody, Depends(file_body)]) -> dict:
        authority = request.headers.get("x-authority", "brain")
        if authority == "engine":
            raise HTTPException(403, "engine authority is not grantable over HTTP")
        # 04.68: body/lock waits cannot reuse a previous owner's access check.
        resolved = store._resolve(ws_id, path)
        rel = resolved.relative_to(store._find(ws_id).resolve()).as_posix()
        if rel.casefold() in ("lessons-learned.md", "knowledge-map.md"):   # 04.68, 05.59: the scanned notes re-check the owner under the lock
            with store.writer(ws_id):
                services.owned(principal, ws_id)
                store.write_file(ws_id, path, body.content, authority)
        else:
            store.write_file(ws_id, path, body.content, authority)
        return {"written": True}

    spec = APIRouter(prefix="/api/workspaces/{ws_id}", tags=["spec"])

    @spec.get("/spec/current", response_model=CurrentSpec, response_model_exclude_unset=True)
    def current(ws_id: str, store: workspace) -> dict:
        return {"resolved": store.current_spec(ws_id), "version": store.status(ws_id)["spec_current"]}

    @spec.get("/spec-diffs", response_model=SpecDiffIds, response_model_exclude_unset=True)
    def diffs(ws_id: str, store: workspace) -> dict:
        return {"diffs": store.list_spec_diffs(ws_id)}

    @spec.get("/spec-diffs/{diff_id}", response_model=SpecDiff, response_model_exclude_unset=True)
    def diff(ws_id: str, diff_id: Annotated[str, Path(pattern=r"^v[1-9][0-9]*-v[1-9][0-9]*$")],
             store: workspace) -> dict:
        before, after = diff_id.split("-")
        return store.spec_diff(ws_id, int(before[1:]), int(after[1:]))

    @spec.get("/spec/v{version}", response_model=SpecVersion, response_model_exclude_unset=True)
    def version(ws_id: str, version: Annotated[int, Path(ge=1)], store: workspace) -> dict:
        return {"resolved": store.spec_version(ws_id, version)}

    evaluation = APIRouter(prefix="/api/workspaces/{ws_id}", tags=["eval"])

    @evaluation.get("/eval")
    def eval_data(ws_id: str, store: workspace) -> dict:
        return {"golden_set": store.golden_set(ws_id), "reports": store.eval_reports(ws_id)}

    feedback = APIRouter(prefix="/api/workspaces/{ws_id}", tags=["feedback"])

    @feedback.get("/feedback")
    def feedback_data(ws_id: str, store: workspace) -> dict:
        return {"feedback": store.feedback(ws_id)}

    @feedback.post("/feedback")
    def record_feedback(ws_id: str, store: workspace,
                        body: Annotated[FeedbackBody, Depends(feedback_body)]) -> JSONResponse:
        fb_id = store.record_feedback(ws_id, rating=body.rating, comment=body.comment, run_ref=body.run_ref)
        return JSONResponse({"feedback_id": fb_id}, status_code=201)

    tools = APIRouter(prefix="/api/workspaces/{ws_id}", tags=["tools"])

    @tools.get("/tools", response_model=ScaffoldedToolList, response_model_exclude_unset=True)
    def tool_list(ws_id: str, store: workspace) -> dict:
        from brain.ext.scaffold import list_scaffolded
        return {"tools": list_scaffolded(store, ws_id)}

    vault = APIRouter(prefix="/api/workspaces/{ws_id}/vault", tags=["vault"])

    def configured_vault():
        if services.vault is None:
            raise HTTPException(400, "vault not configured on this host: configure its master key and restart")
        return services.vault

    @vault.get("", response_model=VaultSecretList, response_model_exclude_unset=True)
    def secrets(ws_id: str, _store: workspace) -> dict:
        return {"secrets": configured_vault().list_secrets(ws_id)}

    @vault.post("/secrets")
    def store_secret(ws_id: str, _store: workspace,
                     body: Annotated[SecretBody, Depends(secret_body)]) -> JSONResponse:
        ref = configured_vault().store_secret(
            ws_id, body.name, body.value.get_secret_value(), kind=body.kind,
            scopes=body.scopes, destination=body.destination,
        )
        return JSONResponse({"ref": ref}, status_code=201)

    @vault.post("/secrets/{name}/rotate")
    def rotate(ws_id: str, name: str, _store: workspace,
               body: Annotated[RotateBody, Depends(rotate_body)]) -> dict:
        return {"ref": configured_vault().rotate_secret(ws_id, name, body.value.get_secret_value())}

    @vault.post("/secrets/{name}/revoke")
    def revoke(ws_id: str, name: str, _store: workspace,
               _body: Annotated[ProductBody, Depends(scoped_empty_body)]) -> dict:
        configured_vault().revoke_secret(ws_id, name)
        return {"revoked": True}

    connections = APIRouter(prefix="/api/workspaces/{ws_id}/connections", tags=["connections"])

    @connections.post("/test", response_model=ConnectionVerdict, response_model_exclude_unset=True)
    def connection_test(ws_id: str, store: workspace,
                        body: Annotated[ConnectionTestBody, Depends(connection_test_body)]) -> dict:
        from brain.ext.connections import test_connection
        return test_connection(configured_vault(), store, ws_id, body.name,
                               base_url=body.base_url, auth_header=body.auth_header, auth_scheme=body.auth_scheme)

    @connections.post("/introspect")
    def introspect(ws_id: str, _store: workspace,
                   body: Annotated[ConnectionBody, Depends(connection_body)]) -> dict:
        from brain.ext.connections import introspect_database
        return introspect_database(configured_vault(), ws_id, body.name)

    from agentogami.hosts.product_admin import product_admin_router
    from agentogami.hosts.report_card_routes import report_card_router
    from agentogami.hosts.case_list_routes import case_list_router
    from agentogami.hosts.quality_evaluation_routes import quality_evaluation_router
    from agentogami.hosts.brain_activity_routes import brain_activity_router
    from agentogami.hosts.scaffold_routes import scaffold_router
    quality = () if kernel is None else (report_card_router(kernel, services, authenticator),
        case_list_router(kernel, services, authenticator), brain_activity_router(kernel, services, authenticator),
        quality_evaluation_router(kernel, services, authenticator))
    return (workspaces, spec, evaluation, feedback, tools, vault, connections,
        product_admin_router(services, authenticator, kernel=kernel), scaffold_router(services, authenticator, kernel),
        *quality)
