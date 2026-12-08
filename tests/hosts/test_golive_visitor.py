"""A public-widget visitor of a delivered customer agent holds a separate `visitor` role with exactly the scopes of
the tools the approved build gives the customer audience, capped by the widget's scopes (client_export.visitor_scopes,
exported_policy; golive_deployer._visitor_grant; tools/brain_suite/adapters/deliver.py).

Attack-asserting: a visitor never reaches a staff-only tool (the shop's customer list, memory, tasks, credentials) nor a read
scoped to the whole account (a kept query: another customer's rows); a write keeps its approval and a visitor is never its
reviewer; staff keep their own role. The real-Docker proof (own order answered, another customer's refused, a write paused for
approval) is in the evidence folder."""
import io
import json
import zipfile

import yaml

from agentogami.contracts import (AgentSpec, ApprovalAlways, ApprovalNever, Ask, Deny, EffectClass, PolicySpec, Principal,
                                PrincipalKind, RunIdentity, RunScope, ToolSpec)
from agentogami.hosts.client_export import VISITOR_ROLE, exported_policy, visitor_scopes
from agentogami.hosts.delivery import DeliveryConfig, WIDGET_SCOPES
from agentogami.kernel.policy import evaluate
from agentogami.kernel.policy.scopes import scopes_for
from tests.hosts.test_golive_credentials import QUERY, credentialed_zip, deployer_with, serve
from tests.hosts.test_golive_deployer import WID, state
from tests.hosts.test_client_export_guards import export_inputs, staging  # noqa: F401  (fixtures)

# The designing deployment's own tools (the brain's composition): tool -> capability, tool -> scopes.
OWNER = {'search_products': 'woocommerce', 'my_orders': 'woocommerce', 'get_order': 'woocommerce',
         'get_customer': 'woocommerce', 'list_customers': 'woocommerce', 'update_order_status': 'woocommerce',
         'memory_write': 'memory', 'memory_read': 'memory', 'search': 'retrieval', 'create_task': 'tasks',
         'account_report': 'retrieval'}
SCOPES = {'search_products': (), 'my_orders': ('woocommerce.read',), 'get_order': ('woocommerce.read',),
          'get_customer': ('woocommerce.read',), 'list_customers': ('woocommerce.customers.read',),
          'update_order_status': ('woocommerce.write',), 'memory_write': ('memory.write',), 'memory_read': ('memory.read',),
          'search': (), 'create_task': ('tasks.write',),
          'account_report': ('tools.read',)}   # a read scoped to the whole account, as a kept query is
CLIENT = ['tools.read', 'tools.execute', 'tasks.read', 'tasks.write', 'credentials.write', 'memory.read', 'memory.write',
          'text.read', 'knowledge.read', 'woocommerce.read', 'woocommerce.write', 'woocommerce.customers.read']
POLICY = {'roles': {'client': CLIENT},
          'approvals': {'update_order_status': {'reviewers': {'role': 'client', 'not_requester': True}},
                        'brain.build_agent': {'reviewers': {'role': 'client', 'not_requester': False}}}}
# A signed-in visitor keeps their own memory in the agent's own database, so the memory tools' scopes are a visitor's
# (memory is no longer staff-only); the widget takes them off an anonymous visitor's grant at run time.
MEMORY = ['memory.read', 'memory.write']
VISITOR = sorted(['woocommerce.read', 'woocommerce.write', *MEMORY])
STAFF_ONLY = {'list_customers': 'woocommerce.customers.read', 'create_task': 'tasks.write',
              'kept query': 'tools.read', 'credentials': 'credentials.write'}


def shop_spec(audience='customer'):
    import tempfile
    from pathlib import Path
    from agentogami.hosts.client import load_client
    from agentogami.hosts.new import create_client
    root = Path(tempfile.mkdtemp()) / 'source'
    create_client('source-agent', root)
    raw = load_client(root, 'dev').spec.model_dump(mode='json')
    raw.update(audience=audience, profile='act', tools={'modules': []}, instructions='Shop helper.', policy=POLICY,
               capabilities={'woocommerce': {'idempotency_window_s': 60.0}, 'memory': {},
                             'retrieval': {'index': 'client-knowledge'}})
    return AgentSpec.model_validate(raw)


