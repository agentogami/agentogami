"""What the served host refuses at start is never packaged, and the export carries the
reviewer rule of every write the built agent's own capabilities declare.

The cause: the export keeps a policy rule only for a tool the DESIGNING deployment composes (`tool_owner`, the brain's own tools),
and the brain has no shop, so a shop agent's `update_order_status` rule was dropped; every check before Go live read the brain's
policy, which has it, and the served container refused the spec at start.

Attack-asserting: a shop write never ships approval-free (it keeps its rule or gets the client team's derived one, and a customer
is never its reviewer); a spec the served host would refuse is refused by Go live's precheck, the export, by path and rule."""
import io
from types import SimpleNamespace
import json
import zipfile

import pytest

from test_client_export_guards import export_inputs, render, staging  # noqa: F401
from agentogami.contracts import AgentSpec
from agentogami.hosts.client_export import ExportRefused, exported_policy, visitor_scopes
from agentogami.hosts.start_refusal import SPEC_REFUSED, refusal_of
from agentogami.hosts.woocommerce_wiring import WooCommerceFile

# The brain's own composition (clients/brain/src/brain/kernel.py): it has no shop, no schedules and no hand-off tool.
BRAIN_OWNER = {'brain.build_agent': 'brain', 'create_task': 'tasks', 'search_knowledge': 'retrieval', 'web_fetch': 'web'}
BRAIN_SCOPES = {'create_task': ('tasks.write',), 'search_knowledge': (), 'web_fetch': ()}
CLIENT = ['tools.read', 'woocommerce.read', 'woocommerce.write', 'handoff.ask', 'schedules.read', 'schedules.write']
SHOP = {'woocommerce': {}, 'handoff': {}}
SHOP_BINDING = WooCommerceFile(shop='https://shop.example.com/store', account='t1', user='u1', key='woo-key', secret='woo-secret')


def _brain_policy():
    from brain.kernel import brain_agentspec
    return brain_agentspec().policy.model_dump(mode='json')


def designed(export_inputs, *, capabilities=SHOP, audience='customer', policy=None):
    spec, deploy = export_inputs
    raw = spec.model_dump(mode='json')
    raw.update(profile='act', audience=audience, capabilities=capabilities, policy=policy or _brain_policy(),
               instructions='You help the shop\'s customers with their orders.')
    return AgentSpec.model_validate(raw), deploy


def test_the_shop_write_keeps_its_rule_though_the_designing_deployment_has_no_shop(export_inputs):
    """uc01's shape exactly: the brain's real policy, the brain's own tool map. Before only hand_off_to_person stayed."""
    spec, _ = designed(export_inputs)
    policy = exported_policy(spec, BRAIN_OWNER, audience='customer')
    assert set(policy['approvals']) == {'update_order_status', 'hand_off_to_person'}, policy['approvals']
    rule = policy['approvals']['update_order_status']['reviewers']
    assert rule['role'] == 'client' and rule['not_requester'] is True, 'staff review it; the customer never approves their own call'


def test_a_write_with_no_rule_in_the_designing_policy_gets_the_client_teams_rule(export_inputs):
    """Derived, never removed: the write waits for the client's team (the Inbox), whatever the designing policy held."""
    bare = {'roles': {'client': CLIENT}, 'approvals': {}}
    spec, _ = designed(export_inputs, policy=bare)
    customer = exported_policy(spec, BRAIN_OWNER, audience='customer')['approvals']
    assert customer == {'update_order_status': {'reviewers': {'role': 'client', 'not_requester': True}}}
    spec, _ = designed(export_inputs, capabilities={'trg': {}}, audience='internal', policy=bare)
    internal = exported_policy(spec, BRAIN_OWNER, audience='internal')['approvals']
    assert internal == {'create_schedule': {'reviewers': {'role': 'client', 'not_requester': False}}}


def test_a_shop_visitor_holds_the_shop_tools_scopes(export_inputs):
    """'s grant from the built agent's own tools (the designing deployment had none of them): the shop's reads and the write it
    may ask for, never the owner-only customer list."""
    spec, _ = designed(export_inputs)
    held = visitor_scopes(spec, BRAIN_OWNER, BRAIN_SCOPES)
    assert {'woocommerce.read', 'woocommerce.write', 'handoff.ask'} <= set(held), held
    assert 'woocommerce.customers.read' not in held and 'tools.read' not in held and 'tasks.write' not in held


