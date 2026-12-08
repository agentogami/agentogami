"""05.37 the designer draft's real destination; lose only the committed acknowledgement (I3 lost-response proof)."""
import json
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agentogami.contracts import AgentSpec, Principal
from brain import designer_ops as ops
from brain.build_destination import BrainBuildDestination
from brain.designer_destination import BrainDesignerDestination
from brain.ext.workspace import WorkspaceStore
from agentogami.adapters.http import spec_import
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts.brain_designer_tools import designer_client_deps
from agentogami.hosts.product import ProductServices
from agentogami.testing.fakes.connector import ResponseLost

WORDS = 'Keep customer details private'
ARGS = {'ops': [{'op': 'set_purpose', 'text': 'Answer questions and keep customer details private.',
                 'evidence': {'kind': 'client_words', 'text': WORDS}}]}


@dataclass(frozen=True)
class DraftEffect:
    seq: int
    key: str
    payload: dict


class _DraftReplyLoss(BrainDesignerDestination):
    def __init__(self, bound, principal):
        super().__init__(bound, defaults=ops.Defaults(), validate=lambda spec: [], base_model=('fixture:model', 1000),
                         engine=engine)
        self.principal = principal
        self.calls, self.effects = [], []
        self.unreadable, self._lose, self._reopen = False, False, False

    def lose_next_responses(self):
        self._lose = True

    def execute(self, action, **kwargs):
        self.calls.append(type('DraftCall', (), {'kind': 'send'})())
        if self._reopen:
            # A fresh store/destination has no remembered result or closure state.
            self.store = WorkspaceStore(self.store.root)
            self.bound = BrainBuildDestination(self.store, None, tenant_id='t1', workspace_id=self.workspace_id,
                principal=self.principal, budget_ceiling=1.0)
        result = super().execute(action, **kwargs)
        # Independent observation of the real file and journal, after the atomic replacement.
        state = self.read()
        assert state is not None and state.spec['instructions'] == ARGS['ops'][0]['text']
        events = [e for e in self.store._events(self.workspace_id) if e['type'] == 'designer_draft_written'
                  and e['payload']['operation_key'] == action.idempotency_key]
        assert len(events) == 1
        if not self.effects:
            self.effects.append(DraftEffect(1, action.idempotency_key, dict(action.prepared.args)))
        if self._lose:
            self._lose, self._reopen = False, True
            raise ResponseLost('designer draft reply lost after actual file and event commit')
        return result

    def lookup(self, key):
        raise AssertionError('an idempotent draft write resends the same key through dispatch')


@contextmanager
def setup():
    from brain import designer_tools
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix='b0537-') as directory:
        store = WorkspaceStore(Path(directory))
        principal = Principal(client_id='draft-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
            scopes={'workspace.propose', 'workspace.notes'})
        wid = ProductServices(directory, workspaces=store).create(principal)
        store.write_file(wid, 'needs/user-needs.md', f'- [S1] {WORDS}\n', 'brain')
        destination = _DraftReplyLoss(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid,
            principal=principal, budget_ceiling=1.0), principal)

        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        yield ToolLostResponseFixture(designer_tools.propose_agent_ops.spec, designer_tools.propose_agent_ops.fn, ARGS,
            f'brain:workspace:{wid}:{ops.DRAFT_PATH}', {'ops': tuple(ARGS['ops'])}, bound, principal, native_destination=destination,
            client_deps=designer_client_deps(destination),
            identity=IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-design-draft/requester'},
                'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes']}]}))


def fixture_client():
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.brain_proposal import fixture_client as proposal_client
    client = proposal_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(name='native-brain-design-draft-fixture', tools={'modules': ['brain.designer_tools']})
    raw['policy']['roles'] = {'client': ['workspace.propose', 'workspace.notes']}
    raw['policy']['approvals'] = {}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['workspace.propose', 'workspace.notes']
    deploy['identity']['tokens'][0]['roles'] = ['client']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


# propose_connector and propose_domain_tool: the same proof over their own real destinations -------------------------
from brain.connector_drafts import CONNECTOR_PATH, BrainConnectorDestination  # noqa: E402
from brain.domain_tool_destination import BrainDomainToolDestination  # noqa: E402

CONNECTOR_ARGS = {'name': 'orders', 'source': 'curl',
                  'text': "curl -X GET 'https://api.example.com/orders?status=open' -H 'Accept: application/json'"}
