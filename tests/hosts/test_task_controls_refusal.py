"""(brain scan section 2.1, refusal 8: "candidate task controls differ from deployment" four times in two runs, retried blind):
the refusal names each task control that differs, with the deployment's value and the draft's; whether todo_write is offered
(`todo_tool`, off in the brain's p13 spec) is not a task control, so it never makes a candidate differ."""
from agentogami.hosts.spec_routing import _controls_refusal, _task_controls

DEPLOYMENT = {"idempotency_window_s": 600.0, "max_active_tasks_per_principal": 2, "max_task_runs_per_deployment": 5,
              "todo_tool": False}


def test_the_refusal_names_each_differing_control_with_both_values():
    text = _controls_refusal({**DEPLOYMENT, "idempotency_window_s": 60.0, "max_task_runs_per_deployment": 9}, DEPLOYMENT)
    assert text.startswith("candidate task controls differ from deployment (")
    assert "idempotency_window_s: the deployment's is 600.0, the draft's 60.0" in text
    assert "max_task_runs_per_deployment: the deployment's is 5, the draft's 9" in text
    assert "max_active_tasks_per_principal" not in text and "todo_tool" not in text


def test_todo_tool_is_not_a_task_control():
    assert _task_controls(DEPLOYMENT) == _task_controls({**DEPLOYMENT, "todo_tool": True}) == _task_controls(
        {key: value for key, value in DEPLOYMENT.items() if key != "todo_tool"})
    assert _task_controls(None) is None
