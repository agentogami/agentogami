"""04.99 F6 the weekly check tool's real ledger destination; lose only the committed acknowledgement (I3 lost-response proof).

The double is the production `_BoundImprovement` with a real WorkspaceStore and the real `weekly_alert` over a stored report
card of a fake evaluation host (the critic is not part of this proof: it writes nothing). It counts sends, observes the real
Inbox alert event after the commit and loses the first acknowledgement; the resent key must find the alert already there."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agentogami.adapters.http import spec_import
from agentogami.contracts import Principal
from brain import designer_ops as ops
from brain.build_destination import BrainBuildDestination
from brain.designer_destination import BrainDesignerDestination, _BoundImprovement, _BoundNamedQueries
from brain.ext.workspace import WorkspaceStore
from agentogami.hosts import brain_designer_ops as engine
from agentogami.hosts import quality_weekly
from agentogami.hosts.brain_designer_tools import designer_client_deps
from agentogami.hosts.brain_improvement import WeeklyResult
from agentogami.hosts.product import ProductServices
from agentogami.testing.brain_design_draft import DraftEffect
from agentogami.testing.fakes.connector import ResponseLost

ARGS = {'task': 'improvement-task', 'evaluation_id': 'week-1'}
CARD = {'report_sha256': '1' * 64, 'failures': [
    {'id': 'a' * 64, 'name': 'Has it shipped?', 'result': 'failed', 'tile': 'orders'}]}


class _Evaluation:
    """The read side of the evaluation host: the owner's workspace store and the stored card of each evaluation."""

    def __init__(self, store):
        self.store = store

    async def _human(self, actor, workspace_id):
        return self.store

    async def report_card(self, actor, workspace_id, evaluation_id):
        assert evaluation_id == ARGS['evaluation_id']
        return CARD


class _WeeklyReplyLoss(_BoundImprovement):
    def __init__(self, store, principal, workspace_id):
        super().__init__(None, principal, workspace_id)
        self.store, self.calls, self.effects = store, [], []
        self.unreadable, self._lose, self._reopen = False, False, False

    def lose_next_responses(self):
        self._lose = True

    async def weekly(self, task, evaluation_id):
        alert = await quality_weekly.weekly_alert(_Evaluation(self.store), self.principal, self.workspace_id,
                                                  evaluation_id, None)
        return WeeklyResult(evaluation_id=evaluation_id, alerted=alert is not None, alert=alert)

    def execute(self, action, **kwargs):
        self.calls.append(type('WeeklyCall', (), {'kind': 'send'})())
        if self._reopen:   # a fresh store has no remembered result or closure state
            self.store = WorkspaceStore(self.store.root)
        result = super().execute(action, **kwargs)
        alerts = quality_weekly.alerts_of(self.store, self.workspace_id)
        assert [item.evaluation_id for item in alerts] == [ARGS['evaluation_id']], 'a resent key records one alert, not two'
        checks = [e for e in self.store._events(self.workspace_id) if e['type'] == quality_weekly.CHECK_EVENT]
        assert len(checks) == 1
        if not self.effects:
            self.effects.append(DraftEffect(1, action.idempotency_key, dict(action.prepared.args)))
        if self._lose:
            self._lose, self._reopen = False, True
            raise ResponseLost('weekly check reply lost after the actual ledger commit')
        return result

    def lookup(self, key):
        raise AssertionError('an idempotent weekly write resends the same key through dispatch')


@contextmanager
def setup():
    from brain import improvement_tools
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix='b0499-') as directory:
        store = WorkspaceStore(Path(directory))
        principal = Principal(client_id='weekly-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
            scopes={'workspace.propose', 'workspace.notes'})
        wid = ProductServices(directory, workspaces=store).create(principal)
        bound = BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid, principal=principal, budget_ceiling=1.0)
        designer = BrainDesignerDestination(bound, defaults=ops.Defaults(), validate=lambda spec: [],
            base_model=('fixture:model', 1000), engine=engine, importer=spec_import)
        loss = _WeeklyReplyLoss(store, principal, wid)

        @contextmanager
        def binding(actual):
            assert actual is loss
            yield
        tool = improvement_tools.record_weekly_check
        yield ToolLostResponseFixture(tool.spec, tool.fn, ARGS, f'brain:workspace:{wid}:weekly:{ARGS["evaluation_id"]}',
            dict(ARGS), binding, principal, native_destination=loss,
            client_deps=designer_client_deps(designer, improvement_of=lambda identity, authority, workspace: loss),
            identity=IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-improvement/requester'},
                'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes']}]}))