def test_the_export_of_a_shop_agent_passes_the_served_hosts_own_check(export_inputs):
    spec, deploy = designed(export_inputs)
    data = render((spec, deploy), audience='customer', channels=('authenticated_api', 'public_widget'),
                  tool_owner=BRAIN_OWNER, tool_scopes=BRAIN_SCOPES, woocommerce=SHOP_BINDING)
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        agent = json.loads(archive.read('agent.yaml'))
        report = json.loads(archive.read('export-report.json'))
    assert 'update_order_status' in agent['policy']['approvals']
    assert report['check']['validation']['refusals'] == [], report['check']['validation']


def test_go_lives_precheck_refuses_a_spec_the_served_host_would_refuse(export_inputs, tmp_path):
    """A role set that does not hold the reviewer's role: the served host refuses it (write-without-reviewer), and so does Go live,
    after the export and before anything is sealed or written for the deployer, naming the path and the tool. The reason reads back
    as the stable code and the path, the brain sees it, and the attempts log keeps it once."""
    from tests.hosts.test_golive import Exporter, click, golive_of, requests_of, run
    from tests.hosts.test_quality_named_risk import principal
    from agentogami.hosts.attempts import read_attempts
    from agentogami.hosts.product import ProductServices
    narrowed = {'roles': {'staff': CLIENT}, 'approvals': {}}
    spec, deploy = designed(export_inputs, policy=narrowed)
    data = render((spec, deploy), audience='customer', channels=('authenticated_api', 'public_widget'),
                  tool_owner=BRAIN_OWNER, tool_scopes=BRAIN_SCOPES, woocommerce=SHOP_BINDING)
    products = ProductServices(tmp_path / 'workspaces')
    alice = principal()
    wid = products.create(alice)
    store = products.owned(alice, wid)
    golive = golive_of(tmp_path, products, alice, exporter=Exporter(data=data))
    click(store, wid, alice)
    run(golive.after_deliver(alice, wid))
    failed = run(golive.view(alice, wid))
    assert failed.status == 'failed' and requests_of(tmp_path) == [], 'nothing reached the deployer'
    reason = failed.reason
    assert reason.startswith('Go live stopped before anything started: the agent would not start'), reason
    assert 'policy.approvals.update_order_status.reviewers.role' in reason and 'not declared in policy.roles' in reason, reason
    assert refusal_of(reason) == (SPEC_REFUSED, 'policy.approvals.update_order_status.reviewers.role')
    from tests.hosts.test_golive_deployer import SPEC
    assert refusal_of(golive.refusal_for(alice, wid, SPEC)) == (SPEC_REFUSED, 'policy.approvals.update_order_status.reviewers.role')
    run(golive.view(alice, wid))
    rows, _ = read_attempts(store, wid)
    assert [(row['tool'], row['code']) for row in rows] == [('go_live', SPEC_REFUSED)]


