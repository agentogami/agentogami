"""05.21 bounded read-only admin area on the one host (05.10 / ).

amends it for the money caps only: `GET` and `PUT /api/admin/budget-caps` read and change the operator's client's caps
(the platform day cap, the trial and paid per-client day caps, the paid accounts), which apply at once with no restart. The
budget component owns the rules and the one write (`kernel/budget/caps.py`); a stale save is 409, a refused value 422 with one
sentence naming the field. The caps are the whole client's, so these two routes take the deployment's own operator only (an
operator of the tenant whose id is the client's, as `inspect_run.py`); a non-operator and an operator of any other account get
the same 404 as every admin route, with nothing written.

adds the brain's per-run spend limit (`per_run`) and the background-task limit (`task_runs_max`) to the same two routes and the
same save: each shows the value in force, the file's value and whether it is saved; `null` in a save is "use the file's value". A
per-run limit is refused above the platform's day cap and below the Home turn's own spend; a task limit above the worker's
`claim_limit` minus one (the startup invariant of `hosts/wiring.py`). Both apply to the next run start and the next task claim.

adds the owner's admin panel v1, all behind the same two dependencies: the People page (`hosts/admin_people.py`: list, invite,
change and remove the people who sign in with Google) and the read-only Models and System cards (`hosts/admin_system.py`). A person
signed in with Google whose entry is `admin` is the deployment's operator principal on THESE routes (and `product_admin`'s, which
are also under `/api/admin`) and nowhere else: `api.admin_bearer` is the one caller that asks the authenticator for it.

The Models and keys page adds the provider keys (`hosts/admin_keys.py`), on a host with the Studio product layer only: the
same two dependencies; its writes take an admin signed in with Google where Google sign-in is on, and the operator token where
it is off.
The same page's model routing (`hosts/admin_routing.py`: the models of the brain's roles and their fallbacks) follows the same rule.

SK-A3 adds the Brain skills page (`hosts/admin_brain_skills.py`): the same two dependencies, and its two writes also take an admin
signed in with Google (the operator token reads and validates only).

Router-per-area pattern: hermes-agent@0a374d167
hermes_cli/web_server.py:app (L356, L1010-1039). Authentication is the same
bearer dependency used by the kernel API; operator scope never widens tenancy.
"""

from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.auth import Authenticator
from agentogami.kernel.budget.caps import CapsConflict, CapsInvalid, LimitFiles, caps_view, save_caps
from agentogami.kernel.policy import scope_of
from agentogami.kernel.runtime.admin_reads import AdminInbox, AdminTenants, read_admin_inbox, read_admin_tenants
from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE

if TYPE_CHECKING:
    from agentogami.hosts.wiring import Kernel


def limit_files(kernel: "Kernel") -> LimitFiles:
    """The files' side of the two run limits, and the bounds a save is checked against (`LimitFiles`)."""
    from agentogami.hosts.home_conversation import HOME_TURN_SPEND_MICRO
    from agentogami.hosts.wiring import owns_run_limits

    # Only the brain host applies a saved limit (`owns_run_limits`); on any other host both are "not used here", so a save of one is 422.
    own = owns_run_limits(kernel._products, kernel._test_world)
    tasks = kernel.spec.capabilities.get("tasks")
    return LimitFiles(
        per_run=kernel.spec.budget.per_run_micro if own else None,
        task_runs=None if tasks is None or not own else tasks["max_task_runs_per_deployment"],
        # the startup invariant (hosts/wiring.py): the file's value stays below the worker's claim limit, so does a saved one
        task_runs_bound=kernel.host.settings.claim_limit - 1,
        per_run_floor=HOME_TURN_SPEND_MICRO)