# propose_named_query (D6): the same proof over the real staging of an inert fixed query ----------------------------------
NAMED_ARGS = {'credential': 'orders', 'name': 'order_totals', 'parameters': {'floor': 'int'},
              'tenant_column': 'tenant_id', 'row_cap': 2, 'timeout_ms': 2000,
              'sql': 'SELECT tenant_id,total FROM orders WHERE total > %(floor)s ORDER BY total'}


class _NamedQueryHostDouble:
    """The production NamedQueryHost's real staging, with the credential lookup replaced by a fixed binding."""

    def __init__(self, products, root, binding):
        from types import SimpleNamespace
        from agentogami.hosts.brain_named_queries import NamedQueryHost
        self.inner = NamedQueryHost(SimpleNamespace(client=SimpleNamespace(root=root)), products, None)
        self.binding = binding

    async def stage(self, actor, workspace_id, args):
        import asyncio
        from agentogami.hosts.brain_named_queries import named_query_of
        return await asyncio.to_thread(self.inner._stage, actor, workspace_id, self.binding, named_query_of(args))


class _NamedQueryReplyLoss(_BoundNamedQueries):
    def __init__(self, host, principal, workspace_id, store, root):
        super().__init__(host, principal, workspace_id)
        self.store, self.root, self.calls, self.effects = store, root, [], []
        self.unreadable, self._lose = False, False

    def lose_next_responses(self):
        self._lose = True

    def execute(self, action, **kwargs):
        self.calls.append(type('QueryCall', (), {'kind': 'send'})())
        result = super().execute(action, **kwargs)
        records = list((self.store._find(self.workspace_id) / 'design' / 'kept-queries').glob('q-*.json'))
        packages = list((self.root / 'src').glob('agentogami_kept_*/__init__.py'))
        assert len(records) == 1 and len(packages) == 1, 'a resent key stages one query, not two'
        if not self.effects:
            self.effects.append(DraftEffect(1, action.idempotency_key, dict(action.prepared.args)))
        if self._lose:
            self._lose = False
            raise ResponseLost('named query reply lost after the actual staged files')
        return result

    def lookup(self, key):
        raise AssertionError('an idempotent staging resends the same key through dispatch')


@contextmanager
def named_query_setup():
    from agentogami.adapters.sql import SqlBinding, SqlDestination
    from agentogami.contracts import SecretRef
    from brain import named_query_tools
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix='b0488-') as directory:
        root = Path(directory) / 'client'
        (root / 'src').mkdir(parents=True)
        store = WorkspaceStore(Path(directory) / 'w')
        principal = Principal(client_id='query-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
            scopes={'workspace.propose', 'workspace.notes'})
        products = ProductServices(Path(directory) / 'w', workspaces=store)
        wid = products.create(principal)
        bound = BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid, principal=principal, budget_ceiling=1.0)
        designer = BrainDesignerDestination(bound, defaults=ops.Defaults(), validate=lambda spec: [],
            base_model=('fixture:model', 1000), engine=engine, importer=spec_import)
        binding = SqlBinding(principal.client_id, 't1', 'u1', SecretRef(secret='orders'), '0',
                             SqlDestination('db.test', 5432, 'orders', 'public'))
        loss = _NamedQueryReplyLoss(_NamedQueryHostDouble(products, root, binding), principal, wid, store, root)

        @contextmanager
        def binder(actual):
            assert actual is loss
            yield
        tool = named_query_tools.propose_named_query
        yield ToolLostResponseFixture(tool.spec, tool.fn, NAMED_ARGS, f'brain:workspace:{wid}:design/kept-queries',
            dict(NAMED_ARGS), binder, principal, native_destination=loss,
            client_deps=designer_client_deps(designer, named_queries_of=lambda identity, authority, workspace: loss),
            identity=IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-named-query/requester'},
                'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes']}]}))
