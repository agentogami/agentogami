"""A capability's own write that asks a person needs its reviewer rule BEFORE any host binds
the capability, so `validate` (the build, `agentogami check`, the served host's start check, the brain's check_spec) refuses what
the served host's assembly (`compose/parts._checked_parts`, `_contributed_tools`) would refuse at start.

Before: `validate` saw only the tools of `tools.modules`; a shop agent whose policy had no `update_order_status` rule passed every
check and was refused only inside the served container ("the spec is refused at policy.approvals.update_order_status").

Attack-asserting: the write with no rule (and with a rule that lets the requester approve their own call) is refused by name; the
class test runs over the whole capability catalog, so a new capability whose build adds a write that asks cannot slip past it."""
from __future__ import annotations

import ast
import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
import yaml
from compose_harness import AGENT_YAML, DEV_YAML, REPO

from agentogami.capabilities.catalog import CATALOG
from agentogami.contracts import AgentSpec, ApprovalAlways, EffectClass
from agentogami.hosts.requirements import act_requirements
from agentogami.kernel.compose import DeploySpec, validate
from agentogami.kernel.compose.capabilities import load_capability
from agentogami.kernel.compose.validation import _contributed_tools

# Capabilities whose build can add a write that asks but that never declare it, each with why validate need not know it here.
UNDECLARED = {
    # the brain's own capability: Go live and the export refuse it (client_export._CAPABILITIES), and the brain's deployment policy
    # carries the rules of its asking tools (clients/brain/src/brain/kernel.py)
    'quality': "the brain's own; never exported",
    # open_pr and propose_skill exist only with the brain host's own handles (`_pr`, `_skills`); the deployer refuses exec
    'exec': "its asking tools exist only with the brain host's own handles",
}


def _spec(capabilities: dict[str, Any], approvals: dict[str, Any], *, audience: str = 'customer') -> AgentSpec:
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding='utf-8'))
    raw.update(name='shop-probe', profile='act', audience=audience, tools={'modules': []}, capabilities=capabilities,
               policy={'roles': {'client': ['woocommerce.read', 'woocommerce.write', 'schedules.write', 'handoff.ask']},
                       'approvals': approvals})
    return AgentSpec.model_validate(raw)


def _deploy() -> DeploySpec:
    return DeploySpec.model_validate(yaml.safe_load(DEV_YAML.read_text(encoding='utf-8')))


def _reviewer(not_requester: bool = True) -> dict[str, Any]:
    return {'reviewers': {'role': 'client', 'not_requester': not_requester}}


def _write_rule(spec: AgentSpec) -> list[tuple[str, str]]:
    report = validate(spec, _deploy(), catalog=CATALOG, act_requirements=act_requirements())
    return [(item.rule, item.where) for item in report.refusals if item.rule == 'write-without-reviewer']


def test_a_shop_write_without_its_reviewer_rule_is_refused_before_any_shop_is_bound() -> None:
    """The uc01 spec's shape: woocommerce and handoff, a rule for the hand-off only. Refused at the write's path, naming the tool;
    a rule that lets the customer approve their own call is refused too; the rule the served host needs passes."""
    shop = {'woocommerce': {}, 'handoff': {}}
    handoff = {'hand_off_to_person': _reviewer()}
    assert _write_rule(_spec(shop, handoff)) == [('write-without-reviewer', 'policy.approvals.update_order_status')]
    report = validate(_spec(shop, handoff), _deploy(), catalog=CATALOG, act_requirements=act_requirements())
    [refusal] = [item for item in report.refusals if item.rule == 'write-without-reviewer']
    assert 'update_order_status' in refusal.message and 'no reviewer' in refusal.message, refusal
    assert _write_rule(_spec(shop, {**handoff, 'update_order_status': _reviewer(False)})) == [
        ('write-without-reviewer', 'policy.approvals.update_order_status.reviewers.not_requester')]
    assert _write_rule(_spec(shop, {**handoff, 'update_order_status': _reviewer()})) == []


def test_a_schedule_write_without_its_rule_is_refused_on_an_internal_agent() -> None:
    assert _write_rule(_spec({'trg': {}}, {}, audience='internal')) == [
        ('write-without-reviewer', 'policy.approvals.create_schedule')]
    assert _write_rule(_spec({'trg': {}}, {'create_schedule': _reviewer(False)}, audience='internal')) == []


