"""03.26 native proposal F3: drop the reply after the real file/event commit."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from agentogami.contracts import AgentSpec, Principal
from brain.build import BrainBuildDestination
from brain.proposal import BrainProposalDestination, propose_spec
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.fakes.connector import ResponseLost


@dataclass(frozen=True)
class ProposalEffect:
    seq: int
    key: str
    payload: dict


class _ProposalReplyLoss(BrainProposalDestination):
    def __init__(self, bound):
        super().__init__(bound)
        self.calls, self.effects, self._keys = [], [], set()
        self._lose, self.unreadable = False, False

    def lose_next_responses(self):
        self._lose = True

    def execute(self, action, notes=""):
        self.calls.append(type("ProposalCall", (), {"kind": "send"})())
        outcome = super().execute(action, notes=notes)
        # Independent real destination observations, after the atomic writer
        # and the fsynced event append. Only the acknowledgement is substituted.
        content = self.store.read_file(self.workspace_id, "design/proposed-spec.json")
        assert json.loads(content) == json.loads(action.prepared.args["spec"])
        events = [e for e in self.store._events(self.workspace_id) if e["type"] == "spec_proposed"
                  and e["payload"].get("operation_key") == action.idempotency_key]
        assert len(events) == 1
        if action.idempotency_key not in self._keys:
            self._keys.add(action.idempotency_key)
            self.effects.append(ProposalEffect(len(self.effects) + 1, action.idempotency_key, dict(action.prepared.args)))
        if self._lose:
            self._lose = False
            raise ResponseLost("proposal reply lost after real file/event commit")
        return outcome

    def lookup(self, key):
        raise AssertionError("idempotent proposal must use its same-key resend")


@contextmanager
def setup(*, note=None):
    if note is not None:
        from agentogami.testing.brain_notes import setup as notes
        with notes(note) as fixture:
            yield fixture
        return
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    from agentogami.testing.reference.harness import CLIENT_ROOT
    with TemporaryDirectory(prefix="b0326-proposal-") as folder:
        store = WorkspaceStore(Path(folder))
        wid = store.create("t1")
        # Proposal compilation constructs no agent, so no AgentHost/fake build
        # pipeline is needed for this real file destination.
        destination = _ProposalReplyLoss(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid))
        args = {"spec": json.dumps({"v": 1, "toggles": {}, "system_prompt": "Lost reply proposal",
                                    "dials": {"max_cost_usd": 0.5}})}
        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        with patch.dict("os.environ", {"AGENTOGAMI_CLIENT_ROOT": str(CLIENT_ROOT), "AGENTOGAMI_ENV": "dev",
                                       "AGENTOGAMI_CLIENT_ID": "proposal-fixture", "WORKSPACES_DIR": str(store.root)}):
            yield ToolLostResponseFixture(propose_spec.spec, propose_spec.fn, args,
                f"brain:workspace:{wid}:proposal", args, bound,
                Principal(client_id="fixture", tenant_id="t1", subject_id="u1", kind="user", scopes={"workspace.propose"}),
                None, native_destination=destination,
                identity=IdentitySpec.model_validate({"tokens": [
                    {"token": {"secret": "testing/brain-proposal/requester"}, "account": "t1", "user": "u1",
                     "scopes": ["workspace.propose"], "roles": ["client"]},
                ]}))


def fixture_client():
    from agentogami.testing.brain_build import fixture_client as build_client
    from agentogami.kernel.compose import DeploySpec
    client = build_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="native-brain-proposal-fixture", tools={"modules": ["brain.proposal"]})
    raw["policy"]["approvals"] = {}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"] = ["workspace.propose"]
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
