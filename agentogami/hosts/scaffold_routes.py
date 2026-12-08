"""05.20: Studio requests an authenticated brain run, never an execution token."""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import Field
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, Principal, PrincipalKind
from agentogami.hosts.product_routes import ProductBody, read_body

# The platform's own input of a scaffold-test run (the staff button below), never the client's words: the project tree's
# intent/client-said.md leaves it out (hosts/project_files.py, review WS-A 5).
SCAFFOLD_PROMPT = 'Run the existing scaffold tests with test_scaffold using these exact arguments: '


def is_scaffold_prompt(text):
    """True only for exactly the input `start` below builds: the fixed prompt followed by valid TestScaffold arguments in their
    own JSON form, so a client message that merely begins with the same words is still the client's."""
    if not isinstance(text, str) or not text.startswith(SCAFFOLD_PROMPT):
        return False
    from agentogami.capabilities.exec.scaffold import TestScaffold
    rest = text[len(SCAFFOLD_PROMPT):]
    try:
        return TestScaffold.model_validate_json(rest).model_dump_json() == rest
    except ValueError:
        return False


class ScaffoldTestBody(ProductBody):
    task: str = Field(min_length=1, strict=True)
    version: int = Field(ge=1, strict=True)
    request_key: str = Field(min_length=1, max_length=255, strict=True)


def scaffold_router(products, authenticator, kernel):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}/tools', tags=['tools'])

    async def owned(ws_id: str, principal: actor):
        await asyncio.to_thread(products.owned, principal, ws_id)
        return principal
    owner = Annotated[Principal, Depends(owned)]

    async def body(request: Request, _owner: owner):
        return await read_body(request, ScaffoldTestBody)

    def configured():
        if kernel is not None:
            declarations, _ = kernel.composer._assembled_tools(kernel.spec_ref)
            if any(tool.name == 'test_scaffold' for tool in declarations):
                return
        raise HTTPException(503, 'Scaffold testing is not configured on this host')

    async def staff(principal):
        current = await kernel.composer._authority.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if (current is None or current.client_staff is not True or current.principal.kind is not PrincipalKind.USER
                or 'tools.execute' not in current.principal.scopes):
            raise HTTPException(403, 'Scaffold testing requires authenticated client staff')

    @router.get('/execution-tasks')
    async def candidates(ws_id: str, principal: owner):
        configured()
        await staff(principal)
        from sqlalchemy import select, or_
        from agentogami.hosts.task_schema import tasks, links
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state.repositories import in_scope
        async with kernel.host.units(scope_of(principal)) as uow:
            rows = (await uow.session.execute(select(tasks).where(*in_scope(tasks,uow.scope),
                tasks.c.owner_subject_id == principal.subject_id,
                tasks.c.state.in_(('open','active','verifying')),
                or_(tasks.c.task_session_id == 'brain:'+ws_id,
                    tasks.c.task_id.in_(select(links.c.task_id).where(*in_scope(links,uow.scope),
                        links.c.kind == 'conversation',links.c.target == 'brain:'+ws_id)))))).mappings().all()
        return {'tasks':[{'task_id':row['task_id'],'objective':row['objective']}
            for row in rows if 'test_scaffold' in row['scope_snapshot']['allowed_tools']]}

    @router.post('/{name}/sandbox-test')
    async def start(ws_id: str, name: str, principal: owner,
                    request: Annotated[ScaffoldTestBody, Depends(body)]):
        configured()
        await staff(principal)
        from agentogami.capabilities.exec.scaffold import TestScaffold
        from agentogami.hosts.workspace_sessions import owned_workspace
        try:
            args = TestScaffold(task=request.task,name=name,version=request.version)
        except ValueError:
            raise HTTPException(422, 'Invalid scaffold request') from None
        session = 'brain:'+ws_id
        # The normal run admission preserves human provenance and workspace
        # binding. The model still proposes an action; dispatch requires its
        # exact prepared approval. No HTTP argument supplies AuthorizedAction.
        workspace = await owned_workspace(products,kernel.host.units,principal,session)
        choices = await candidates(ws_id,principal)
        if args.task not in {row['task_id'] for row in choices['tasks']}:
            raise HTTPException(404,'No eligible scaffold task')
        prompt = SCAFFOLD_PROMPT+args.model_dump_json()
        try:
            rid = await kernel.runtime._start_authenticated(principal,session,prompt,request.request_key,
                mode='work',_workspace=workspace)
        except GuardViolation:
            raise HTTPException(403,'Scaffold test request refused') from None
        # The whole input is the platform's text, never the client's words
        from agentogami.hosts.quality_client_requests import record_platform_text
        store = await asyncio.to_thread(products.owned,principal,ws_id)
        await asyncio.to_thread(record_platform_text,store,ws_id,rid,0,len(prompt))
        return JSONResponse({'run_id':rid},status_code=202)

    return router
