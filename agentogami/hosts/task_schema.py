"""04.41 / brain-growth 4.1: trusted task table declarations, never capability SQL."""
from sqlalchemy import BigInteger, Boolean, Column, ForeignKeyConstraint, Integer, MetaData, PrimaryKeyConstraint, Table, Text, UniqueConstraint, CheckConstraint
from sqlalchemy.dialects.postgresql import JSONB

from agentogami.kernel.state.namespaces import StoreTable


metadata = MetaData()


def common():
    return [Column("client_id", Text, nullable=False), Column("tenant_id", Text, nullable=False),
            Column("revision", Integer, nullable=False)]


tasks = Table("tasks", metadata, *common(),
    Column("task_id", Text, nullable=False), Column("owner_subject_id", Text, nullable=False),
    Column("principal", JSONB, nullable=False), Column("members", JSONB, nullable=False),
    Column("repository", Text), Column("base_revision", Text),
    Column("objective", Text, nullable=False), Column("source_message", JSONB, nullable=False),
    Column("constraints", JSONB, nullable=False), Column("done_criteria", JSONB, nullable=False),
    Column("state", Text, nullable=False), Column("waiting_reason", Text),
    Column("scope_snapshot", JSONB, nullable=False), Column("spend_limit", BigInteger, nullable=False),
    Column("max_runs", Integer, nullable=False), Column("auto_resume", Boolean, nullable=False),
    Column("auto_resume_operation", Text),
    Column("execution_scope_operation", Text),
    Column("resume_cap", Integer, nullable=False), Column("task_session_id", Text, nullable=False),
    Column("creation_key", Text, nullable=False), Column("fingerprint", Text, nullable=False),
    PrimaryKeyConstraint("client_id", "tenant_id", "task_id", name="pk_tasks"),
    UniqueConstraint("client_id", "tenant_id", "creation_key", name="uq_tasks_creation_key"),
    UniqueConstraint("client_id", "tenant_id", "task_session_id", name="uq_tasks_session"),
    CheckConstraint("spend_limit >= 0 AND max_runs >= 1 AND resume_cap >= 0 AND revision >= 0", name="ck_tasks_limits"),
    schema="cap_tasks")
todos = Table("todos", metadata, *common(), Column("task_id", Text, nullable=False),
    Column("items", JSONB, nullable=False),
    PrimaryKeyConstraint("client_id", "tenant_id", "task_id", name="pk_task_todos"),
    ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
        ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_todos_task"),
    schema="cap_tasks")
links = Table("links", metadata, *common(), Column("link_id", Text, nullable=False),
    Column("task_id", Text, nullable=False), Column("kind", Text, nullable=False), Column("target", Text, nullable=False),
    PrimaryKeyConstraint("client_id", "tenant_id", "link_id", name="pk_task_links"),
    UniqueConstraint("client_id", "tenant_id", "task_id", "kind", "target", name="uq_task_link_target"),
    ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
        ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_links_task"),
    schema="cap_tasks")

# 04.45: one complete current index, with immutable per-save file history. Exact
# key retrieval never mistakes the bounded store.list page for a full manifest.
workspaces = Table("workspaces",metadata,*common(),Column("task_id",Text,nullable=False),
    Column("files_revision",Integer,nullable=False),Column("manifest",JSONB,nullable=False),
    PrimaryKeyConstraint("client_id","tenant_id","task_id",name="pk_task_workspaces"),
    ForeignKeyConstraint(["client_id","tenant_id","task_id"],
        ["cap_tasks.tasks.client_id","cap_tasks.tasks.tenant_id","cap_tasks.tasks.task_id"],name="fk_workspaces_task"),
    CheckConstraint("revision >= 0 AND files_revision >= 1",name="ck_workspaces_revision"),schema="cap_tasks")
files = Table("files",metadata,*common(),Column("task_id",Text,nullable=False),
    Column("file_id",Text,nullable=False),Column("path",Text,nullable=False),Column("blob_name",Text,nullable=False),
    Column("sha256",Text,nullable=False),Column("size",BigInteger,nullable=False),
    Column("files_revision",Integer,nullable=False),Column("deleted",Boolean,nullable=False),
    Column("write_key",Text,nullable=False),Column("write_fingerprint",Text,nullable=False),Column("receipt",JSONB,nullable=False),
    PrimaryKeyConstraint("client_id","tenant_id","file_id",name="pk_task_files"),
    UniqueConstraint("client_id","tenant_id","task_id","write_key","path",name="uq_task_file_write"),
    ForeignKeyConstraint(["client_id","tenant_id","task_id"],
        ["cap_tasks.tasks.client_id","cap_tasks.tasks.tenant_id","cap_tasks.tasks.task_id"],name="fk_files_task"),
    CheckConstraint("revision >= 0 AND files_revision >= 1 AND size >= 0",name="ck_files_revision_size"),schema="cap_tasks")

# 04.43: one immutable, directly addressed outcome per domain key. Keeping
# receipts separate from mutable state preserves evidence after later edits.
mutation_receipts = Table("mutation_receipts", metadata, *common(),
    Column("receipt_id", Text, nullable=False), Column("task_id", Text, nullable=False),
    Column("tool", Text, nullable=False), Column("mutation_key", Text, nullable=False),
    Column("fingerprint", Text, nullable=False), Column("base_revision", Integer, nullable=False),
    Column("result", JSONB, nullable=False),
    PrimaryKeyConstraint("client_id", "tenant_id", "receipt_id", name="pk_task_mutation_receipts"),
    UniqueConstraint("client_id", "tenant_id", "task_id", "tool", "mutation_key", name="uq_task_mutation_key"),
    ForeignKeyConstraint(["client_id", "tenant_id", "task_id"],
        ["cap_tasks.tasks.client_id", "cap_tasks.tasks.tenant_id", "cap_tasks.tasks.task_id"], name="fk_mutation_receipts_task"),
    CheckConstraint("revision >= 0 AND base_revision >= 0", name="ck_mutation_receipts_revision"), schema="cap_tasks")


def task_tables():
    return {"tasks": StoreTable(tasks, "task_id", owner="owner_subject_id", members="members",
                immutable=("principal", "objective", "source_message", "task_session_id", "creation_key", "fingerprint")),
            "todos": StoreTable(todos, "task_id", root="tasks", root_key="task_id"),
            "links": StoreTable(links, "link_id", root="tasks", root_key="task_id", immutable=("kind", "target")),
            "workspaces": StoreTable(workspaces,"task_id",root="tasks",root_key="task_id"),
            "files": StoreTable(files,"file_id",root="tasks",root_key="task_id",
                immutable=("path","blob_name","sha256","size","files_revision","deleted","write_key","write_fingerprint","receipt")),
            "mutation_receipts": StoreTable(mutation_receipts, "receipt_id", root="tasks", root_key="task_id",
                immutable=("tool", "mutation_key", "fingerprint", "base_revision", "result"))}