def test_the_export_gives_visitors_exactly_their_tools_scopes():
    spec = shop_spec()
    visitor = visitor_scopes(spec, OWNER, SCOPES)
    assert visitor == VISITOR, 'the shop tools and own memory a customer is given; no customer list, task or account-wide read'
    policy = exported_policy(spec, OWNER, audience='customer', visitor=visitor)
    assert policy['roles'] == {'client': CLIENT, VISITOR_ROLE: VISITOR}, 'staff keep their role; visitors get their own'
    kept = spec.policy.model_dump(mode='json')['approvals']['update_order_status']
    assert policy['approvals'] == {'update_order_status': kept} and kept['reviewers']['not_requester'], \
        'the write keeps its approval, and its reviewer is the staff role, never the visitor'
    assert exported_policy(shop_spec('internal'), OWNER, audience='internal', visitor=visitor)['roles'] == {'client': CLIENT}
    reading = AgentSpec.model_validate({**spec.model_dump(mode='json'), 'capabilities': {'retrieval': {'index': 'k'}}})
    assert exported_policy(reading, OWNER, audience='customer', visitor=[])['roles'] == {}, \
        'no approval stays, so no role narrows anyone; the widget grant alone bounds a visitor'
    assert visitor_scopes(spec, None, SCOPES) is None


def _export(*, visitor=VISITOR, roles=None, queries=(QUERY,)):
    """A served export as the platform writes it after (agent.yaml roles, export-report visitor_scopes)."""
    data = credentialed_zip(queries=list(queries))
    source, buffer = zipfile.ZipFile(io.BytesIO(data)), io.BytesIO()
    with zipfile.ZipFile(buffer, 'w') as archive:
        for info in source.infolist():
            body = source.read(info)
            if info.filename == 'agent.yaml':
                agent = json.loads(body)
                agent['policy'] = {'roles': roles if roles is not None else {'client': CLIENT, VISITOR_ROLE: list(visitor)},
                                   'approvals': {'update_order_status': POLICY['approvals']['update_order_status']}}
                body = json.dumps(agent).encode()
            elif info.filename == 'export-report.json':
                report = json.loads(body)
                report['inventory']['visitor_scopes'] = list(visitor) if visitor is not None else None
                body = json.dumps(report).encode()
            archive.writestr(info.filename, body)
    return buffer.getvalue()


def _served(tmp_path, data):
    deployer = deployer_with(tmp_path)
    rid = serve(deployer, data)
    deployer.tick()
    assert state(deployer).status == 'live', state(deployer).reason
    project = deployer.config.home / WID / 'versions' / rid / 'project'
    agent = json.loads((project / 'agent.yaml').read_text())
    widget = DeliveryConfig.model_validate(yaml.safe_load((project / 'deploy' / 'dev.delivery.yaml').read_text())).widget
    [staff] = yaml.safe_load((project / 'deploy' / 'dev.yaml').read_text())['identity']['tokens']
    return PolicySpec.model_validate(agent['policy']), widget, staff


def test_a_served_visitor_holds_its_role_and_never_a_staff_only_scope(tmp_path):
    policy, widget, staff = _served(tmp_path, _export())
    assert list(widget.roles) == [VISITOR_ROLE], 'the widget names the visitor role'
    assert sorted(widget.scopes) == VISITOR, 'the host grants exactly the export\'s visitor scopes'
    held = scopes_for(widget.scopes, widget.roles, policy)
    assert sorted(held) == VISITOR
    for tool, scope in STAFF_ONLY.items():
        assert scope not in held, f'a visitor reaches {tool}'
    assert staff['roles'] == ['client'], 'staff never hold the visitor role'
    assert 'credentials.write' in scopes_for(staff['scopes'], staff['roles'], policy), 'staff keep their vault'


def test_a_visitor_never_reads_the_whole_account(tmp_path):
    """A kept query is scoped to the account (every visitor's tenant), not to the visitor: an export that would grant its
    scope (an old export, or one that claims it) is served without it, so another customer's rows stay out of reach."""
    policy, widget, _ = _served(tmp_path, _export(visitor=['tools.read', 'woocommerce.read'],
                                                  roles={'client': CLIENT, VISITOR_ROLE: ['tools.read', 'woocommerce.read']}))
    assert 'tools.read' not in widget.scopes
    assert 'tools.read' not in scopes_for(widget.scopes, widget.roles, policy)
    # an export from before (no visitor_scopes, no visitor role) keeps its earlier grant, still without tools.read
    (tmp_path / 'old').mkdir()
    old_policy, old_widget, _ = _served(tmp_path / 'old', _export(visitor=None, roles={'client': CLIENT}))
    assert 'tools.read' not in old_widget.scopes and list(old_widget.roles) == []
    assert scopes_for(old_widget.scopes, old_widget.roles, old_policy) == frozenset(), 'a role-narrowed old agent: nothing'


def _visitor(scopes):
    principal = Principal(client_id='c1', tenant_id='acme', subject_id='widget-user:7', kind=PrincipalKind.USER,
                          scopes=frozenset(scopes))
    return RunIdentity(principal=principal, acting_as=None, session_id='s', run_id='r', segment_id='g', root_run_id='r',
                       parent_run_id=None, policy_revision=1, generation=0)


