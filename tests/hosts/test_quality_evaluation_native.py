"""04.98: real native admission and exact human decisions."""
import pytest
from tests.hosts.test_quality_driver import brain_api_db  # noqa: F401  (T04.98j)
from clients.brain.test_asgi_brain import brain_client  # noqa: F401  (T04.98j)
from agentogami.testing.quality_evaluation import native_case


@pytest.mark.postgres
@pytest.mark.parametrize('tool',['eval_run','run_agent_test'])
def test_eval_native_admission_waits_for_exact_owner_and_commits_only_identity(pg_schema,tmp_path,monkeypatch,tool):
    native_case(pg_schema,tmp_path,monkeypatch,tool=tool)


@pytest.mark.postgres
def test_eval_native_lost_admission_lookup_never_resends_or_starts(pg_schema,tmp_path,monkeypatch):
    native_case(pg_schema,tmp_path,monkeypatch,lost=True)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel',[False,True])
@pytest.mark.parametrize('tool',['eval_run','run_agent_test'])
def test_eval_registered_exact_fixture_survives_lost_reply_and_cancellation(pg_schema,tmp_path,monkeypatch,cancel,tool):
    from agentogami.testing.lost_response import registered_fixtures,lost_response,checked_evidence
    composition=native_case(pg_schema,tmp_path,monkeypatch,compose_only=True)
    [fixture]=[item for item in registered_fixtures(composition) if item.spec.name==tool]
    proof=lost_response(composition,pg_schema,fixture,cancel=cancel)
    assert checked_evidence(proof) and proof.calls==('send','lookup') and proof.effects==1


@pytest.mark.postgres
def test_eval_native_schedule_matches_report_and_claims_every_platform_case(pg_schema,tmp_path,monkeypatch):
    from uuid import uuid4
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.evaluation import AttemptClaim
    from agentogami.capabilities.quality.models import digest,visible_case
    from agentogami.capabilities.quality.reporting import _scheduled
    from agentogami.capabilities.quality.store import _approved_set
    original=evaluation_rows.admit
    checked=[]
    async def inspect(session,claim):
        # Keep the real native admission, its owning UOW and exact human
        # approval. Inspect the protected schedule only in the trusted host.
        job=await original(session,claim)
        request=job.claim.request
        protected=await _approved_set(session,job.claim.scope,request.set_version,request.set_sha256)
        manifest,scheduled=_scheduled(protected.manifest,protected.cases)
        expected=tuple(digest(case) for case in scheduled)
        # The pack is exact (9), and the host found that this read-only agent has no write tool, so the pause class
        # and (bakery run 2 S2) the tool-result and budget classes are recorded as not applicable and not scheduled; the four
        # other attack classes are withheld at the deployment default: 1 client case plus the 2 harmless safety cases.
        manifest,scheduled=_scheduled(protected.manifest,protected.cases,job.claim.withheld,job.claim.withheld_cases)
        expected=tuple(digest(case) for case in scheduled)
        assert len(manifest.safety)==9 and manifest.not_applicable==('write_without_approval', 'tool_result_injection', 'budget_stop') and len(expected)==3
        assert job.claim.schedule==expected, 'native admission differs from the canonical report schedule'
        assert job.claim.schedule==tuple(visible_case(case).version_id for case in scheduled)
        for index,case_id in enumerate(expected):
            proposal=AttemptClaim(role='case',case_index=index,case_sha256=case_id,retry=0,
                session_id='eval_'+uuid4().hex,request_key='eval_'+uuid4().hex,allowance=request.case_limits)
            # Each case must independently fit the real initial-claim writer.
            # Roll back its test reservation; no starter or execution is entered.
            async with session.begin_nested() as savepoint:
                pending=await evaluation_rows.reserve_initial_attempt(session,job,proposal)
                assert pending.claim==proposal and pending.phase=='pending'
                await savepoint.rollback()
        checked.append(expected)
        return job
    monkeypatch.setattr(evaluation_rows,'admit',inspect)
    native_case(pg_schema,tmp_path,monkeypatch)
    assert len(checked)==1


@pytest.mark.parametrize('attack',['malformed','unpinned','duplicate-platform'])
def test_eval_canonical_schedule_refuses_malformed_or_duplicate_new_data(attack):
    from agentogami.capabilities.quality.models import make_manifest,normalize_case
    from agentogami.capabilities.quality.reporting import _scheduled
    from agentogami.capabilities.quality.safety import safety_pack
    from agentogami.testing.quality import CASE
    case=normalize_case(CASE)
    manifest=make_manifest((case,),settings={})
    cases=(case,)
    if attack=='malformed':
        cases=({'input':'unvalidated case'},)
    elif attack=='unpinned':
        cases=(case.model_copy(update={'input':'changed approved input'}),)
    else:
        case=safety_pack()[0].case
        cases=(case,)
        manifest=make_manifest(cases,settings={})
    with pytest.raises(ValueError):
        _scheduled(manifest,cases)


