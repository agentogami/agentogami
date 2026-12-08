"""04.90 P04-8: runtime consumes a trusted read port after run authorization.

These are port tests, not evidence that any task has passed a gate.
"""
import pytest

from agentogami.contracts import GuardViolation, NotFound, VerificationStatus
from runtime_harness import Ports, make_runtime, principal


@pytest.mark.postgres
def test_runtime_verification_reads_owned_run_and_preserves_absent_default(runtime_db):
    owner = principal(runtime_db.new_id('owner'))
    run_id = runtime_db.start(owner, runtime_db.new_id('session'), 'verify work', 'verification-port')
    async def scenario(engine):
        runtime = make_runtime(engine, Ports())
        assert (await runtime.result(run_id, owner)).verification_status is VerificationStatus.NOT_REQUESTED
        calls = []
        async def read(uow, run):
            calls.append((uow.scope, run.run_id, run.principal))
            assert (await uow.runs.get(run.run_id)).principal == owner
            return VerificationStatus.UNVERIFIED
        runtime._verification_status = read
        result = await runtime.result(run_id, owner)
        assert result.verification_status is VerificationStatus.UNVERIFIED, 'P04-8 must read the authoritative verifier'
        assert len(calls) == 1 and calls[0][1:] == (run_id, owner)
        with pytest.raises(NotFound):
            await runtime.result(run_id, principal('other-owner'))
        with pytest.raises(NotFound):
            await runtime.result(run_id, owner.model_copy(update={'client_id': 'other-client'}))
        assert len(calls) == 1, 'authorization must precede the verification reader'
    runtime_db.run(scenario)


@pytest.mark.postgres
def test_runtime_verification_rejects_untyped_passing_claim(runtime_db):
    owner = principal(runtime_db.new_id('owner'))
    run_id = runtime_db.start(owner, runtime_db.new_id('session'), 'verify work', 'verification-type')
    async def scenario(engine):
        runtime = make_runtime(engine, Ports())
        async def forged(uow, run):
            return 'passed'
        runtime._verification_status = forged
        with pytest.raises(GuardViolation, match='verification reader'):
            await runtime.result(run_id, owner)
    runtime_db.run(scenario)
