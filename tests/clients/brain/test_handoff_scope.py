"""Try chats and self-tests run as the client, so the client's role (the brain's policy ceiling) and the owner's grant in
`clients/brain/deploy/prod.yaml` hold `handoff.ask`: a designed agent with `handoff` is offered its hand-off tool there, and a
case expecting a hand-off can pass. The two stay equal, and the scope grants nothing beyond asking for a hand-off: one tool needs
it, that tool is a read that always waits on a card, and the person who asked never takes it.
"""
import ast
from pathlib import Path

import yaml

from agentogami.capabilities.handoff.descriptor import HANDOFF_SCOPE, HANDOFF_TOOL, make_parts
from agentogami.contracts import ApprovalAlways, EffectClass

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"


def test_the_client_role_and_the_owners_grant_hold_handoff_ask_and_stay_equal():
    from brain.kernel import brain_agentspec
    role = list(brain_agentspec().policy.roles["client"])
    assert HANDOFF_SCOPE in role
    assert yaml.safe_load((BRAIN / "agent.yaml").read_text(encoding="utf-8"))["policy"]["roles"]["client"] == role
    assert yaml.safe_load((BRAIN / "rollback/agent.p11.yaml").read_text(encoding="utf-8"))["policy"]["roles"]["client"] == role
    [owner] = yaml.safe_load((BRAIN / "deploy/prod.yaml").read_text(encoding="utf-8"))["identity"]["google"]["allow"]
    assert owner["scopes"] == role, "the owner's grant equals the client role"
    invite = yaml.safe_load((BRAIN / "deploy/prod.yaml").read_text(encoding="utf-8"))["identity"]["google"]["invite_grant"]
    assert HANDOFF_SCOPE not in invite["scopes"], "an invited person's smaller grant is unchanged"


def test_the_scope_grants_only_asking_for_a_hand_off_which_staff_take():
    [binding] = make_parts().tools
    spec = binding.spec
    assert (spec.name, spec.scopes, spec.effect) == (HANDOFF_TOOL, frozenset({HANDOFF_SCOPE}), EffectClass.READ)
    assert isinstance(spec.approval, ApprovalAlways), "every hand-off is a card"
    from brain.kernel import brain_agentspec
    rule = brain_agentspec().policy.approvals[HANDOFF_TOOL]
    assert rule.reviewers.not_requester is True, "the client who asked never takes their own hand-off"
    # Nothing else names the scope as a requirement: every other use is an allow-list or the export's visitor grant.
    users = set()
    for path in (REPO / "agentogami").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        if any(isinstance(node, ast.Constant) and node.value == HANDOFF_SCOPE for node in ast.walk(tree)) or any(
                isinstance(node, ast.Name) and node.id == "HANDOFF_SCOPE" for node in ast.walk(tree)):
            users.add(path.relative_to(REPO).as_posix())
    assert users == {"agentogami/capabilities/handoff/descriptor.py", "agentogami/hosts/client_export.py",
                     "agentogami/hosts/delivery.py", "agentogami/hosts/appliance.py",
                     "agentogami/testing/conformance/handoff.py"}, users     # the last: the reference requester's refusal