def test_a_build_whose_delivered_agent_would_not_start_is_refused_before_any_card(export_inputs):
    """brain.build_agent's preparation (`refuse_unservable`, both build paths): the build is checked as the agent it delivers. The
    uc01 shape passes (its write keeps the client team's rule); a policy that cannot give the write a reviewer is refused with the
    rule and the path, the brain's normal tool refusal (`model_reason`), so it can fix the design."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.buildspec_destination import _SpecRefused, refuse_unservable
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate

    def check(spec):
        return validate(spec, deploy, catalog=CATALOG, act_requirements=act_requirements())
    spec, deploy = designed(export_inputs)
    refuse_unservable(check, spec, BRAIN_OWNER)
    narrowed, _ = designed(export_inputs, policy={'roles': {'staff': CLIENT}, 'approvals': {}})
    with pytest.raises(_SpecRefused) as refused:
        refuse_unservable(check, narrowed, BRAIN_OWNER)
    reason = refused.value.model_reason
    assert 'write-without-reviewer at policy.approvals.update_order_status.reviewers.role' in reason, reason
    assert 'update_order_status' in reason and 'not declared in policy.roles' in reason, reason


def _start_line(error):
    from agentogami.hosts.refusals import refusal_for
    return 'agentogami: cannot start: ' + refusal_for(error, None).why


@pytest.mark.parametrize('refusals, place', [
    (['tools.modules.weather.owner: a connector of another client cannot be part of this agent'], 'tools.modules.weather.owner'),
    (['mcp.crm.owner: an MCP server of another client cannot be part of this agent'], 'mcp.crm.owner'),
    (['capability memory: missing dependency store', 'budget: a ceiling is missing'], 'capabilities.memory, budget'),
    (['delegation requires trusted pinned host assembly'], 'assembly'),
    ([], 'assembly'),
])
def test_a_refusal_made_while_the_agent_is_put_together_names_its_place_too(refusals, place):
    """These refusals are sentences, not the check's records, and the start line said only "at its validation": two words the
    reader's strict pattern does not take, so the person saw Docker's "is unhealthy" and no reason at all."""
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.start_refusal import served_refusal
    line = _start_line(SpecRejected({'refusals': refusals}))
    assert f'refused at {place}: run agentogami check' in line, line
    assert refusal_of(served_refusal(line)) == (SPEC_REFUSED, place)


def test_a_place_never_carries_a_value():
    from agentogami.contracts import SpecRejected
    line = _start_line(SpecRejected({'refusals': ['https://user:pw@db.example/x: refused', 'a key sk-1234: refused']}))
    assert 'pw' not in line and 'sk-1234' not in line and 'refused at assembly:' in line


def test_the_served_host_names_the_connection_it_refuses_as_another_clients():
    from agentogami.connector_recipes import read_source
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.http_recipes import RecipeTools
    from tests.hosts.test_golive_credentials import connector
    module, source, _ = connector()
    with pytest.raises(SpecRejected) as refused:
        RecipeTools(None, authority=None, env='dev').bind(SimpleNamespace(client_id='glws_other', name='agent'), read_source(module, source))
    assert 'refused at tools.modules.crm.owner:' in _start_line(refused.value)


# --- (N2): a failed start shows its reason -------------------------------------------------------------------------------

REFUSAL_LINE = ('agentogami: cannot start: the spec is refused at policy.approvals.update_order_status: run agentogami check for '
                'the reasons')


def test_a_refused_start_keeps_the_served_agents_reason_and_never_a_value(tmp_path):
    """compose up fails ("is unhealthy"); the app's log ends with the host's refusal line. The state's reason is that line's spec
    path, never Docker's "unhealthy" alone and never another log line (an environment value the app printed before)."""
    from test_golive_deployer import Docker, deployer_of, enqueue, state

    class Refusing(Docker):
        def __call__(self, args, timeout=900):
            if args[:1] == ['compose'] and self.step(args) == 'logs':
                self.calls.append(list(args))
                return 0, ('app-1  | AGENTOGAMI_SECRET_WOO_KEY=ck_live_value_never_shown\n'
                           'app-1  | postgres_dsn=postgresql://user:pw@db/agent\n' f'app-1  | {REFUSAL_LINE}\n')
            if args[:1] == ['compose'] and self.step(args) == 'up':
                self.calls.append(list(args))
                return 1, 'dependency failed to start: container app-1 is unhealthy'
            return super().__call__(args, timeout)

    deployer = deployer_of(tmp_path, docker=Refusing())
    enqueue(deployer)
    deployer.tick()
    found = state(deployer)
    assert found.status == 'failed', found
    assert 'its spec is refused at policy.approvals.update_order_status' in found.reason, found.reason
    assert 'unhealthy' not in found.reason and 'ck_live' not in found.reason and 'pw@' not in found.reason, found.reason
    assert refusal_of(found.reason) == (SPEC_REFUSED, 'policy.approvals.update_order_status')
    logs = [call for call in deployer.docker.calls if call[:1] == ['compose'] and 'logs' in call]
    assert logs and logs[0][-1] != 'app' and '--tail' in logs[0], 'the agent\'s own app service, its last lines only'


