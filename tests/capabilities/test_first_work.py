"""T04.94: one governed First Work journey, including a real worker death."""
import pytest

from agentogami.testing.pr_native import native_pr_case


@pytest.mark.postgres
@pytest.mark.docker
@pytest.mark.slow
def test_first_work_acceptance(pg_schema, tmp_path, monkeypatch):
    proof = native_pr_case(pg_schema, tmp_path, monkeypatch, 'first-work')
    assert isinstance(proof, dict), 'First Work must return its complete native journey evidence'
    assert proof['automatic_resumes'] == 1
    assert proof['pr_effects'] == 1
    assert proof['worker_killed'] is True
    assert proof['task_state'] == 'done'