def admin_router(kernel: "Kernel", authenticator: Authenticator, *, studio: bool = False) -> APIRouter:
    from agentogami.hosts.admin_people import mount_people
    from agentogami.hosts.admin_system import mount_system
    from agentogami.hosts.api import admin_bearer

    async def operator(principal: Annotated[Principal, Depends(admin_bearer(authenticator))]) -> Principal:
        if OPERATOR_SCOPE not in principal.scopes:
            # 404, not 403, on purpose (what a caller may not see reads as not found): the answer is
            # the one an admin route that is not there gives, so a non-operator learns nothing about this surface.
            raise HTTPException(404, "Not Found")
        return principal

    actor = Annotated[Principal, Depends(operator)]

    async def deployment_operator(principal: actor) -> Principal:
        # review round 1: the caps are the whole client's, so only the deployment's own operator changes or reads them:
        # an operator of the client's own tenant (tenant == client id, the convention of `inspect_run.py`). An operator of any
        # other account keeps its own-tenant admin reads but gets the same 404 here, with nothing written.
        if principal.tenant_id != principal.client_id:
            raise HTTPException(404, "Not Found")
        return principal

    owner = Annotated[Principal, Depends(deployment_operator)]
    router = APIRouter(prefix="/api/admin")

    @router.get("/inbox", response_model=AdminInbox)
    async def inbox(principal: actor) -> AdminInbox:
        return await read_admin_inbox(kernel.host.units, principal, kernel.clock())

    @router.get("/tenants", response_model=AdminTenants)
    async def tenants(principal: actor) -> AdminTenants:
        return await read_admin_tenants(kernel.host.units, principal, kernel.clock())

    async def caps(principal: Principal) -> dict:
        async with kernel.host.units(scope_of(principal)) as uow:
            return await caps_view(uow, kernel.budget.allowances, client_id=principal.client_id,
                                   currency=kernel.spec.budget.currency, now=kernel.clock(), limits=limit_files(kernel))

    @router.get("/budget-caps")
    async def budget_caps(principal: owner) -> dict:
        return await caps(principal)

    @router.put("/budget-caps")
    async def save_budget_caps(principal: owner, request: Request) -> JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            return JSONResponse({"detail": "body must be a JSON object with the budget caps."}, status_code=422)
        now = kernel.clock()
        try:
            async with kernel.host.units(scope_of(principal)) as uow:
                await save_caps(uow, kernel.budget.allowances, raw, client_id=principal.client_id,
                                updated_by=principal.subject_id, now=now, limits=limit_files(kernel))
                saved = await caps_view(uow, kernel.budget.allowances, client_id=principal.client_id,
                                        currency=kernel.spec.budget.currency, now=now, limits=limit_files(kernel))
        except CapsInvalid as refused:
            return JSONResponse({"detail": str(refused)}, status_code=422)
        except CapsConflict as stale:
            return JSONResponse({"detail": str(stale)}, status_code=409)
        return JSONResponse(saved)

    @router.get("/agent-copies")
    async def agent_copy_rows(principal: owner) -> dict:
        # Issue #111 / (spec copy-agent section 4): the read-only audit list for the deployment's operator: ids and hashes only.
        from agentogami.hosts.agent_copy_origins import list_copies
        async with kernel.host.units(scope_of(principal)) as uow:
            return {"copies": await list_copies(uow.session, principal.client_id)}

    # Issue #111 / (spec copy-agent section 4): erase one copy under a legal order. Mounted whatever `AGENTOGAMI_AGENT_COPY` says, because a legal order does not depend on a feature
    # switch; the operator gate is the whole of who may. The audit row, not this route, names the target; no admin route copies or reads either side.
    @router.post("/agent-copies/{copy_id}/erase")
    async def erase_copy(copy_id: str, principal: owner, request: Request) -> JSONResponse:
        if request.app.state.products is None:
            # No product layer, so no workspaces and no copies; the copy module imports the brain, which this host may not have.
            raise HTTPException(404, "Not Found")
        from agentogami.hosts.agent_copy_routes import EraseBody, erase_copy_route
        from agentogami.hosts.product_routes import read_body
        body = await read_body(request, EraseBody)
        return await erase_copy_route(kernel, request.app.state.products, authenticator, principal, copy_id, body.reason, retirement=lambda: request.app.state.workspace_retirement)

    mount_people(router, kernel, authenticator, owner)
    mount_system(router, kernel, authenticator, owner)
    if studio:
        # The Overview page reads the whole client's runs and spend: only the host with the product layer (Studio's backend) has it, so
        # a served agent's host neither mounts the route nor loads the module.
        from agentogami.hosts.admin_overview import mount_overview
        mount_overview(router, kernel, authenticator, owner)
        # The provider keys of the Models and keys page (`hosts/admin_keys.py`): only with the Studio product layer, so a served
        # agent's host never loads the module (tests/fixtures/served_host_modules.txt)
        from agentogami.hosts.admin_keys import mount_keys
        mount_keys(router, kernel, authenticator, owner)
        # The model routing of the same page (`hosts/admin_routing.py`): the same rule, the same layer
        from agentogami.hosts.admin_routing import mount_routing
        mount_routing(router, kernel, authenticator, owner)
    if getattr(kernel, "_brain_skills", None) is not None:
        # SK-A3: only the brain host has the page (any other host answers its paths 404 and never loads the module)
        from agentogami.hosts.admin_brain_skills import mount_brain_skills
        mount_brain_skills(router, kernel, authenticator, owner)
    return router
