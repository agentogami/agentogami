"""Real shipped Tasks ports for native compose fixtures (04.40-04.46)."""
from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.capabilities.tasks.descriptor import TasksConfig
from agentogami.hosts.task_artifacts import GuardedTaskArtifacts, task_artifact_names
from agentogami.hosts.task_controls import TaskControls
from agentogami.hosts.task_files import TaskFilePreflight
from agentogami.hosts.tasks import TaskPreflight, task_tables
from agentogami.hosts.requirements import act_requirements
from agentogami.testing.tasks import fixture_client

TASK_TOOLS = frozenset({"create_task", "attach_task", "read_task", "list_tasks", "revise_task",
                       "todo_write", "set_task_state", "ws_write", "ws_read", "ws_list", "set_auto_resume",
                       "ws_edit", "ws_glob", "ws_grep"})


def task_config():
    return dict(fixture_client().spec.capabilities["tasks"])


def task_ports(kwargs, *, config, artifact_root):
    """Use host wiring's real authority, stores, artifact guard and admission port."""
    units, budget, fence = kwargs["units"], kwargs["budget"], kwargs["fence"]
    authority, clock = kwargs.get("authority"), budget._clock
    artifacts = kwargs.get("artifacts")
    if artifacts is None:
        artifacts = FilesystemArtifactStore(artifact_root, client_id=kwargs["client_id"],
            referenced=task_artifact_names(units, kwargs["client_id"]))
    deploy = kwargs["deploy"]
    if deploy.budget.principal_day is None:
        kwargs["deploy"] = deploy.model_copy(update={"budget": deploy.budget.model_copy(update={
            "principal_day": fixture_client().deploy.budget.principal_day})})
    controls = TaskControls(authority=authority, config=TasksConfig.model_validate(config), clock=clock)
    budget._admission_guard = controls.admission_guard
    registered = kwargs.get("capability_tables", {})
    kwargs.setdefault("act_requirements", act_requirements())
    kwargs.update(artifacts=artifacts,
        capability_tables={**registered, "tasks": {**task_tables(), **registered.get("tasks", {})}},
        _tasks=TaskPreflight(units=units, budget=budget, fence=fence, authority=authority,
            clock=clock, controls=controls, file_preflight=TaskFilePreflight(artifacts)),
        _task_artifacts=GuardedTaskArtifacts(artifacts, units=units, fence=fence))
