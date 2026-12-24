"""The person who builds an agent runs its code sandbox in Studio, as the agent's live team chat does, asks it what its website
visitors may ask, and, as the owner of its workspace, tries every tool of it, also the ones that ask first.

The rule, one place for both seams so they cannot drift: a run of a workspace's own built agent that Studio starts for a person
who may build (holds `workspace.build`; the route has already proved the workspace is theirs) holds the scopes the agent's live
team chat gives its members for the code sandbox, when the agent is internal and has the `code_sandbox` capability. Today that is
`tools.execute` (the sandbox's tools need it, capabilities/code_sandbox/tools.py), the same scope a team member of the live agent
holds by the product rule in hosts/golive_deployer.py (the team chat's scopes, capped by `delivery.TEAM_SCOPES`). The scope goes
through the spec's role ceiling (`scopes_for`), as every grant does. An agent with a public read of a connected MCP server
(`client_export.mcp_visitor_reads`) gives its builder `visitor.read` in the same way, for either audience: every visitor and the
staff of the live agent hold it, and an ordinary account's own record does not name it.

The owner of the workspace the agent is named after (`ws_<id>`, `client_mcp.workspace_owner`) also holds, on the same runs, the scopes
the agent's own tools need: `connectors.write` for the actions of its connections and MCP servers, `visitor.read` for its lookups and
`handoff.ask` for the hand-off (`_owner_offered`). An action still asks on its card. In the try-out the owner is alone: they are the one
who asked and the client who decides, so the authority marks them `own_trial` and policy lets them answer the card of their own call
(kernel/policy/decisions.py and consume.py; `not_requester` stays for everyone else, and for them everywhere else). After Approve the
call is really sent. Two kinds stay with client staff as before: mail (`email_withheld` keeps `send_email` out of the run of a person
whose own record lacks `connectors.write`, and its card is never the asker's to answer) and an SSH host (`credentials.check_kind`).

Where it applies, and only there:

- "Try it here" (`POST /api/workspaces/{id}/agent/runs`, the session `agent:<workspace>`, and a fresh conversation continued
  from it): `hosts/spec_routing.py` widens the route's principal for the built agent's new run (`BuilderRunAuthority.principal`),
  and the Studio host's authority answers the same widened identity to every check made while that agent's runs are handled
  (`BuilderRunAuthority.running`), so the run's stored principal, dispatch's current authority and the owner checks that compare
  the two (session search, memory) agree.
- A self-test case: the test world's authority (`hosts/test_world._WorldAuthority`) gives the world's person the same scopes, never
  the mark: its cards are the self-test's own to decide, against a stand-in.

What it never does: change the person's grant or their record (`identity_registry` is untouched: the API's sign-in and every
other route read the person as they are), widen the person's designer run (the brain's own spec has no code sandbox, and its runs
are never handled under `running`), give anything to a person who may not build (a chat-only team member), to a customer agent
beyond that read (validation refuses the sandbox there), or keep an EXECUTE tool in Chat mode (`root_scope` drops it, as before).

Imported only by the Studio host's wiring and the test world, never by a delivered agent's host.
"""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar

from agentogami.connector_recipes import CONNECTOR_WRITE_SCOPE, EMAIL_TOOL
from agentogami.contracts import PrincipalKind
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.scopes import scopes_for

__all__ = ['BUILD_SCOPE', 'BuilderRunAuthority', 'as_builder', 'builder_scopes', 'email_withheld', 'gives_builder_scopes', 'is_mail']

BUILD_SCOPE = 'workspace.build'
VISITOR_READ_SCOPE = 'visitor.read'   # a public read's (= agentogami/client_mcp.py)
SANDBOX_SCOPE = 'tools.execute'   # the scope the code sandbox's own tools need (capabilities/code_sandbox/tools.py)


def _offered(spec) -> frozenset[str]:
    """What the live agent gives the people it serves and its builder's own record may lack: the sandbox's scope (internal, with
    the code sandbox) and the visitor's read (a public read of a connected MCP server)."""
    from agentogami.hosts.client_export import mcp_visitor_reads
    return frozenset({*((SANDBOX_SCOPE,) if 'code_sandbox' in spec.capabilities and spec.audience == 'internal' else ()),
                      *((VISITOR_READ_SCOPE,) if mcp_visitor_reads(spec) else ())})


def _owner_offered(spec) -> frozenset[str]:
    """What the owner of the agent's workspace holds beside `_offered`, to try each tool of their own agent: the scopes of the tools the
    agent brings itself (its modules and MCP servers) and of the hand-off."""
    from agentogami.hosts.client_export import served_grants
    return served_grants(spec) | ({CONNECTOR_WRITE_SCOPE, VISITOR_READ_SCOPE} if spec.tools.modules or spec.mcp else frozenset())


def gives_builder_scopes(spec) -> bool:
    """True for an agent whose builder or owner holds a scope of the live agent on its Studio runs."""
    return bool(_offered(spec) | _owner_offered(spec))


