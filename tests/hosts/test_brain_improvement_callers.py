"""04.99 F6: the improvement hosts have production callers, and the rules about who may call what are code, not habit.

A static scan of the product source (calls only, by syntax tree; no stack): each 99 host is built by the production caller;
`QualityCriticReader.evidence` is called only by `run_critic`, with the runner's pinned judge provider; `begin_round` is called
only by the improvement host, which hands it the continuation starter; the critic runner is built only there; and the weekly
schedule is a value the host computed from a stored record, never a constant a caller passes."""
import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2] / 'agentogami'
CALLER = 'hosts/brain_improvement.py'


def calls():
    """(file, call node) for every call in the product source."""
    found = []
    for path in ROOT.rglob('*.py'):
        for node in ast.walk(ast.parse(path.read_text(encoding='utf-8'))):
            if isinstance(node, ast.Call):
                found.append((str(path.relative_to(ROOT)), node))
    return found


def name_of(node):
    return node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, 'id', None)


def callers(name):
    return sorted({path for path, node in calls() if name_of(node) == name})


def test_each_improvement_host_has_the_production_caller():
    for name in ('QualityImprovement', 'QualityVersion', 'QualityCriticReader', 'QualityCriticRunner', 'weekly_alert',
                 'trigger_facts', 'run_critic', 'begin_round'):
        assert CALLER in callers(name), name + ' has no production caller'


def test_the_provider_of_the_critics_evidence_is_only_ever_the_runners_pinned_judge():
    named = [(path, node) for path, node in calls()
             if name_of(node) == 'evidence' and any(keyword.arg == 'provider' for keyword in node.keywords)]
    # The second look is the other caller; its evidence is withheld for the provider of the very judge settings its
    # runner is given (`judge=settings`), so in both the provider is the one that will read the evidence, never a name passed in
    assert sorted(path for path, _ in named) == [CALLER, 'hosts/quality_critic_run.py']
    providers = {path: ast.unparse(next(keyword.value for keyword in node.keywords if keyword.arg == 'provider'))
                 for path, node in named}
    assert providers == {'hosts/quality_critic_run.py': 'runner.judge.provider', CALLER: 'settings.provider'}
    source = (ROOT / CALLER).read_text(encoding='utf-8')
    second_look = source[source.index('async def second_look('):source.index('async def ask(')]
    # Its claims carry the second look's own tag (no round of the loop)
    assert 'QualityCriticRunner(self.kernel, actor=actor, task_id=task, judge=settings, tag=LOOK_TAG)' in second_look


def test_a_round_is_begun_and_a_critic_runner_built_only_by_the_improvement_host():
    assert callers('begin_round') == [CALLER]
    assert callers('QualityCriticRunner') == [CALLER]
    assert callers('mark_build_task') == ['hosts/quality_improvement.py']


def test_the_weekly_schedule_is_a_stored_record_never_a_constant_a_caller_passes():
    passed = [(path, ast.unparse(keyword.value)) for path, node in calls() if name_of(node) == 'trigger_facts'
              for keyword in node.keywords if keyword.arg == 'weekly_schedule_approved']
    assert passed == [(CALLER, 'await self.weekly_scheduled(actor, workspace_id)')]