def _call(identity, tool, policy):
    from agentogami.contracts import Limits, PreparedAction
    import datetime as dt
    prepared = PreparedAction(op_id='op-1', call_key=('r', 'c'), tool=tool.name, tool_version=tool.version,
                              effect=tool.effect, args={}, resource_key=None, preconditions={}, description='x',
                              digest='e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855')
    scope = RunScope(allowed_tools=frozenset({tool.name}), depth=0,
                     limits=Limits(model_requests=4, tool_calls=4, active_time_s=60.0, policy_denials=3, spend=1),
                     deadline=dt.datetime(2027, 1, 1, tzinfo=dt.timezone.utc))
    return evaluate(identity, prepared, scope=scope, tool=tool, policy=policy)


def test_a_visitor_write_needs_an_approval_and_a_staff_only_tool_is_denied(tmp_path):
    from pydantic import BaseModel

    class Args(BaseModel):
        pass
    policy, widget, _ = _served(tmp_path, _export())
    visitor = _visitor(scopes_for(widget.scopes, widget.roles, policy))
    write = ToolSpec(name='update_order_status', version='1', input_model=Args, effect=EffectClass.WRITE_IDEMPOTENT,
                     scopes=frozenset({'woocommerce.write'}), approval=ApprovalAlways())
    decision = _call(visitor, write, policy)
    assert isinstance(decision, Ask) and decision.reviewers.roles == {'client'} and decision.reviewers.not_requester, \
        'a visitor\'s write waits for a staff reviewer who is not the visitor'
    for name, scope in (('list_customers', 'woocommerce.customers.read'), ('account_report', 'tools.read')):
        staff_only = ToolSpec(name=name, version='1', input_model=Args, effect=EffectClass.READ,
                              scopes=frozenset({scope}), approval=ApprovalNever())
        assert isinstance(_call(visitor, staff_only, policy), Deny), name
    memory = ToolSpec(name='memory_read', version='1', input_model=Args, effect=EffectClass.READ,
                      scopes=frozenset({'memory.read'}), approval=ApprovalNever())
    assert not isinstance(_call(visitor, memory, policy), Deny), 'a signed-in visitor reads their own memory'
    own = ToolSpec(name='get_order', version='1', input_model=Args, effect=EffectClass.READ,
                   scopes=frozenset({'woocommerce.read'}), approval=ApprovalNever())
    assert not isinstance(_call(visitor, own, policy), Deny), 'the visitor\'s own-order read is allowed (bound by identity)'


def test_the_widget_grant_never_exceeds_what_a_widget_may_grant():
    assert set(VISITOR) <= WIDGET_SCOPES and 'woocommerce.customers.read' not in WIDGET_SCOPES


def test_the_platform_export_writes_the_visitor_role_and_scopes_from_its_own_composed_tools(export_inputs):
    """ClientExport reads the designing deployment's composed tools (`tool_scopes`, `tool_owner`); render_project writes the
    `visitor` role into agent.yaml and `visitor_scopes` into the report, for a customer export only."""
    from types import SimpleNamespace
    from pydantic import BaseModel
    from agentogami.hosts.client_export import tool_owner, tool_scopes
    from tests.hosts.test_client_export_guards import render, woo_inputs

    class Args(BaseModel):
        pass
    specs = tuple(ToolSpec(name=name, version='1', input_model=Args, effect=EffectClass.READ, scopes=frozenset(scopes),
                           approval=ApprovalNever()) for name, scopes in SCOPES.items())
    routes = SimpleNamespace(default=SimpleNamespace(_spec_ref='ref'),
                             composer=SimpleNamespace(_assembled_tools=lambda ref: (specs, dict(OWNER))))
    assert tool_owner(routes) == OWNER and tool_scopes(routes)['update_order_status'] == frozenset({'woocommerce.write'})
    assert tool_scopes(None) is None
    inputs, binding = woo_inputs(export_inputs)
    archive = zipfile.ZipFile(io.BytesIO(render(inputs, woocommerce=binding, tool_owner=tool_owner(routes),
                                                tool_scopes=tool_scopes(routes))))
    policy = json.loads(archive.read('agent.yaml'))['policy']
    shop = ['woocommerce.read', 'woocommerce.write']   # this export's spec has the shop and no memory capability
    assert policy['roles'][VISITOR_ROLE] == shop and set(policy['approvals']) == {'update_order_status'}
    assert json.loads(archive.read('export-report.json'))['inventory']['visitor_scopes'] == shop
