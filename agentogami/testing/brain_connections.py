"""04.88: real durable connection-note destination; lose only its acknowledgement.

The generic lost-response harness has no workspace attribution. Its explicit
testing-only binding isolates dispatch replay; host tests prove provenance.
"""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from agentogami.contracts import Principal
from brain.build_destination import BrainBuildDestination
from brain.connection_destination import BrainConnectionDestination, _BoundConnections
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts.product import ProductServices
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from agentogami.testing.fakes.connector import ResponseLost

NEED = {"service": "Orders", "ref": "orders", "kind": "postgresql", "scope": "Read order totals",
    "destination": {"host": "db.example.com", "port": 5432, "database": "orders", "schema": "public", "driver": "postgresql"}}


class _ReplyLoss(BrainConnectionDestination):
    def __init__(self, bound, principal):
        super().__init__(bound)
        self.principal = principal
        self.calls, self.effects = [], []
        self.unreadable, self.lose, self.reopen = False, False, False

    def lose_next_responses(self):
        self.lose = True

    def execute(self, action, *, principal=None):
        self.calls.append(SimpleNamespace(kind="send"))
        if self.reopen:
            self.store = WorkspaceStore(self.store.root)
            self.bound = BrainBuildDestination(self.store, None, tenant_id="t1", workspace_id=self.workspace_id,
                principal=self.principal, budget_ceiling=1.0)
        result = super().execute(action, principal=principal)
        if not self.effects:
            self.effects.append(SimpleNamespace(seq=1, key=action.idempotency_key, payload=NEED))
        if self.lose:
            self.lose, self.reopen = False, True
            raise ResponseLost("connection need committed; acknowledgement lost")
        return result

    def lookup(self, key):
        raise AssertionError("idempotent connection need resends its original key")


@contextmanager
def setup():
    from brain.connection_tools import record_connection_need
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix="b0488-") as directory:
        principal = Principal(client_id="connections-" + uuid4().hex, tenant_id="t1", subject_id="u1",
            kind="user", scopes={"workspace.notes", "credentials.write"})
        store = WorkspaceStore(Path(directory))
        wid = ProductServices(directory, workspaces=store).create(principal)
        destination = _ReplyLoss(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid,
            principal=principal, budget_ceiling=1.0), principal)
        def bind(identity):
            assert identity.principal == principal
            destination.bound._status(wid)
            return _BoundConnections(destination, None, None, principal, identity.run_id, identity.generation)
        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        yield ToolLostResponseFixture(record_connection_need.spec, record_connection_need.fn, NEED,
            destination.resource(), NEED, bound, principal, native_destination=destination,
            client_deps=_ClientDepsBinding(bind), identity=IdentitySpec.model_validate({"tokens": [{
                "token": {"secret": "testing/brain-notes/requester"}, "account": "t1", "user": "u1",
                "roles": ["client"], "scopes": ["workspace.notes", "credentials.write"]}]}))
