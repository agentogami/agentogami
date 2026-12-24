"""W2: the critic is told when a failure is confirmed ("failed 2 of 2", "failed 2 of 3"), so it does not treat a confirmed
failure as noise nor a single-sample one as settled. A case decided on one sample shows nothing new, and its projection (and
its digest) is unchanged. Plants: drop the field (the critic cannot tell), or always dump it (every evidence digest moves)."""
from agentogami.capabilities.quality.models import digest
from test_quality_findings import World, critic


def _with(world, confirmations):
    report = dict(world.report)
    report['cases'] = [dict(row, confirmation=confirmations[row['id']]) if row['id'] in confirmations else row
                       for row in report['cases']]
    return world.stored(report=report)


def test_the_critic_sees_how_many_trials_failed_and_nothing_new_for_a_single_sample():
    world = World()
    before = world.evidence()
    seen = critic().project_for_critic(_with(world, {digest(world.fail2): {'trials': 3, 'passed': 1, 'failed': 2},
                                                     digest(world.fail1): {'trials': 1, 'passed': 0, 'failed': 1,
                                                                           'unconfirmed': 'self-test budget'}}),
                                       world.transcripts(), withheld=frozenset({digest(world.held)}))
    by_id = {item.case_version_id: item for item in seen.failed}
    assert by_id[digest(world.fail2)].confirmed == 'failed 2 of 3'
    assert by_id[digest(world.fail1)].confirmed == 'not confirmed: self-test budget'
    assert '"confirmed":"failed 2 of 3"' in seen.model_dump_json()
    assert all(item.confirmed is None for item in before.failed)
    assert 'confirmed' not in before.model_dump_json() and before.sha256 == World().evidence().sha256


def test_the_critic_reads_what_the_agent_asked_for_without_the_values():
    """Its findings go to the Brain; the values of a call that waited may be the client's real data (the Tests page keeps them)."""
    world = World()
    report = dict(world.report)
    lines = ['this could not be tested here: create_order', 'what the agent asked for, with the values: create_order {"name": "Ana Real"}']
    report['cases'] = [dict(row, evidence=lines) if row['id'] == digest(world.fail2) else row for row in report['cases']]
    seen = critic().project_for_critic(world.stored(report=report), world.transcripts(), withheld=frozenset({digest(world.held)}))
    assert {item.case_version_id: item for item in seen.failed}[digest(world.fail2)].grade_reasons == (lines[0],)
    assert 'Ana Real' not in seen.model_dump_json()