def _built_specs(capability_id: str, *, customer_facing: bool) -> tuple:
    """The ToolSpecs the capability's own `build` gives, on stand-in host handles that are never called (no database, no shop)."""
    descriptor = load_capability(CATALOG, capability_id)
    host = MagicMock()
    host._probe = SimpleNamespace(shop='https://shop.fixture.test', timeout_s=12.0)
    host.customer_facing = customer_facing
    ctx = SimpleNamespace(config=descriptor.config_model.model_validate({}), binding={}, env='dev', models={}, secrets=None,
                          root=Path('.'), store=MagicMock(), _woocommerce=host)
    parts = descriptor.build(ctx)
    return tuple(binding.spec for binding in parts.tools) + tuple(spec for item in parts.toolsets for spec in item.specs)


def _shape(specs) -> list[tuple]:
    return sorted((spec.name, spec.version, spec.effect.value, spec.approval.kind, tuple(sorted(spec.scopes))) for spec in specs)


def _asks(capability_id: str) -> bool:
    """Whether the capability's package builds a tool that asks a person (an `always` rule or an unknown effect)."""
    folder = REPO / 'agentogami' / 'capabilities' / capability_id
    for path in folder.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Name) and node.id == ApprovalAlways.__name__:
                return True
            if isinstance(node, ast.Attribute) and node.attr == EffectClass.UNKNOWN.name:
                return True
    return False


@pytest.mark.parametrize('capability_id', sorted(CATALOG))
def test_every_capability_that_asks_declares_the_tools_validate_checks(capability_id: str) -> None:
    """Class test over the catalog: a capability whose package builds a tool that asks a person declares its tools
    (`declared_tools`), so validate checks their reviewer rules before any host binds it; the declaration is what the build gives."""
    descriptor = load_capability(CATALOG, capability_id)
    declared = getattr(descriptor, 'declared_tools', None)
    if declared is None:
        assert not _asks(capability_id) or capability_id in UNDECLARED, (
            f'{capability_id} builds a tool that asks a person but declares no tools: validate cannot check its reviewer rule')
        return
    for customer_facing in (True, False):
        config = descriptor.config_model.model_validate({})
        assert _shape(declared(config, customer_facing=customer_facing)) == _shape(
            _built_specs(capability_id, customer_facing=customer_facing)), capability_id


@pytest.mark.parametrize('capability_id', sorted(name for name in CATALOG
                                                 if getattr(load_capability(CATALOG, name), 'declared_tools', None)))
def test_validate_refuses_exactly_what_the_served_assembly_refuses(capability_id: str) -> None:
    """The served host's assembly check (`_contributed_tools` over the built parts, compose/parts.py) and validate's static check
    give the same reviewer refusals for a spec with no rules, and both accept the spec once those rules exist."""
    for audience in ('customer', 'internal'):
        bare = _spec({capability_id: {}}, {}, audience=audience)
        built = [(item.rule, item.where) for item in _contributed_tools(
            bare, 'dev', [SimpleNamespace(spec=spec) for spec in _built_specs(capability_id, customer_facing=audience != 'internal')],
            owner=capability_id) if item.rule == 'write-without-reviewer']
        assert _write_rule(bare) == built, (capability_id, audience)
        needed = {where.split('.')[2]: _reviewer(audience != 'internal') for _, where in built}
        assert _write_rule(_spec({capability_id: {}}, copy.deepcopy(needed), audience=audience)) == [], (capability_id, audience)


@pytest.mark.parametrize('config', [{'tools': ['my_orders']}, {'read_only': True}])
def test_a_shop_setting_that_does_not_exist_names_the_one_route_there_is(config: dict[str, Any]) -> None:
    """Live uc01 (after the start refusal): the brain tried `tools` and `read_only` on the shop to drop its write and read only
    "is not a setting of this capability", then dropped the order lookup. The shop has no read-only form; the refusal says so and
    names the route that works: the write stays and the client's team approves each call in the Inbox."""
    from agentogami.kernel.compose.capabilities import check_capabilities
    _, failures = check_capabilities(CATALOG, {'woocommerce': config})
    checked, _ = check_capabilities(CATALOG, {'woocommerce': config})
    [text] = checked['woocommerce'].problems
    assert 'is not a setting of this capability' in text, text
    assert 'no read-only form' in text and 'update_order_status' in text and 'Inbox' in text, text


def test_a_capability_put_under_toggles_is_told_where_it_goes() -> None:
    """Live uc01: check_spec answered "compile unknown card 'woocommerce' in toggles" and nothing else."""
    from agentogami.buildspec_schema import BuildSpecError, resolve
    with pytest.raises(BuildSpecError) as refused:
        resolve({'v': 1, 'toggles': {'woocommerce': True}, 'system_prompt': 'x', 'dials': {'max_cost_usd': 1.0}})
    assert "unknown card 'woocommerce' in toggles" in str(refused.value) and 'add_capability' in str(refused.value)
