"""03.25 native F3: lose the reply only after the real workspace binding.

Reuse 03.24's real destination, writer, compiler and desired-state receipt.
The injected destination observes its actual status replacement; there is no
FakeConnector or replacement tool callback in this fixture.
"""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import uuid4

from agentogami.contracts import AgentSpec, Principal
from brain.build import BrainBuildDestination, build_agent
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.fakes.connector import ResponseLost


class _BindOnlyHost:
    """The host seam `BrainBuildDestination.execute` calls, for fixtures whose build only binds a workspace.

    A build prepares an agent id, publishes it and (on a replay) asks whether it is resident. No agent is constructed and no model
    exists, so there is nothing to ask for one: the legacy `AgentHost` this replaces built agents with a model factory that failed
    the test if it was ever called. A second build supersedes the first as the real host did: the predecessor is quiesced, left
    out of `resident` on activation, and its archive descriptor is registered (`archives`); `quiesced` lists predecessors waiting for
    a commit or a cancel. The transcript and usage it hands the archive are empty."""

    def __init__(self):
        self.prepared, self.resident, self.quiesced, self.superseded, self.archives = set(), set(), set(), [], []

    def is_resident(self, agent_id):
        return agent_id in self.resident

    def quiesce_for_supersession(self, agent_id, *, reason, workspace_id=None):
        if agent_id is None:
            return None
        self.quiesced.add(agent_id)
        return SimpleNamespace(agent_id=agent_id, reason=reason, workspace_id=workspace_id)

    def prepare(self, spec, **kwargs):
        agent_id = "agent_" + uuid4().hex[:12]
        self.prepared.add(agent_id)
        return agent_id, spec

    def activate(self, agent_id, *, supersession=None, retain_superseded=False):
        self.prepared.discard(agent_id)
        self.resident.add(agent_id)
        if supersession is not None:
            self.resident.discard(supersession.agent_id)
            self.quiesced.discard(supersession.agent_id)
            self.superseded.append(supersession.agent_id)

    def discard_prepared(self, agent_id):
        self.prepared.discard(agent_id)

    def rehydrate(self, agent_id, resolved, **kwargs):
        self.resident.add(agent_id)

    def transcript(self, agent_id):
        return []

    def strict_transcript(self, store, workspace_id, resolved):
        return []

    def usage(self, agent_id):
        from brain.hosted_spec import _empty_usage
        return _empty_usage()

    def usage_is_durable(self, agent_id):
        return True

    def register_archive(self, store, descriptor):
        self.archives.append(descriptor)

    def cancel_supersession(self, reservation):
        self.quiesced.discard(reservation.agent_id)


@dataclass(frozen=True)
class BoundBuild:
    seq: int
    key: str
    payload: dict


class _BuildReplyLoss(BrainBuildDestination):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.calls, self.effects = [], []
        self.unreadable = False
        self._lose = False
        self._committed_status = None
        original = self.store.commit_agent_binding

        def commit(*args, **kwargs):
            result = original(*args, **kwargs)
            # Independent destination evidence: inspect the real file AFTER
            # the atomic replacement returned. A fake ToolOutcome cannot pass.
            path = self.store._find(self.workspace_id) / "status.json"
            self._committed_status = path.read_bytes()
            receipt = json.loads(self._committed_status)["build_keys"][kwargs["key"]]
            assert receipt == result["receipt"]
            self.effects.append(BoundBuild(len(self.effects) + 1, kwargs["key"],
                {"workspace_id": self.workspace_id, "spec_hash": receipt["spec_hash"]}))
            return result
        self.store.commit_agent_binding = commit

    def lose_next_responses(self):
        self._lose = True

    def execute(self, action):
        self.calls.append(type("BuildCall", (), {"kind": "send"})())
        outcome = super().execute(action)
        if self._lose:
            self._lose = False
            assert len(self.effects) == 1 and self._committed_status is not None
            if self.unreadable:
                (self.store._find(self.workspace_id) / "status.json").write_bytes(b"{")
            raise ResponseLost("real build reply lost after binding")
        return outcome

    def lookup(self, key):
        self.calls.append(type("BuildCall", (), {"kind": "lookup"})())
        return super().lookup(key)

    def restore_status(self):
        assert self._committed_status is not None
        (self.store._find(self.workspace_id) / "status.json").write_bytes(self._committed_status)


@contextmanager
def setup():
    """Lazy per-case storage; the declaration import performs no I/O."""
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix="agentogami-brain-f3-") as folder:
        store = WorkspaceStore(Path(folder))
        wid = store.create("t1")
        content = json.dumps({"v": 1, "toggles": {}, "system_prompt": "Native build fixture"})
        store.write_file(wid, "design/proposed-spec.json", content, authority="brain")
        args = {"workspace_id": wid, "spec_hash": "sha256:" + hashlib.sha256(content.encode()).hexdigest()}
        destination = _BuildReplyLoss(store, _BindOnlyHost(), tenant_id="t1", workspace_id=wid)
        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        yield ToolLostResponseFixture(build_agent.spec, build_agent.fn, args, f"brain:workspace:{wid}", args,
            bound, Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user",
                             scopes={"workspace.build"}),
            Principal(client_id="fixture", tenant_id="t1", subject_id="reviewer-1", kind="user", scopes=set()),
            native_destination=destination,
            # Fixed offline actors for the actual client and the standalone
            # supervisor fixture policies; no role or grant is inferred.
            identity=IdentitySpec.model_validate({"tokens": [
                {"token": {"secret": "testing/brain-build/requester"}, "account": "t1", "user": "u1",
                 "scopes": ["workspace.build"], "roles": ["client"]},
                {"token": {"secret": "testing/brain-build/reviewer"}, "account": "t1", "user": "reviewer-1",
                 "scopes": [], "roles": ["client", "supervisor"]},
            ]}))


def fixture_client():
    """Real offline host client for this native callback; designer stays assist."""
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.reference.writes import fixture_client as reference_client
    client = reference_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="native-brain-build-fixture", tools={"modules": ["brain.build"]})
    raw["policy"]["approvals"] = {"brain.build_agent": {"reviewers": {"role": "supervisor", "not_requester": True}}}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"] = ["workspace.build"]
    # This fixture's policy keeps the requester off its own build card (not_requester), so the
    # supervisor who decides it is a workspace administrator; a supervisor peer alone may only read the card.
    for token in deploy["identity"]["tokens"]:
        if token.get("user") == "reviewer-1":
            token["scopes"] = sorted({*token.get("scopes", ()), "operator"})
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
