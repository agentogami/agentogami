"""04.41: lazy fixture binding for the exact SQL-free task callback.

No host/driver imports at declaration time. The offline checker temporarily
binds the original store to its real runtime, preserving callback identity.
"""
from contextlib import contextmanager

from agentogami.capabilities.tasks.fixture import TaskLostResponseFixture

__all__ = ["TaskLostResponseFixture", "setup"]


@contextmanager
def setup(fixture: TaskLostResponseFixture, *, units, fence, artifacts=None, artifact_fence=None):
    """The offline checker's harness for a `TaskLostResponseFixture` (moved here from the declaration, review F4)."""
    from agentogami.kernel.state.namespaces import NamespaceStore
    assert type(fixture.store) is NamespaceStore and fixture.store._capability == "tasks"
    assert fixture.spec.name in {"create_task", "attach_task", "revise_task", "set_task_state", "todo_write", "ws_write", "ws_edit", "set_auto_resume"}
    guard = None
    if fixture.spec.name in {"ws_write", "ws_edit"}:
        from agentogami.capabilities.tasks.workspace import Workspace
        from agentogami.hosts.task_artifacts import GuardedTaskArtifacts
        assert type(fixture.workspace) is Workspace and fixture.workspace._store is fixture.store
        assert any(cell.cell_contents is fixture.workspace for cell in fixture.callback.__closure__ or ()), "fixture workspace differs from callback"
        guard = fixture.workspace._artifacts
        assert type(guard) is GuardedTaskArtifacts and artifacts is not None
        assert artifact_fence is not None and artifact_fence is not fence, "workspace fixture requires its separate run-only artifact fence"
    else:
        assert fixture.workspace is None
        assert any(cell.cell_contents is fixture.store for cell in fixture.callback.__closure__ or ()), "fixture store differs from callback"
    previous = fixture.store._units, fixture.store._fence
    if guard is not None:
        guard_previous = guard._units, guard._fence, guard._raw, guard._writes
        object.__setattr__(guard, "_units", units)
        # Match production: blob I/O holds only runtime's run fence;
        # the namespace mutation fence checks policy at metadata commit.
        object.__setattr__(guard, "_fence", artifact_fence)
        object.__setattr__(guard, "_raw", artifacts)
        # S4b: the owned write port belongs to the store it was built on (one client's bytes).
        from agentogami.hosts.task_artifacts import owned_artifact_writes
        object.__setattr__(guard, "_writes", None if guard_previous[3] is None
            else owned_artifact_writes(artifacts, guard_previous[3]._products))
    object.__setattr__(fixture.store, "_units", units)
    object.__setattr__(fixture.store, "_fence", fence)
    try:
        yield
    finally:
        object.__setattr__(fixture.store, "_units", previous[0])
        object.__setattr__(fixture.store, "_fence", previous[1])
        if guard is not None:
            object.__setattr__(guard, "_units", guard_previous[0])
            object.__setattr__(guard, "_fence", guard_previous[1])
            object.__setattr__(guard, "_raw", guard_previous[2])
            object.__setattr__(guard, "_writes", guard_previous[3])