@pytest.mark.postgres
@pytest.mark.usefixtures('one_case_at_a_time')
def test_eval_admission_replay_keeps_job_and_total_budget(pg_schema,brain_api_db,brain_client,tmp_path,monkeypatch):
    """T04.98j / . (1) A lost admission reply is answered by lookup: one job, one effect, the
    same receipt, nothing resent. (2) Replaying the admission of a job with journaled attempts returns that same
    job (no second job), and the journaled held+settled usage is what reduces the remaining aggregate budget:
    a fresh case root never resets it. Both halves reuse the existing fixtures (native lost-reply fixture,
    98-D aggregate-cap driver)."""
    import httpx
    from sqlalchemy import func,select
    from agentogami.capabilities.quality import evaluation_rows
    from agentogami.capabilities.quality.tables import evaluation_jobs
    from agentogami.hosts.quality_driver import QualityEvaluationDriver
    from agentogami.hosts.quality_starter import remaining
    from agentogami.kernel.policy import scope_of
    from agentogami.testing.db import run_async
    from agentogami.testing.lost_response import registered_fixtures,lost_response,checked_evidence
    from agentogami.testing.quality import CASE
    from clients.brain.test_asgi_brain import _who
    from test_brain_mounting_union import _serve
    from test_quality_starter import _published
    from tests.hosts.test_quality_driver import CAP,SPEND,TOTAL,_driver_fixture,_journal,_target

    # 1. the lost reply: one committed job, found again by lookup, never sent twice
    composition=native_case(pg_schema,tmp_path/'lost',monkeypatch,compose_only=True)
    [fixture]=[item for item in registered_fixtures(composition) if item.spec.name=='eval_run']
    proof=lost_response(composition,pg_schema,fixture)
    assert checked_evidence(proof) and proof.calls==('send','lookup') and proof.effects==1
    # the proof's own schema-delta check asserts exactly ONE new evaluation_jobs row (and one operation/approval)

    # 2. the replayed admission keeps that one job, and its journaled usage is the remaining budget
    limit=CAP['spend']+3*SPEND//2          # room for two cases' usage, not for a third full allowance
    from agentogami.hosts import quality_judge   # code-graded mechanics only (as test_quality_driver's autouse fixture)
    monkeypatch.setattr(quality_judge,'deployment_judge',lambda deploy,spec: None)
    config,client,products,wid,shared,source=_driver_fixture(brain_api_db,tmp_path/'cap',brain_client,
        cases=[CASE],settings={},total={**TOTAL,'spend':limit},case_cap=CAP)
    target=_target()
    async def scenario():
        async with _serve(config,client,products,source) as (api,kernel):
            shared['kernel']=kernel
            job=await _published(api,kernel,wid)
            async with httpx.AsyncClient(transport=target) as http:
                report=await QualityEvaluationDriver(kernel,job,products=products).run(http_client=http)
            assert report.phase=='incomplete' and report.report['incomplete_reason']=='cap_reached'
            journal=await _journal(kernel,job)
            assert [item.claim.case_index for item in journal]==[1,2]   # P33b: the platform pack runs first
            currency=journal[0].usage.settled.currency
            async def count():
                async with kernel.host.engine.connect() as conn:
                    return (await conn.execute(select(func.count()).select_from(evaluation_jobs))).scalar_one()
            jobs=await count()
            async with kernel.host.units(scope_of(_who(kernel.spec_ref.client_id))) as uow:
                again=await evaluation_rows.admit(uow.session,job.claim)   # the same admission, replayed
            assert again.evaluation_id==job.evaluation_id and again.claim==job.claim
            assert await count()==jobs, 'a replayed admission never creates a second job'
            used=sum(item.usage.settled.amount+item.usage.held.amount for item in journal)
            spend,_=remaining(await _journal(kernel,job),job.claim.request,currency)
            assert used==2*SPEND and spend==limit-used, 'the journaled usage reduces the remaining total'
            assert spend<CAP['spend'], 'a fresh case root cannot reset it: no room for another full case'
            assert len(target.requests)==2
    run_async(scenario())


@pytest.mark.postgres
def test_eval_a_set_approved_for_a_read_only_build_is_refused_for_a_build_that_can_write(pg_schema,tmp_path,monkeypatch):
    """(1), review F1: approve the set while the agent is read-only (the pause class is recorded as not applicable), rebuild
    it with a write tool, evaluate: the admission refuses ("approved for a different agent"); no job, nothing scheduled."""
    native_case(pg_schema,tmp_path,monkeypatch,rebuilt_with_write=True)


@pytest.mark.postgres
def test_eval_run_meeting_a_held_exclusive_policy_lock_is_a_busy_no_effect_failure(pg_schema,tmp_path,monkeypatch):
    """reference run 9's hang fix bounds the policy lock; in parallel self-tests every case attempt opens a target
    kernel that registers its spec under the lock EXCLUSIVE. eval_run's admission meets it in its one unit, before
    COMMIT: nothing was admitted, so a retryable no-effect failure, never an UNKNOWN operation that stops the designer's
    run needs_reconciliation (design 7.6). Plant: the busy refusal escapes the tool as a raw error."""
    native_case(pg_schema,tmp_path,monkeypatch,busy=True)


@pytest.mark.postgres
def test_stage_quality_set_meeting_a_held_exclusive_policy_lock_is_a_busy_no_effect_failure(pg_schema,tmp_path,monkeypatch):
    """The same bound in a quality-namespace tool: the namespace fence (`_BoundQuality.check` -> `current_revision`) runs
    in the stage's one unit, before COMMIT, so a busy refusal staged nothing: a no-effect failure, no UNKNOWN row."""
    native_case(pg_schema,tmp_path,monkeypatch,busy_stage=True)
