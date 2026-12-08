"""04.80: the real schedule callbacks pass native composition and F3 checks."""
from dataclasses import replace
import pytest
from agentogami.contracts import AgentSpec
from agentogami.kernel.compose import DeploySpec
from agentogami.testing import tasks
from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures


def schedule_client():
    client = tasks.fixture_client()
    raw = client.spec.model_dump(mode='json')
    raw.update(name='schedule-fixture', capabilities={'trg': {'idempotency_window_s': 600.0}})
    raw['policy']['approvals'] = {'create_schedule': {'reviewers': {'role': 'supervisor', 'not_requester': True}}}
    deploy = client.deploy.model_dump(mode='json')
    deploy['identity']['tokens'][0]['scopes'] = ['schedules.read', 'schedules.write']
    return replace(client, spec=AgentSpec.model_validate(raw), deploy=DeploySpec.model_validate(deploy))


@pytest.mark.postgres
@pytest.mark.parametrize('name', ['create_schedule', 'pause_schedule', 'cancel_schedule'])
@pytest.mark.parametrize('cancel', [False, True])
def test_trg_native_callbacks_prove_durable_reply_loss(pg_schema, name, cancel):
    migrate(pg_schema)
    with assembled(schedule_client(), pg_schema) as composition:
        fixtures = registered_fixtures(composition)
        assert {item.spec.name for item in fixtures} == {'create_schedule', 'pause_schedule', 'cancel_schedule'}
        [fixture] = [item for item in fixtures if item.spec.name == name]
        proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
        assert checked_evidence(proof) and proof._fixture is fixture and proof._composition is composition
        assert proof.mode == 'WRITE_IDEMPOTENT' and proof.effects == 1
        assert proof.calls == (('send',) if cancel else ('send', 'send'))
        assert proof.status == ('unknown' if cancel else 'succeeded')


@pytest.mark.postgres
def test_trg_native_conformance_checks_all_four_tools_and_control_isolation(pg_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    migrate(pg_schema)
    with assembled(schedule_client(), pg_schema) as composition:
        proof = check_capability_conformance(composition, pg_schema, 'trg')
        assert proof.capability_id == 'trg'
        assert set(proof.body_tools) == {'create_schedule','pause_schedule','cancel_schedule','list_schedules'}
        assert 'control isolation' in proof.checks and proof.requests > 0