def test_a_start_that_printed_no_refusal_says_so_plainly_and_the_log_keeps_dockers_line(tmp_path):
    """The client read a container's name and an exit code. Both are the operator's, in the deployer's log."""
    from test_golive_deployer import Docker, deployer_of, enqueue, state
    deployer = deployer_of(tmp_path, docker=Docker(fail={'up': 1}))
    lines = []
    deployer.log = lines.append
    rid = enqueue(deployer)
    deployer.tick()
    assert state(deployer).reason == 'This version did not start.'
    [line] = [line for line in lines if 'failed at' in line]
    assert "failed at 'starting the agent'" in line and f'(request {rid})' in line and 'up failed' in line
    assert line.endswith('; nothing answers') and 'leaked-value' not in line


def test_the_brain_and_the_attempts_log_get_the_code_and_the_path(tmp_path):
    """The phase report names the path (the client's words and the designer's fact; the facts block states it, with no
    move), and the attempts log keeps one `go_live` row per request."""
    from brain.phases import phase_fact, render_facts_block
    from clients.brain import host_states as S
    from agentogami.hosts.attempts import read_attempts
    from agentogami.hosts.golive import GoLive
    where = 'policy.approvals.update_order_status'
    facts = dict(**S.phases(live_hash=None, serves_here=True, live_refused=where), evaluation=S.finished(S.PASSED, go_live=S.gate()))
    [reason] = facts['report'].state('deliver').reasons
    assert where in reason and where in phase_fact(reason) and 'spec_refused' in phase_fact(reason)
    shown = render_facts_block(facts['report'], committed=(2, 'c' * 64), evaluation=facts['evaluation'], noun='self-test')
    assert where in shown and 'spec_refused' in shown, shown
    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.product import ProductServices
    who = Principal(client_id='c1', tenant_id='t1', subject_id='u1', kind=PrincipalKind.USER, scopes=frozenset({'tools.read'}))
    products = ProductServices(tmp_path / 'workspaces')
    wid = products.create(who)
    store = products.owned(who, wid)
    sentence = 'the agent would not start: its spec is refused at ' + where + '. The Brain can fix this and build again.'
    for _ in range(2):
        GoLive._note_refusal(store, wid, 'req_1', sentence)
    rows, _ = read_attempts(store, wid)
    assert [(row['tool'], row['code'], row['detail']) for row in rows] == [('go_live', SPEC_REFUSED, 'refused at ' + where)]


def test_agentogami_check_on_the_uc01_served_project_does_not_say_ok():
    """The project the uc01 run exported (fixtures/uc01_served_project, copied from the served container's folder): `agentogami check`
    said "check ok (dev)" though the served host refused it at start. Now it names the same refusal the host printed."""
    from pathlib import Path
    from agentogami.hosts.check import check_client, render_text
    from agentogami.adapters.secrets import EnvSecretResolver
    report = check_client(Path(__file__).parent / 'fixtures' / 'uc01_served_project', 'dev', EnvSecretResolver({}))
    found = [(item.rule, item.where) for item in report.validation.refusals]
    assert ('write-without-reviewer', 'policy.approvals.update_order_status') in found, found
    assert 'check ok' not in render_text(report), render_text(report)