def _owns(owner, found: CurrentIdentity) -> bool:
    """`found` is `owner`, the (tenant, subject) who owns the agent's workspace (None: nobody known)."""
    return owner is not None and (found.principal.tenant_id, found.principal.subject_id) == tuple(owner)


def _may_build(found: CurrentIdentity | None) -> bool:
    return found is not None and found.principal.kind is PrincipalKind.USER and BUILD_SCOPE in found.principal.scopes


def builder_scopes(spec, found: CurrentIdentity | None, owner=None) -> frozenset[str]:
    """The scopes the person `found` (a current identity) holds on a Studio run of the built agent `spec`, beyond their own
    record: `_offered`, and `_owner_offered` for the `owner` of its workspace, through the spec's role ceiling. Empty for anyone but
    a person (a user) who may build, and for an agent that offers none."""
    from agentogami.hosts.delivery import TEAM_SCOPES   # the live team chat's cap (golive_deployer), read where it is set
    if not _may_build(found):
        return frozenset()
    offered = _offered(spec) | (_owner_offered(spec) if _owns(owner, found) else frozenset())
    return scopes_for(offered & TEAM_SCOPES, found.roles, spec.policy)


def as_builder(spec, found: CurrentIdentity | None, owner=None, *, trial=False) -> CurrentIdentity | None:
    """`found` with `builder_scopes` added to its principal, the same roles and never client staff it was not; `found` itself
    when nothing is added. `trial`: the run is a try-out in Studio, where the owner of the agent's workspace is also marked `own_trial`."""
    added = builder_scopes(spec, found, owner) - (frozenset() if found is None else found.principal.scopes)
    own = trial and _may_build(found) and _owns(owner, found)
    if not added and not own:
        return found
    return CurrentIdentity(found.principal.model_copy(update={'scopes': found.principal.scopes | added}), found.roles,
                           client_staff=found.client_staff, own_trial=own)


def is_mail(spec, tool: str) -> bool:
    """`tool` of the agent `spec` is the email capability's send. The name alone says nothing: an operation of the client's own API may
    be called `send_email` too (compose refuses an agent that has both)."""
    return tool == EMAIL_TOOL and 'email' in spec.capabilities


def email_withheld(record, spec, also=None):
    """Runtime's `_principal_hidden` port that keeps the email capability's send from a run of a person whose own `record` (the authority
    as it is outside a try-out or a test world) lacks `connectors.write`: sending mail stays with client staff, and the scope those runs
    hold for the agent's other actions must not bring it in. What the port `also` hides stays hidden beside it; `also` itself for an agent
    without the capability."""
    if not is_mail(spec, EMAIL_TOOL):
        return also

    async def hidden(principal):
        found = await record.current(principal.client_id, principal.tenant_id, principal.subject_id)
        own = frozenset() if found is not None and CONNECTOR_WRITE_SCOPE in found.principal.scopes else frozenset({EMAIL_TOOL})
        return own if also is None else own | await also(principal)
    return hidden


class BuilderRunAuthority:
    """The Studio host's authority: the host's own (`auth.authority_for`), except while a run of a built agent that
    `gives_builder_scopes` is handled (`running`), when a person who may build reads `as_builder`. Every other method and
    attribute is the host's own. `owner_of(spec name)`: the (tenant, subject) who owns the workspace the agent is named after.

    `running` is a context variable, so a task started inside it copies it and reads the widened identity also after the block has ended:
    start no long-lived task that reads the authority there."""

    def __init__(self, inner, owner_of=lambda name: None):
        self.record, self.owner_of = inner, owner_of   # `record`: the person as every other route and run reads them
        self._running: ContextVar = ContextVar('builder_run_spec', default=None)

    def __getattr__(self, name):
        return getattr(self.record, name)

    async def current(self, client_id, tenant_id, subject_id):
        found = await self.record.current(client_id, tenant_id, subject_id)
        running = self._running.get()
        return found if running is None else as_builder(running[0], found, running[1], trial=True)

    @contextmanager
    def running(self, spec, owner=None):
        """The checks made inside read the builder's widened identity, for `spec` (a built agent the rule covers; any other
        spec changes nothing) of the workspace `owner`."""
        token = self._running.set((spec, owner) if spec is not None and gives_builder_scopes(spec) else None)
        try:
            yield
        finally:
            self._running.reset(token)

    async def principal(self, spec, principal, owner=None):
        """The principal a new run of the built agent `spec` is admitted with, for the route's authenticated `principal`: the
        person's current record widened by `as_builder`, when that record is exactly `principal`; `principal` unchanged
        otherwise (no record, or a record that changed since the request was authenticated: fail closed)."""
        found = await self.record.current(principal.client_id, principal.tenant_id, principal.subject_id)
        if found is None or found.principal != principal:
            return principal
        return as_builder(spec, found, owner).principal

    async def requester(self, spec, owner, principal):
        """The person a try-out run of `spec` works for, as they are inside that run (the approval routes read them outside it)."""
        found = await self.record.current(principal.client_id, principal.tenant_id, principal.subject_id)
        return as_builder(spec, found, owner, trial=True)
