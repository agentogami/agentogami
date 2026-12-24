"""05.37 / 04.88 D6: the designer's named query tool, `propose_named_query`.

A fixed query (04.88) is how a delivered agent reads the client's database: one `SELECT`, typed parameters, a tenant predicate and
caps, bound to one of the owner's stored database connections. on a connection the client marked on its own card as
belonging only to them, the tenant column may be left out; the mark is the owner's and the host reads it, so no argument here can
carry it. The designer states the query; the host builds the binding from
the owner's credential record (no host, port or secret passes through here) and stages it as inert files. Nothing is registered or
active: `propose_agent_ops set_tool` may then switch on exactly that staged module, and the client approves the exact query,
credential reference and limits on the build card. WRITE_IDEMPOTENT: the staged record is immutable, so a resent call finds it.
"""
from __future__ import annotations

import asyncio
from functools import partial
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, WithJsonSchema

from agentogami.api import NEVER, EffectClass, NativeToolLostResponseFixture, ToolSpec, tool
from brain.proposal import PROPOSAL_REPLAY_WINDOW_S
from brain.ext.workspace import WorkspaceError

_Ident = Annotated[str, StringConstraints(pattern=r'^[A-Za-z_][A-Za-z0-9_]{0,62}$')]


class NamedQueryArgs(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True, frozen=True)
    credential: Annotated[str, StringConstraints(min_length=1, max_length=128)]   # the ref of the owner's stored database connection
    name: _Ident                                                  # the tool's name for the delivered agent
    # ONE SELECT/WITH with named binds %(name)s; left out when `tables` is given. The schema the model reads is the
    # string's own (no null branch: the brain never sends null), so the tool block stays inside its measured ceiling.
    sql: Annotated[str | None, StringConstraints(min_length=1, max_length=4000),
                   WithJsonSchema({'maxLength': 4000, 'minLength': 1, 'type': 'string'})] = None
    parameters: dict[_Ident, Literal['str', 'int', 'float', 'bool', 'str?', 'int?', 'float?', 'bool?']] = Field(
        default_factory=dict, max_length=16)   # `?` marks a filter the agent may leave out
    # the projected column that holds the client's tenant id. Required unless the owner marked the connection dedicated;
    # the host decides that from the stored connection, and there is no argument to say it here.
    tenant_column: _Ident | None = None
    # DECISION-NEEDED (sweep 1, P67): the brain sets both, and "economical" could make them 1 row and 100 ms, which would starve
    # every answer the query feeds. What are the least values (a floor named in the refusal, like ANSWER_FLOORS)? No run
    # measured them, so none is invented here. (adapters/sql/exploration.py's ExplorationQuery is not live: the platform fixes its
    # numbers.)
    row_cap: Annotated[int, Field(strict=True, ge=1, le=1000)] = 100
    timeout_ms: Annotated[int, Field(strict=True, ge=100, le=30000)] = 5000
    # For a customer-facing read, the declared str/int parameter the platform fills with the signed-in customer's id
    visitor_parameter: _Ident | None = None
    public: Annotated[bool, Field(description='Website visitors may run it: only information anyone may have, never one person\'s records.')] = False
    lookup: Annotated[dict | None, WithJsonSchema({'type': 'object'}), Field(description='One person\'s record by the one value they give: '
        '{param: that parameter, field: the returned column that must equal it}.')] = None
    # In place of sql, free SQL for a team agent: {schema.table: [columns]}; the host checks every name against the schema
    tables: Annotated[dict | None, WithJsonSchema({'type': 'object'})] = None


def _bound(ctx):
    from brain.bound_services import _BoundBrain
    from brain.designer_destination import _BoundDesigner
    designer = ctx.deps.designer if isinstance(ctx.deps, _BoundBrain) else ctx.deps
    if not isinstance(designer, _BoundDesigner) or designer.named_queries is None:
        raise WorkspaceError('named queries require the authenticated host binding')
    return designer


def _resource(args, ctx):
    bound = _bound(ctx)
    if bound.check is not None:
        bound.check()
    return bound.named_queries.resource()


@tool(ToolSpec(name='propose_named_query', version='1', input_model=NamedQueryArgs, scopes=('workspace.propose',),
    effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER, resolve_resource=_resource,
    resolve_preconditions=lambda args, ctx: {'credential': args.credential, 'name': args.name},
    idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S))
async def propose_named_query(action, ctx):
    """Propose a fixed read-only query on one of the client's stored database connections (the credential ref from
    record_connection_need; it must have passed test_connection). One SELECT or WITH, named binds like %(floor)s declared in
    `parameters`, and the tenant column (the platform filters your rows to the client's tenant). Leave tenant_column out only
    for a database the client marked "This database belongs only to this client" on its card: the platform then reads the
    whole database, and without that mark a table with no tenant column cannot be used. No comments, no `;`, no backslash,
    balanced quotes and parentheses. For a customer-facing agent, a query about one customer's own records must bind the
    customer: name its id parameter in `visitor_parameter` (declared in `parameters`, str or int). The platform fills it with
    the signed-in customer's id; the agent never supplies it, and only such a query may answer website visitors. A query with
    no tenant column that does not bind the customer cannot be built into an agent for customers. It is only staged: switch
    it on with propose_agent_ops set_tool on the returned module, and the client approves the exact query with the build."""
    bound = _bound(ctx)
    if (action.prepared.call_key[0], action.generation) != (bound.run_id, bound.generation):
        raise WorkspaceError('named query run binding changed')
    check = None if bound.check is None else partial(bound.check, action)
    return await asyncio.to_thread(partial(bound.named_queries.execute, action, check=check, loop=asyncio.get_running_loop()))


def _named_query_loss():
    from brain.proposal import _lost_response_setup as seam
    return seam(note='propose_named_query')


propose_named_query = propose_named_query.model_copy(update={'fixtures': (
    NativeToolLostResponseFixture(propose_named_query.spec, propose_named_query.fn, _named_query_loss),)})


# The turn guards (ext/brain/guards.py) wrap the body of each declared brain tool.
from brain.guards import guarded  # noqa: E402
from brain.tool_text import describe  # noqa: E402  (TD-1: a short p12 text; p11 keeps the docstring)
propose_named_query = describe(guarded(propose_named_query))
