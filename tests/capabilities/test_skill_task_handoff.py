"""04.24/shared playbooks use an admitted task and the existing PR snapshot."""
import pytest


@pytest.mark.postgres
def test_shared_skill_uses_durable_task_binding_and_verified_open_pr_snapshot(pg_schema,tmp_path,monkeypatch):
    from agentogami.testing.skills import native_skill_case
    native_skill_case(pg_schema,tmp_path,monkeypatch,case='shared')


@pytest.mark.postgres
@pytest.mark.parametrize('case',['shared-expire','shared-staff-revoked'])
def test_shared_skill_commit_rechecks_lease_and_current_staff(pg_schema,tmp_path,monkeypatch,case):
    from agentogami.testing.skills import native_skill_case
    native_skill_case(pg_schema,tmp_path,monkeypatch,case=case)


@pytest.mark.postgres
def test_shared_skill_publication_meeting_a_held_policy_lock_is_a_busy_no_effect_failure(pg_schema,tmp_path,monkeypatch):
    """reference run 9: the task-bound publication's first unit takes the policy lock EXCLUSIVE (bounded); a held
    lock refuses before any intent, blob or files row, so a retryable no-effect failure, never UNKNOWN (design 7.6)."""
    from agentogami.testing.skills import native_skill_case
    native_skill_case(pg_schema,tmp_path,monkeypatch,case='shared-busy')
