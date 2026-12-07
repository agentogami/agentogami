"""The packaged brain can ask for the exact human approval its always-approve tools require.

A pure policy evaluation against `brain_agentspec().policy` (no database, no model): `transition_quality_case`
(one fresh exact approval card per case-state transition) and `propose_skill` declare
ApprovalAlways, so without a client reviewer rule the policy denied them as "approval not admitted" and no
approval card could ever be created. `eval_run` / `run_agent_test` (the one 04.98 admission) are reachable
behind the client's approval card: the packaged ceiling names `workspace.evaluate` and a client reviewer rule, while
the deployment's token still has to hold the scope. The WooCommerce grants and the shop write's reviewer rule
are the packaged policy a designed shop agent keeps. Probe shape: review_q7_catalog.md finding 5.
"""
import datetime as dt

import pytest
from pydantic import BaseModel

from agentogami import contracts as c
from agentogami.kernel.policy import evaluate
from brain.kernel import brain_agentspec

DIGEST = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


class _Args(BaseModel):
    x: str = "1"


def _decide(spec, name, effect, scopes, granted=None):
    granted = frozenset(spec.policy.roles["client"] if granted is None else granted)
    principal = c.Principal(client_id="b", tenant_id="t", subject_id="u", kind="user", scopes=granted)
    identity = c.RunIdentity(principal=principal, acting_as=None, session_id="s", run_id="r", segment_id="g",
        root_run_id="r", parent_run_id=None, policy_revision=1, generation=0)
    tool = c.ToolSpec(name=name, version="1", input_model=_Args, effect=effect, scopes=frozenset(scopes),
        approval=c.ApprovalAlways())
    prepared = c.PreparedAction(op_id="o", call_key=("r", "k"), tool=name, tool_version="1", effect=effect,
        args={"x": "1"}, resource_key=None, preconditions={}, description="d", digest=DIGEST)
    scope = c.RunScope(allowed_tools=frozenset({name}), limits=c.Limits(model_requests=1, tool_calls=1,
        active_time_s=1.0, policy_denials=1, spend=1), depth=0,
        deadline=dt.datetime(2030, 1, 1, tzinfo=dt.timezone.utc))
    return evaluate(identity, prepared, scope=scope, tool=tool, policy=spec.policy)


@pytest.mark.parametrize("name,effect,scopes", [
    ("transition_quality_case", c.EffectClass.WRITE_IDEMPOTENT, {"workspace.propose"}),
    ("publish_quality_change", c.EffectClass.WRITE_IDEMPOTENT, {"workspace.propose"}),   # option T
    ("propose_skill", c.EffectClass.WRITE_IDEMPOTENT, {"tasks.write"}),
    ("brain.build_agent", c.EffectClass.WRITE_RECONCILABLE, {"workspace.build"}),  # control: already asks
])
def test_packaged_brain_asks_a_client_reviewer_for_always_approve_tools(name, effect, scopes):
    spec = brain_agentspec()
    rule = spec.policy.approvals.get(name)
    assert rule is not None, f"{name} has no packaged reviewer rule, so its call is denied before any card"
    assert (rule.reviewers.role, rule.reviewers.not_requester) == ("client", False)
    assert rule == spec.policy.approvals["brain.build_agent"], "same rule as the other always-approve tools"
    decision = _decide(spec, name, effect, scopes)
    assert isinstance(decision, c.Ask), decision
    assert decision.reviewers.roles == {"client"} and decision.reviewers.count == 1


def test_a_custom_tool_needs_no_client_card():
    """W7b (B1-01): a custom tool is registered when its tests pass, with no client card, so the packaged
    brain has no approve_scaffold_tool rule (and no composition offers that tool, hosts/wiring.py)."""
    assert "approve_scaffold_tool" not in brain_agentspec().policy.approvals


@pytest.mark.parametrize("name", ["approve_quality_set", "approve_quality_fixture"])
def test_the_set_and_fixture_publications_have_no_card_of_their_own(name):
    """The client confirms once, on the build card; that approval authorizes the quality set and fixture
    (hosts/build_approval.py). The packaged policy adds no reviewer rule, so publication itself asks nothing."""
    assert name not in brain_agentspec().policy.approvals


@pytest.mark.parametrize("name", ["eval_run", "run_agent_test"])
def test_the_self_test_has_no_card_of_its_own(name):
    """The client's one build approval authorizes the self-test (hosts/quality_evaluation.py), so the packaged
    policy adds no reviewer rule and the tool itself asks nothing; the deployment still has to grant the scope."""
    spec = brain_agentspec()
    assert name not in spec.policy.approvals


def test_evaluation_scope_is_a_ceiling_the_deployment_must_grant():
    spec = brain_agentspec()
    without = set(spec.policy.roles["client"]) - {"workspace.evaluate"}
    decision = _decide(spec, "eval_run", c.EffectClass.WRITE_RECONCILABLE, {"workspace.evaluate"}, granted=without)
    assert isinstance(decision, c.Deny), decision


def test_packaged_brain_carries_the_shop_grants_and_reviewer_for_a_designed_shop_agent():
    spec = brain_agentspec()
    roles = set(spec.policy.roles["client"])
    # Least privilege: read and write of the shop, not the owner-only customer list.
    assert {"woocommerce.read", "woocommerce.write"} <= roles and "woocommerce.customers.read" not in roles
    rule = spec.policy.approvals["update_order_status"]
    # A designed shop agent is customer-facing, so its write needs a client reviewer who is not the requester.
    assert (rule.reviewers.role, rule.reviewers.not_requester) == ("client", True)
    assert rule.reviewers.role in spec.policy.roles
    ask = _decide(spec, "update_order_status", c.EffectClass.WRITE_IDEMPOTENT, {"woocommerce.write"})
    assert isinstance(ask, c.Ask) and ask.reviewers.not_requester
    without = set(spec.policy.roles["client"]) - {"woocommerce.write"}
    deny = _decide(spec, "update_order_status", c.EffectClass.WRITE_IDEMPOTENT, {"woocommerce.write"}, granted=without)
    assert isinstance(deny, c.Deny), deny