def test_the_uc01_journey_a_shop_agent_builds_starts_and_its_write_waits_for_the_team(export_inputs, tmp_path):
    """The live dead end (the brain could not give the write a reviewer, and dropped the order lookup) cannot happen: the uc01 shape
    (act, woocommerce and handoff, the brain's own policy) passes the build's check, its package passes the served host's own check
    and assembly, and a visitor's order-status write is an Ask for a client reviewer who is not the visitor (the Inbox card)."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.capabilities.woocommerce.descriptor import descriptor as woo
    from agentogami.contracts import Ask, PolicySpec
    from agentogami.hosts.buildspec_destination import refuse_unservable
    from agentogami.hosts.check import check_client
    from agentogami.adapters.secrets import EnvSecretResolver
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    from agentogami.kernel.compose.validation import _contributed_tools
    from agentogami.kernel.policy.scopes import scopes_for
    from tests.hosts.test_golive_visitor import _call, _visitor
    spec, deploy = designed(export_inputs)
    refuse_unservable(lambda built: validate(built, deploy, catalog=CATALOG, act_requirements=act_requirements()), spec, BRAIN_OWNER)
    data = render((spec, deploy), audience='customer', channels=('authenticated_api', 'public_widget'),
                  tool_owner=BRAIN_OWNER, tool_scopes=BRAIN_SCOPES, woocommerce=SHOP_BINDING)
    project = tmp_path / 'served'
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        archive.extractall(project)
    report = check_client(project, 'dev', EnvSecretResolver({}))
    assert report.validation.refusals == (), report.validation.refusals
    served = AgentSpec.model_validate(json.loads((project / 'agent.yaml').read_text()))
    built = [SimpleNamespace(spec=tool) for tool in woo.declared_tools({}, customer_facing=True)]
    assert _contributed_tools(served, 'dev', built, owner='woocommerce') == (), 'the served assembly accepts it'
    policy = PolicySpec.model_validate(served.policy.model_dump(mode='json'))
    visitor = _visitor(scopes_for(frozenset({'woocommerce.read', 'woocommerce.write', 'handoff.ask'}), ('visitor',), policy))
    [write] = [item.spec for item in built if item.spec.name == 'update_order_status']
    decision = _call(visitor, write, policy)
    assert isinstance(decision, Ask) and decision.reviewers.roles == {'client'} and decision.reviewers.not_requester, decision


# --- review: every kind of tool a delivered agent carries keeps its write's reviewer rule ------------------------------

RULE = {'reviewers': {'role': 'client', 'not_requester': True}, 'expires_after': None}
# (capabilities, tools.modules, the designing policy's rule a write of that kind is reviewed by, connector_writes)
KINDS = {
    'capability write': ({'woocommerce': {}}, [], 'update_order_status', False),
    'hand-off': ({'handoff': {}}, [], 'hand_off_to_person', False),
    'designed (registered) tool': ({}, ['agentogami.testing.reference.refund_tools'], 'refund_order', False),
    # connectors, custom tools and a connected MCP server's writes are reviewed by the one connector.write rule (WR1, WR2, item C)
    'connector, custom tool or MCP write': ({}, [], 'connector.write', True),
}


@pytest.mark.parametrize('kind', sorted(KINDS))
def test_every_kind_of_tool_keeps_its_writes_rule_and_the_served_check_accepts_it(export_inputs, kind):
    """Class test (the integrator's finding on 186cb5ab: a designed tool's `refund_order` rule was dropped, so the build was
    refused): for each kind of tool a delivered agent carries, the write's reviewer rule in the designing policy is in the exported
    policy unchanged (the same function the export and the build check run), and the served host's start check accepts the agent.
    A kept query is a read and needs none (covered by the export tests of kept queries)."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.hosts.client_export import own_tool_names
    from agentogami.hosts.requirements import act_requirements
    from agentogami.kernel.compose import validate
    capabilities, modules, rule, connector_writes = KINDS[kind]
    roles = {'client': [*CLIENT, 'orders.read', 'orders.write', 'connectors.write']}
    designing = {'roles': roles, 'approvals': {'brain.build_agent': RULE, rule: RULE}}
    spec, deploy = designed(export_inputs, capabilities=capabilities, policy=designing)
    spec = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'tools': {'modules': modules}})
    policy = exported_policy(spec, BRAIN_OWNER, audience='customer', connector_writes=connector_writes,
                             own_tools=own_tool_names(spec))
    assert policy['approvals'].get(rule) == RULE, (kind, policy['approvals'])
    assert 'brain.build_agent' not in policy['approvals'], 'the designing deployment\'s own rules never ship'
    if kind.startswith('connector'):
        return        # its tools exist only in a generated module (the export tests of connectors and custom tools run them)
    served = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'policy': policy})
    refused = [(item.rule, item.where) for item in validate(served, deploy, catalog=CATALOG,
                                                            act_requirements=act_requirements()).refusals]
    assert not [item for item in refused if item[0] == 'write-without-reviewer'], (kind, refused)