TOOL_CODE = 'def run(ctx):\n    return 1\n'
TOOL_TESTS = ("def test_happy():\n    assert callable(run)\n\ndef test_rejects_bad_input():\n    '''bad input -> typed error'''\n"
              "    assert True\n\n# idempotency: safe to retry (keyed by id)\n")
TOOL_MANIFEST = json.dumps({'name': 'lookup_order', 'version': 1, 'purpose': "Look up one order's status", 'side_effects': False,
    'secret_refs': [], 'egress': [], 'dependencies': [], 'reads': [], 'writes': [], 'traces_to': ['S1']})
DOMAIN_ARGS = {'name': 'lookup_order', 'code': TOOL_CODE, 'tests': TOOL_TESTS, 'manifest': TOOL_MANIFEST}


class _Loss:
    """Counts sends and loses the first acknowledgement after the real commit (mixed into a real destination)."""

    def _arm(self, principal):
        self.principal = principal
        self.calls, self.effects = [], []
        self.unreadable, self._lose, self._reopen = False, False, False

    def lose_next_responses(self):
        self._lose = True

    def lookup(self, key):
        raise AssertionError('an idempotent draft write resends the same key through dispatch')

    def _finish(self, action, result, observed):
        observed()
        if not self.effects:
            self.effects.append(DraftEffect(1, action.idempotency_key, dict(action.prepared.args)))
        if self._lose:
            self._lose, self._reopen = False, True
            raise ResponseLost('draft reply lost after actual file and event commit')
        return result

    def _reopened(self):
        if self._reopen:   # a fresh store/destination has no remembered result or closure state
            self.store = WorkspaceStore(self.store.root)
            self.bound = BrainBuildDestination(self.store, None, tenant_id='t1', workspace_id=self.workspace_id,
                principal=self.principal, budget_ceiling=1.0)


class _ConnectorReplyLoss(_Loss, BrainConnectorDestination):
    def __init__(self, bound, principal):
        BrainConnectorDestination.__init__(self, bound, importer=spec_import)
        self._arm(principal)

    def execute(self, action, **kwargs):
        self.calls.append(type('DraftCall', (), {'kind': 'send'})())
        self._reopened()
        result = BrainConnectorDestination.execute(self, action, **kwargs)

        def observed():
            document = self.read()
            assert CONNECTOR_ARGS['name'] in document['drafts']
            events = [e for e in self.store._events(self.workspace_id) if e['type'] == 'connector_draft_written'
                      and e['payload']['operation_key'] == action.idempotency_key]
            assert len(events) == 1
        return self._finish(action, result, observed)


class _DomainReplyLoss(_Loss, BrainDomainToolDestination):
    def __init__(self, bound, principal):
        BrainDomainToolDestination.__init__(self, bound)
        self._arm(principal)

    def execute(self, action, **kwargs):
        self.calls.append(type('DraftCall', (), {'kind': 'send'})())
        self._reopened()
        result = BrainDomainToolDestination.execute(self, action, **kwargs)

        def observed():
            assert self.store.read_file(self.workspace_id, 'tools/lookup_order/v1/tool.py') == TOOL_CODE
            events = [e for e in self.store._events(self.workspace_id) if e['type'] == 'domain_tool_scaffolded']
            assert len(events) == 1, 'a resent key scaffolds one version, not two'
        return self._finish(action, result, observed)


def _designer_with(kind):
    from agentogami.kernel.compose import IdentitySpec
    directory = TemporaryDirectory(prefix='b0538-')
    store = WorkspaceStore(Path(directory.name))
    principal = Principal(client_id='draft-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
        scopes={'workspace.propose', 'workspace.notes', 'credentials.write', 'tools.execute'})   # Issue #112: propose_connector, propose_domain_tool
    wid = ProductServices(directory.name, workspaces=store).create(principal)
    bound = BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid, principal=principal, budget_ceiling=1.0)
    designer = BrainDesignerDestination(bound, defaults=ops.Defaults(), validate=lambda spec: [], base_model=('fixture:model', 1000),
                                        engine=engine, importer=spec_import)
    loss = (_ConnectorReplyLoss if kind == 'connector' else _DomainReplyLoss)(bound, principal)
    if kind == 'connector':
        designer.connectors = loss
    else:
        designer.domain_tools = loss
    identity = IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-design-draft/requester'},
        'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes', 'credentials.write', 'tools.execute']}]})
    return directory, wid, principal, designer, loss, identity


