"""04.90 exact-callback lost-COMMIT-ack proof; no connector stand-in."""
from dataclasses import replace

import pytest

from agentogami.testing.conformance.composition import assembled, migrate
from agentogami.testing.lost_response import registered_fixtures, lost_response, checked_evidence
from test_verification_native import client


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
def test_verification_native_lost_reply_keeps_one_current_result(pg_schema,monkeypatch,cancel):
    from agentogami.testing import lost_response as driver
    def no_fake(*args,**kwargs):
        raise AssertionError('verification cannot certify a connector substitute')
    monkeypatch.setattr(driver,'FakeConnector',no_fake)
    migrate(pg_schema)
    with assembled(client(),pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name=='verify_task')
        proof = lost_response(composition,pg_schema,fixture,cancel=cancel)
        assert checked_evidence(proof)
        assert proof.effects==1 and proof.calls==(('send',) if cancel else ('send','send'))
        assert proof.status==('unknown' if cancel else 'succeeded')
        assert not checked_evidence(replace(proof,effects=2))


@pytest.mark.postgres
def test_verification_uses_the_standard_capability_conformance_entry(pg_schema):
    from agentogami.testing.conformance.capabilities import check_capability_conformance
    migrate(pg_schema)
    with assembled(client(),pg_schema) as composition:
        evidence = check_capability_conformance(composition,pg_schema,'ver')
        assert evidence.capability_id=='ver' and evidence.run_id
        assert evidence.body_tools==('verify_task',) and evidence.requests>0


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
def test_verification_positive_artifact_lost_reply_retains_unknown_guard(pg_schema,cancel):
    from agentogami.testing.verification_lost_response import verification_lost_response
    migrate(pg_schema)
    with assembled(client(),pg_schema) as composition:
        fixture = next(f for f in registered_fixtures(composition) if f.spec.name=='verify_task')
        proof = verification_lost_response(composition,pg_schema,fixture,cancel=cancel,_positive_artifact=True)
        assert checked_evidence(proof)
        assert proof.effects==1 and proof.status==('unknown' if cancel else 'succeeded')
