"""04.65 real native memory F3 fixtures; only the acknowledgement is lost."""
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from unittest.mock import patch

from agentogami.contracts import Principal, PolicyApprovalSpec
from agentogami.kernel.compose import IdentitySpec
from agentogami.kernel.dispatch.namespaces import namespace_context
from agentogami.kernel.dispatch.tool_context import _ClientDepsBinding
from agentogami.testing.fakes.connector import ResponseLost


@dataclass(frozen=True)
class MemoryEffect:
    seq: int
    key: str
    payload: dict


class _MemoryFixtureBinding(_ClientDepsBinding):
    """Keep the exact authenticated binding while observing real publication."""
    def __init__(self, port):
        super().__init__(port.binding.bind, _bind_async=port.binding._bind_async)
        self.port, self.original = port, port._publish
        self.calls, self.effects, self.keys = [], [], set()
        self.lose, self.unreadable = False, False

    def lose_next_responses(self):
        self.lose = True

    def execute(self, action):
        self.calls.append(type("MemoryCall", (), {"kind": "send"})())
        result = self.original(action)
        authority, _ = namespace_context()
        principal = authority.deps.identity.principal
        row = self.port.store.memory_read(principal, action.prepared.args["folder"], action.prepared.args["path"])
        assert row["version"] == result["version"] and row["run_id"] == action.prepared.call_key[0]
        assert row["content"] == action.prepared.preconditions["result_content"]
        if action.idempotency_key not in self.keys:
            self.keys.add(action.idempotency_key)
            self.effects.append(MemoryEffect(len(self.effects) + 1, action.idempotency_key, dict(action.prepared.args)))
        if self.lose:
            self.lose = False
            raise ResponseLost("memory reply lost after real file/receipt publication")
        return result

    def lookup(self, key):
        raise AssertionError("idempotent memory uses its same-key resend")


@contextmanager
def setup_memory_fixture(port, spec, callback):
    from agentogami.testing.lost_response import ToolLostResponseFixture
    from agentogami.hosts.memory import MemoryHost
    from agentogami.testing.reference import harness
    # The kernel opener installed when this fixture starts: a catalog run's binder (native_fixture_bindings) already hands the
    # reviewed fixture shop to every kernel through the `_woocommerce` seam; opening wiring's own would consult the project's
    # deploy/<env>.woocommerce.yaml instead (SpecRejected when a conformance client selects woocommerce).
    opener = harness.open_kernel
    assert type(port) is MemoryHost
    assert spec.name in {"memory_write", "memory_edit"}
    original_ports = port.units, port.fence, port.authority, port.clock
    destination = _MemoryFixtureBinding(port)
    # Explicit reviewed offline actors; never customer's membership or a flag
    # from a model/tool argument. Defaults in all other fixtures stay unchanged.
    principal = Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user",
                          scopes={"memory.read", "memory.write"})
    reviewer = Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set())
    identity = IdentitySpec.model_validate({"tokens": [
        {"token": {"secret": "testing/memory/requester"}, "account": "t1", "user": "u1",
         "scopes": ["memory.read", "memory.write"]},
        {"token": {"secret": "testing/memory/reviewer"}, "account": "t1", "user": "reviewer-1",
         "roles": ["supervisor"]},
    ]})

    @asynccontextmanager
    async def wired(*args, **kwargs):
        kwargs["_conditional_approval_defaults"] = {name: PolicyApprovalSpec(reviewers={"role": "supervisor"})
            for name in ("memory_write", "memory_edit")}
        previous = port.units, port.fence, port.authority, port.clock
        async with opener(*args, **kwargs) as kernel:
            port.units, port.fence, port.authority, port.clock = kernel.host.units, kernel.runtime.fence, kernel.composer._authority, kernel.runtime.clock
            try:
                if spec.name == "memory_edit":
                    current = await port.authority.current(kernel.host.settings.client_id, "t1", "u1")
                    # Existing fixture input, before the checked operation. The
                    # current full read below is still a REAL governed call.
                    if port.store.memory_read(current.principal, "user", "proof.md") is None:
                        port.store.memory_commit(current.principal, "user", "proof.md", "before",
                            expected_version=None, key="fixture-existing-file", run_id="fixture-seed", check=lambda: None)
                yield kernel
            finally:
                port.units, port.fence, port.authority, port.clock = previous

    @contextmanager
    def bound(actual):
        assert actual is destination
        with patch.object(port, "_publish", destination.execute):
            yield

    args = ({"folder": "user", "path": "proof.md", "content": "remembered", "base_version": None}
            if spec.name == "memory_write" else
            {"folder": "user", "path": "proof.md", "old": "before", "new": "after", "replace_all": False})
    prelude = () if spec.name == "memory_write" else (("memory_read", {
        "folder": "user", "path": "proof.md", "offset": 1, "limit": 2000}),)
    try:
        with patch("agentogami.testing.reference.harness.open_kernel", wired), patch("agentogami.testing.lost_response.open_kernel", wired):
            yield ToolLostResponseFixture(spec, callback, args, "mem:user/u1:proof.md", args, bound,
                principal, reviewer, native_destination=destination, identity=identity,
                prelude=prelude, authenticated_human=True)
    finally:
        port.units, port.fence, port.authority, port.clock = original_ports
