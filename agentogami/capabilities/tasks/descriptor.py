"""04.41 / brain-growth4.1: durable Tasks, inert until explicitly composed."""
from pydantic import BaseModel, ConfigDict, Field


class TasksConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)
    idempotency_window_s: float = Field(gt=0, allow_inf_nan=False)
    max_active_tasks_per_principal: int = Field(gt=0)
    max_task_runs_per_deployment: int = Field(gt=0)
    # Whether the capability offers todo_write. The brain at prompt p13 plans in its project record and turns it
    # off; every other spec keeps it (the default), so its tool list is unchanged.
    todo_tool: bool = True


class TasksDescriptor:
    id = "tasks"
    version = "1.0.0"
    provides = frozenset({"tasks"})
    requires = frozenset()
    config_model = TasksConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def build(self, ctx):
        from .adapter import make_tools
        from .mutations import make_tools as mutation_tools
        from .auto_resume import make_tools as auto_resume_tools
        from .coding_files import make_tools as workspace_tools
        if ctx._task_artifacts is None:
            raise ValueError("tasks require the trusted task artifact guard")
        parts = make_tools(ctx.store, idempotency_window_s=ctx.config.idempotency_window_s)
        tools = parts.tools + mutation_tools(
            ctx.store, idempotency_window_s=ctx.config.idempotency_window_s) + auto_resume_tools(
            ctx.store, idempotency_window_s=ctx.config.idempotency_window_s) + workspace_tools(
            ctx.store, artifacts=ctx._task_artifacts, idempotency_window_s=ctx.config.idempotency_window_s)
        if not ctx.config.todo_tool:
            tools = tuple(binding for binding in tools if binding.spec.name != "todo_write")
        return parts.model_copy(update={"tools": tools})


descriptor = TasksDescriptor()
