"""04.54: actual runtime/owner approval/dispatch, offline GitHub destination only."""
import pytest

from agentogami.testing.pr_native import native_pr_case


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['owner', 'other-reviewer', 'lost-pr-response', 'revoked-during-secret',
    'scope-revoked-before-prepare', 'foreign-base-tree', 'lost-tool-response', 'cancelled-lost-tool-response',
    'nonstaff-owner', 'staff-revoked-during-secret', 'literal-resource',
    'branch-moved-before-pr', 'base-moved-before-pr', 'existing-exact-pr',
    'conflicting-existing-pr', 'ambiguous-existing-pr', 'lost-branch-response', 'scanner-after-branch', 'hard-kill-branch'])
def test_open_pr_native_requires_exact_owner_and_reconciles_lost_response(pg_schema, tmp_path, monkeypatch, case):
    native_pr_case(pg_schema, tmp_path, monkeypatch, case)


@pytest.mark.postgres
@pytest.mark.parametrize('case', ['scanner-revoked', 'scanner-cancelled', 'scanner-task-stopped',
    'scanner-verification-changed', 'scanner-provision-rotated', 'scanner-staff-revoked',
    'begun-pr-no-receipt', 'delayed-pr-response', 'lost-ref-response'])
def test_open_pr_partial_recovery_keeps_current_controls_and_never_repeats_begun_pr(pg_schema, tmp_path, monkeypatch, case):
    native_pr_case(pg_schema, tmp_path, monkeypatch, case)


@pytest.mark.postgres
@pytest.mark.parametrize('cancel', [False, True])
def test_open_pr_registered_f3_keeps_exact_callback_and_scoped_census(pg_schema, tmp_path, cancel):
    from agentogami.testing.lost_response import checked_evidence, lost_response, registered_fixtures
    from agentogami.testing.pr_fixture import PrLostResponseFixture
    with pytest.MonkeyPatch.context() as patch:
        composition = native_pr_case(pg_schema, tmp_path, patch, 'composition')
    [fixture] = [f for f in registered_fixtures(composition) if type(f) is PrLostResponseFixture]
    callback = fixture.callback
    proof = lost_response(composition, pg_schema, fixture, cancel=cancel)
    assert checked_evidence(proof)
    assert fixture.callback is callback
    assert proof.status == 'succeeded' and proof.calls == ('send', 'lookup') and proof.effects == 1


@pytest.mark.postgres
def test_open_pr_meeting_a_held_policy_lock_is_a_busy_no_effect_failure(pg_schema, tmp_path, monkeypatch):
    """reference run 9: the approved PR's first unit takes the policy lock EXCLUSIVE (bounded); a held lock refuses
    before any step is claimed or sent, so a retryable no-effect failure, never UNKNOWN (design 7.6; D178)."""
    native_pr_case(pg_schema, tmp_path, monkeypatch, 'busy')
