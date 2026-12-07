"""05.25 the made-up sample world, for the Agent page's "Try on sample data" (04.97 `demo_fixture`).

One owner-only read: what the invented world contains (tables, columns, rows, provenance) and whether the agent is built, so the
page can show the person exactly what the trial will use before they ask for it. It reads the host's own `demo_fixture`; there is
no credential, real sample, knowledge or approval in it. Starting the trial is not here: it is the person's request to the brain,
which stages this same fixture on a card the client approves and evaluates the built agent on it (hosts/brain_designer_tools).
"""
import asyncio
from typing import Annotated

from fastapi import APIRouter, Depends

from agentogami.capabilities.quality.models import Frozen, Name, QualityScope, Text
from agentogami.contracts import Principal
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.product import ProductServices
from agentogami.hosts.test_world import demo_fixture


class SampleTable(Frozen):
    name: Name
    columns: tuple[Name, ...]
    rows: tuple[dict, ...]


class SampleWorld(Frozen):
    provenance: Text
    tables: tuple[SampleTable, ...]
    built: bool             # the agent has a committed build, so it can be tried
    made_up: bool = True


def read_sample_world(products: ProductServices, principal: Principal, workspace_id: str) -> SampleWorld:
    store = products.owned(principal, workspace_id)
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, subject_id=principal.subject_id,
                         workspace_id=workspace_id)
    fixture = demo_fixture(scope).model_dump(mode='json', by_alias=True)
    tables = tuple(SampleTable(name=table['name'], columns=tuple(column['name'] for column in table['columns']),
                               rows=tuple(fixture['synthetic_rows'].get(table['name'], ())))
                   for schema in fixture['schema']['schemas'] for table in schema['tables'])
    with store.writer(workspace_id):
        built = bool(store.status(workspace_id).get('spec_ref'))
    return SampleWorld(provenance=fixture['provenance'], tables=tables, built=built)


def sample_world_router(products: ProductServices, authenticator: Authenticator) -> APIRouter:
    from agentogami.hosts.api import bearer
    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix='/api/workspaces/{ws_id}', tags=['sample-world'])

    @router.get('/sample-world', response_model=SampleWorld)
    async def sample_world(ws_id: str, principal: actor) -> SampleWorld:
        return await asyncio.to_thread(read_sample_world, products, principal, ws_id)
    return router