@contextmanager
def connector_setup():
    from brain import designer_intake_tools
    from agentogami.testing.lost_response import ToolLostResponseFixture
    directory, wid, principal, designer, loss, identity = _designer_with('connector')
    with directory:
        @contextmanager
        def bound(actual):
            assert actual is loss
            yield
        binding = designer_intake_tools.propose_connector
        yield ToolLostResponseFixture(binding.spec, binding.fn, CONNECTOR_ARGS, f'brain:workspace:{wid}:{CONNECTOR_PATH}',
            CONNECTOR_ARGS, bound, principal, native_destination=loss, client_deps=designer_client_deps(designer),
            identity=identity)


@contextmanager
def domain_tool_setup():
    from brain import designer_intake_tools
    from agentogami.testing.lost_response import ToolLostResponseFixture
    directory, wid, principal, designer, loss, identity = _designer_with('domain')
    with directory:
        @contextmanager
        def bound(actual):
            assert actual is loss
            yield
        binding = designer_intake_tools.propose_domain_tool
        yield ToolLostResponseFixture(binding.spec, binding.fn, DOMAIN_ARGS, f'brain:workspace:{wid}:tools/lookup_order',
            DOMAIN_ARGS, bound, principal, native_destination=loss, client_deps=designer_client_deps(designer),
            identity=identity)


def tools_fixture_client(module='brain.designer_intake_tools'):
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.brain_proposal import fixture_client as proposal_client
    client = proposal_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(name='native-brain-intake-fixture', tools={'modules': [module]})
    raw['policy']['roles'] = {'client': ['workspace.propose', 'workspace.notes', 'tools.read', 'credentials.write', 'tools.execute']}
    raw['policy']['approvals'] = {}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['workspace.propose', 'workspace.notes', 'tools.read', 'credentials.write', 'tools.execute']
    deploy['identity']['tokens'][0]['roles'] = ['client']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


# load_agent: the same proof over the designer's real destination, the folder read through the host's seam ------------------
FOLDER = {'agent.yaml': 'name: Fixture agent\n', 'instructions.md': ARGS['ops'][0]['text'] + '\n'}
LOAD_ARGS = {'path': 'work/agent'}


class _FolderReplyLoss(_Loss, BrainDesignerDestination):
    def __init__(self, bound, principal):
        BrainDesignerDestination.__init__(self, bound, defaults=ops.Defaults(), validate=lambda spec: [],
                                          base_model=('fixture:model', 1000), engine=engine)
        self._arm(principal)

    def execute(self, action, **kwargs):
        self.calls.append(type('DraftCall', (), {'kind': 'send'})())
        self._reopened()
        result = BrainDesignerDestination.execute(self, action, **kwargs)

        def observed():
            assert self.read().spec['instructions'] == ARGS['ops'][0]['text']
            events = [e for e in self.store._events(self.workspace_id) if e['type'] == 'designer_draft_written'
                      and e['payload']['operation_key'] == action.idempotency_key]
            assert len(events) == 1
        return self._finish(action, result, observed)


@contextmanager
def load_agent_setup():
    from brain import load_agent_tool
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix='d734-') as directory:
        store = WorkspaceStore(Path(directory))
        principal = Principal(client_id='draft-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
            scopes={'workspace.propose', 'workspace.notes'})
        wid = ProductServices(directory, workspaces=store).create(principal)
        store.write_file(wid, 'needs/user-needs.md', f'- [S1] {WORDS}\n', 'brain')
        destination = _FolderReplyLoss(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid,
            principal=principal, budget_ceiling=1.0), principal)

        def folder_of(identity, workspace_id):
            async def read(path):
                return {'task': 'task_fixture', 'files': dict(FOLDER), 'skipped': []}
            return read

        @contextmanager
        def bound(actual):
            assert actual is destination
            yield
        binding = load_agent_tool.load_agent
        yield ToolLostResponseFixture(binding.spec, binding.fn, LOAD_ARGS, f'brain:workspace:{wid}:{ops.DRAFT_PATH}', LOAD_ARGS,
            bound, principal, native_destination=destination,
            client_deps=designer_client_deps(destination, work_folder_of=folder_of),
            identity=IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-design-draft/requester'},
                'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes']}]}))
