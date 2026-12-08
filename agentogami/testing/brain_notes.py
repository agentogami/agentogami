"""05.17 real document destinations; lose only the committed acknowledgement."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agentogami.contracts import AgentSpec, Principal
from brain.build_destination import BrainBuildDestination
from brain.document_tools import BrainNoteDestination
from agentogami.hosts.brain_notes import note_client_deps
from agentogami.hosts.product import ProductServices
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.fakes.connector import ResponseLost


CASES = {
    "record_needs": ({"statements": "Keep customer details private"}, "needs/user-needs.md", "- [S1] Keep customer details private\n"),
    "design_decision": ({"line": "Keep details private", "why": "Client request", "kind": "you-said", "traces_to": "S1"},
                        "decision-log.md", "### D1 — Keep details private\n- why: Client request\n- kind: you-said\n- traces_to: S1\n"),
    "write_adr": ({"title": "Small design", "ladder_path": "One agent", "decision": "No retrieval", "alternatives_rejected": "No corpus",
                   "left_out": "rag_quality: none - No corpus"}, "decision-log.md",
                  "### A1 ADR — Small design\n- ladder: One agent\n- decision: No retrieval\n- rejected: No corpus\n- left out: rag_quality: none — No corpus\n- traces_to: —\n"),
    "update_briefing": ({"text": "Next: review"}, "progress-briefing.md", "Next: review\n"),
    "update_lessons": ({"text": "- Read the complete current file — stale reads can overwrite newer work.\n"},
        "lessons-learned.md", "- Read the complete current file — stale reads can overwrite newer work.\n"),
    "update_knowledge_map": ({"text": "Sources\n- shop.example: products and returns\nGaps\n- Refund time is not stated\n"},
        "knowledge-map.md", "Sources\n- shop.example: products and returns\nGaps\n- Refund time is not stated\n"),
    # RF-22: the designer's part of PROJECT.md (the platform's part is derived on read and never written)
    # "now: review" is one current step: the plan rule the default prompt (p12) applies to a new plan (brain/project_record.py), and
    # free text at p11; the fixture must land at both ("Next: review" was refused at p12: no current step, so no effect to count)
    "update_project": ({"section": "now", "text": "now: review"}, "project/notes.json",
                       '{\n "next_id": 1,\n "now": "now: review",\n "schema": 1,\n "why": []\n}\n'),
}


@dataclass(frozen=True)
class NoteEffect:
    seq: int
    key: str
    payload: dict


class _NoteReplyLoss(BrainNoteDestination):
    def __init__(self, bound, name, principal):
        super().__init__(bound)
        self.principal = principal
        self.name = name
        self.calls, self.effects = [], []
        self.unreadable, self._lose, self._reopen = False, False, False

    def lose_next_responses(self):
        self._lose = True

    def execute(self, action, **kwargs):
        self.calls.append(type("NoteCall", (), {"kind": "send"})())
        if self._reopen:
            # A fresh store/destination has no remembered result or closure state.
            self.store = WorkspaceStore(self.store.root)
            self.bound = BrainBuildDestination(self.store, None, tenant_id="t1", workspace_id=self.workspace_id,
                principal=self.principal, budget_ceiling=1.0)
        result = super().execute(action, **kwargs)
        args, rel, expected = CASES[self.name]
        assert dict(action.prepared.args) == args
        assert self.store.read_file(self.workspace_id, rel) == expected
        receipts = [e for e in self.store._events(self.workspace_id) if e["type"] == "brain_note_written"
                    and e["payload"]["operation_key"] == action.idempotency_key]
        assert len(receipts) == 1 and receipts[0]["payload"]["model_result"] == result.model_result
        if not self.effects:
            self.effects.append(NoteEffect(1, action.idempotency_key, args))
        if self._lose:
            self._lose, self._reopen = False, True
            raise ResponseLost("note reply lost after actual file and event commit")
        return result

    def lookup(self, key):
        raise AssertionError("idempotent note must resend the same key through dispatch")


@contextmanager
def setup(name):
    if name == "record_connection_need":
        from agentogami.testing.brain_connections import setup as connection_setup
        with connection_setup() as fixture:
            yield fixture
        return
    if name in ("propose_agent_ops", "propose_connector", "propose_domain_tool", "load_agent"):   # 05.37/05.38, drafts
        from agentogami.testing import brain_design_draft as draft
        with {"propose_agent_ops": draft.setup, "propose_connector": draft.connector_setup,
              "propose_domain_tool": draft.domain_tool_setup, "load_agent": draft.load_agent_setup}[name]() as fixture:
            yield fixture
        return
    if name == "record_weekly_check":   # 04.99 F6: the weekly check's Inbox alert
        from agentogami.testing import brain_improvement
        with brain_improvement.setup() as fixture:
            yield fixture
        return
    if name == "propose_named_query":   # D6: a staged, inert fixed query
        from agentogami.testing import brain_improvement
        with brain_improvement.named_query_setup() as fixture:
            yield fixture
        return
    from brain import document_tools
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix="b0517-") as directory:
        store = WorkspaceStore(Path(directory))
        principal = Principal(client_id="note-fixture-" + uuid4().hex, tenant_id="t1", subject_id="u1",
            kind="user", scopes={"workspace.notes"})
        wid = ProductServices(directory, workspaces=store).create(principal)
        if name in ("design_decision", "write_adr"):
            store.write_file(wid, "needs/user-needs.md", "- [S1] Keep customer details private\n", "brain")
        destination = _NoteReplyLoss(BrainBuildDestination(store, None, tenant_id="t1", workspace_id=wid,
            principal=principal, budget_ceiling=1.0), name, principal)
        args, rel, _ = CASES[name]
        binding = getattr(document_tools, name)
        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        resource = "lessons" if name == "update_lessons" else rel
        yield ToolLostResponseFixture(binding.spec, binding.fn, args, f"brain:workspace:{wid}:{resource}", args, bound,
            principal,
            native_destination=destination, client_deps=note_client_deps(destination),
            identity=IdentitySpec.model_validate({"tokens": [{"token": {"secret": "testing/brain-notes/requester"},
                "account": "t1", "user": "u1", "roles": ["client"], "scopes": ["workspace.notes"]}]}))


def fixture_client():
    from agentogami.testing.brain_proposal import fixture_client as proposal_client
    from agentogami.kernel.compose import DeploySpec
    client = proposal_client()
    raw = client.spec.model_dump(mode="json")
    raw.update(name="native-brain-note-fixture", tools={"modules": ["brain.document_tools"]})
    raw["policy"]["roles"] = {"client": ["workspace.notes"]}
    raw["policy"]["approvals"] = {}
    deploy = client.deploy.model_dump(mode="json")
    deploy["identity"]["tokens"][0]["scopes"] = ["workspace.notes"]
    deploy["identity"]["tokens"][0]["roles"] = ["client"]
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


def serve_earlier_note_tools(monkeypatch):
    """RF-22: at p11 the packaged brain offers update_project in place of design_decision, write_adr and update_briefing
    (brain/kernel.py gates them by prompt version). A test of the typed-record path those three still use, under the p10
    rollback and in every conversation recorded before RF-22, serves that tool set with this; nothing else changes."""
    from brain import document_tools, kernel as brain_kernel
    for name in ("design_decision", "write_adr", "update_briefing"):
        monkeypatch.setattr(brain_kernel, name, getattr(document_tools, name), raising=False)

