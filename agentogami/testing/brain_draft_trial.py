"""RF-18b (review round 1, I2): try_draft's lost-response proof. The trial's answer is lost after the trial ran; dispatch must look
it up (WRITE_RECONCILABLE) and find it, so exactly one trial happened and none is sent twice.

The destination stands in for `hosts/draft_trial.DraftTrials` at its two doors (`execute`, `lookup`): it records each trial it
runs by the operation's key, as the real host records a trial run by the session the key names (`draft_trial.trial_session`), and
its lookup answers from that record. The real lookup over durable trial runs is proved by
tests/hosts/test_draft_trial_journey.py (a crash between start and finish, reconciled by the scanner)."""
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agentogami.contracts import AgentSpec, LookupAbsent, LookupFound, LookupIndeterminate, Principal
from agentogami.testing.fakes.connector import ResponseLost

ARGS = {'question': 'When do you open on Friday?'}
AGENT_ARGS = {'turns': ['When do you open on Friday?']}   # Try_agent's, through the same stand-in


@dataclass(frozen=True)
class TrialEffect:
    seq: int
    key: str
    payload: dict


@dataclass(frozen=True)
class _Call:
    kind: str


class _TrialReplyLoss:
    """try_draft's host at its two doors, with the answer of the first send lost after the trial ran."""

    def __init__(self, workspace_id):
        self.workspace_id = workspace_id
        self.calls, self.effects = [], []
        self.unreadable, self._lose = False, False
        self._ran = {}

    def lose_next_responses(self):
        self._lose = True

    def restore_status(self):
        self.unreadable = False

    def execute(self, action, **kwargs):
        self.calls.append(_Call('send'))
        key = action.idempotency_key
        if key not in self._ran:
            run_id = 'run_' + uuid4().hex
            self._ran[key] = {'ok': True, 'trial': 'trial ' + run_id, 'question': action.prepared.args.get('question'),
                              'answer': 'We open at 8 on Friday.', 'cost': '0.0010 USD', 'note': 'A trial of the UNBUILT draft.'}
            self.effects.append(TrialEffect(len(self.effects) + 1, key, dict(action.prepared.args)))
        if self._lose:
            self._lose = False
            raise ResponseLost('the trial ran; its answer was lost')
        return self._ran[key]

    def agent(self):
        """Try_agent's doors (`DraftTrials.agent()`) are the same two here."""
        return self

    async def run(self, action):
        """The tool's async door; the stand-in's blocking `execute` runs in a worker thread, where the checker observes it."""
        import asyncio
        return await asyncio.to_thread(self.execute, action)

    async def find(self, key):
        import asyncio
        return await asyncio.to_thread(self.lookup, key)

    def lookup(self, key):
        self.calls.append(_Call('lookup'))
        if self.unreadable:
            return LookupIndeterminate(reason='the trial records are unavailable')
        found = self._ran.get(key)
        return LookupAbsent() if found is None else LookupFound(receipt=found)


@contextmanager
def setup(*, agent=False):
    """try_draft's fixture; `agent`: try_agent's, the same stand-in at the same two doors."""
    from brain import trial_tools
    from brain.build_destination import BrainBuildDestination
    from brain.designer_destination import BrainDesignerDestination
    from brain import designer_ops as ops
    from brain.ext.workspace import WorkspaceStore
    from agentogami.hosts import brain_designer_ops as engine
    from agentogami.hosts.brain_designer_tools import designer_client_deps
    from agentogami.hosts.product import ProductServices
    from agentogami.kernel.compose import IdentitySpec
    from agentogami.testing.lost_response import ToolLostResponseFixture
    with TemporaryDirectory(prefix='rf18b-') as directory:
        store = WorkspaceStore(Path(directory))
        principal = Principal(client_id='draft-trial-fixture-' + uuid4().hex, tenant_id='t1', subject_id='u1', kind='user',
                              scopes={'workspace.propose', 'workspace.notes'})
        wid = ProductServices(directory, workspaces=store).create(principal)
        designer = BrainDesignerDestination(BrainBuildDestination(store, None, tenant_id='t1', workspace_id=wid,
            principal=principal, budget_ceiling=1.0), defaults=ops.Defaults(), validate=lambda spec: [],
            base_model=('fixture:model', 1000), engine=engine)
        trial = _TrialReplyLoss(wid)

        @contextmanager
        def bound(actual):
            assert actual is trial
            yield
        declared, args = (trial_tools.try_agent, AGENT_ARGS) if agent else (trial_tools.try_draft, ARGS)
        # what the destination sees: the arguments as given, frozen as dispatch prepares them (a list is a tuple)
        seen = {name: tuple(value) if isinstance(value, list) else value for name, value in args.items()}
        # The requester is client staff: try_draft and try_agent are offered only to staff (hosts/wiring.STAFF_ONLY_TOOLS), so a
        # requester who is not staff never gets the call this proof is about
        yield ToolLostResponseFixture(declared.spec, declared.fn, args,
            f'agentogami:draft_trial:{wid}', seen, bound, principal, native_destination=trial,
            client_deps=designer_client_deps(designer, trial_of=lambda identity, authority, target: trial),
            identity=IdentitySpec.model_validate({'tokens': [{'token': {'secret': 'testing/brain-draft-trial/requester'},
                'account': 't1', 'user': 'u1', 'roles': ['client'], 'scopes': ['workspace.propose', 'workspace.notes'],
                'client_staff': True}]}))


def fixture_client():
    from agentogami.kernel.compose import DeploySpec
    from agentogami.testing.brain_proposal import fixture_client as proposal_client
    client = proposal_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(name='native-brain-draft-trial-fixture', tools={'modules': ['brain.trial_tools']})
    raw['policy']['roles'] = {'client': ['workspace.propose', 'workspace.notes']}
    raw['policy']['approvals'] = {}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['workspace.propose', 'workspace.notes']
    deploy['identity']['tokens'][0]['roles'] = ['client']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))
