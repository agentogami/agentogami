"""04.88 / D153: bodyless fixed metadata under credential-card authority.

The existing credential_router owns PUT and /test. No task, SQL, actor, resolver
or credential value enters this route; CredentialIntrospection owns all I/O.
"""
from typing import Annotated

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException

from agentogami.contracts import Principal
from agentogami.hosts.credential_introspection import CredentialIntrospection
from agentogami.hosts.credential_routes import admit_test


def credential_action_router(authority, introspection: CredentialIntrospection):
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authority))]
    ref_type = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    router = APIRouter(prefix="/api/credentials")

    @router.post("/{ref}/metadata")
    async def metadata(ref: ref_type, principal: actor, request: Request,
                       expected_revision: Annotated[int | None, Query(ge=0)] = None):
        if await request.body():
            raise HTTPException(422, "credential metadata takes no body")
        admit_test(introspection._credentials, principal)
        options = {} if expected_revision is None else {"expected_revision": expected_revision}
        result = await introspection.introspect(principal, ref, **options)
        return JSONResponse({"ok": result.ok, "error": result.error, "metadata": result.metadata,
            "untrusted": True, **({} if result.message is None else {"message": result.message})},
            headers={"Cache-Control": "no-store"})
    return router
