"""RF-19 (review finding B3; the owner's words of 2026-11-14 amend (2) for this one scope): the designer's workbench.

Each agent workspace's designer conversations have one host-made task, the workbench, on the pattern of the self-test
task (hosts/self_test_task.py): its id is derived from the workspace and its owner, it is made by the host from trusted
state (hosts/workbench.py), and nothing the model sends names or shapes it. Its execution scope is fixed here, never
stored and never approved by a card: no egress host, no credential ref, no package index, the deployment's own sandbox
image, and an expiry that is the current run's deadline. Inside it `run_code`, `run_in_sandbox` and the task file tools
run with no card; a danger-pattern match, a host, a credential, a package or an installation is refused, never asked.
Everything else in is unchanged: another task's execution still needs its client-approved scope.

This module holds only pure values (no hosts import), so the capability, the host and the served host can share them
without loading a host module the served host does not need.

Benchmark: Hermes runs commands in an isolated backend without asking (hermes-agent@0a374d16 tools/approval.py, the
container backends skip approval; tools/terminal_tool.py runs in the environment it was given) and Codex's
`workspace-write` sandbox policy grants writes inside one folder with the network off (codex@a956835
codex-rs/protocol/src/protocol.rs SandboxPolicy::WorkspaceWrite, network_access false by default). Changes: the scope
is the platform's, fixed per workspace, and a dangerous command is refused instead of asked.
"""
from __future__ import annotations

from .adapter import TaskRefused, fingerprint, plain

ORIGIN = "workbench"
OBJECTIVE = "Workbench: the designer's own code and files (no network, no credentials, no package installs)"
# The brain's own working files (RF-22 reserved the name: clients/brain/src/brain/project_record.py WORK_DIR). Every file the
# model writes on the workbench goes under it; the outputs the host saves for each run stay under `.execution/`.
WORK_DIR = "work/"
EXECUTE_TOOLS = ("run_code", "run_in_sandbox")
FILE_TOOLS = ("ws_read", "ws_write", "ws_edit", "ws_list", "ws_grep", "ws_glob")
TOOLS = EXECUTE_TOOLS + FILE_TOOLS
# What code running on the workbench may call through `agentogami_tools.call` (hosts/run_code.py): the workbench's own file
# tools on the workbench itself, never another tool (web_fetch, a connector, the SQL kit) by proxy.
BRIDGE_TOOLS = FILE_TOOLS
# Review M1: what allowed a cardless EXECUTE, named in each workbench operation's digest-bound preconditions with the policy
# revision in force. The owner's words of 2026-11-14, confirmed on 2026-11-15, are see
# docs/use-cases/BRAIN-WORKBENCH-DESIGN.md §5.1.
GRANT_DECISION = " (amends ; RF-19 workbench)"
# The grant's stable machine key, beside the human label above: audit queries select on it, so renaming the label to its D-row
# later changes nothing they find (the grant is not compared after admission: hosts/task_execution._without_revision).
GRANT_KEY = "workbench"
# OBSERVED: opencode's 120 s bash timeout (docs/REFERENCE-PARAMETERS.md, the "tool-exec timeout" row's other value). A turn
# has 900 s of active time (agentogami/profiles/assist.yaml); longer work belongs in a client-approved task.
WALL_TIME_S = 120.0
# NET-NEW (docs/REFERENCE-PARAMETERS.md, review I3): the whole workbench folder, every current file including the outputs the host
# saves for each run under .execution/. It equals the code sandbox sidecar's `work_bytes` (hosts/sandbox_service.py
# DEFAULT_LIMITS): one value for "a working folder" across the platform.
FOLDER_BYTES = 256 * 1024 * 1024
# NET-NEW (docs/REFERENCE-PARAMETERS.md, review round 2 R4): the workbench's file list keeps the saved outputs of its newest 20
# runs; an older run's two .execution/ entries leave the list (their rows, blobs and receipts stay). A run saves at most
# SPILL_BYTES (5,000,000) for both streams, so outputs hold at most 100,000,000 bytes (95.4 MiB) of the 256 MiB, and run outputs
# alone can never fill the folder.
RETAINED_RUNS = 20


def workbench_task_id(client_id, tenant_id, subject_id, workspace_id):
    """The one workbench of `workspace_id` for its owner `subject_id`: the same id on every call."""
    return "task_" + fingerprint([client_id, tenant_id, ORIGIN, subject_id, workspace_id])


def is_workbench(task):
    """True only for a host-made workbench: its source names the workbench origin and a workspace, and its id is the one
    derived from that workspace and the task's owner, so a task the model made (create_task ids hash other inputs) never
    passes, whatever its source says."""
    source = task.get("source_message")
    if not isinstance(source, dict) or source.get("origin") != ORIGIN or not isinstance(source.get("workspace_id"), str):
        return False
    return task.get("task_id") == workbench_task_id(task.get("client_id"), task.get("tenant_id"),
                                                     task.get("owner_subject_id"), source["workspace_id"])


def in_work_dir(path):
    """True for a path under work/ (the workbench's own folder)."""
    return isinstance(path, str) and path.startswith(WORK_DIR) and len(path) > len(WORK_DIR)


# Review I1: the task tools that would change the workbench's life or links. The platform keeps it open with its fixed scope;
# the model stopping or pausing it (it cannot be resumed: no spend, a stop is final), revising its scope (a client card the
# workbench never reads), giving it todos or auto-resume, or linking another conversation to it is refused by name.
LIFECYCLE_TOOLS = ("set_task_state", "revise_task", "todo_write", "set_auto_resume", "attach_task")


def lifecycle_refusal(tool):
    return (f"{tool} refused: this is your workbench task. The platform keeps it open with its fixed scope and links it to "
            "this agent's design conversations itself, so it is never stopped, paused, revised, linked or given todos. Use "
            "run_code and the ws_ file tools on it; real work for the client is a task of its own (create_task).")


def refuse_lifecycle(task, tool):
    """Raise the named refusal when `task` (a row, frozen or plain) is a workbench and `tool` would change its life."""
    if tool in LIFECYCLE_TOOLS and is_workbench(plain(task)):
        raise TaskRefused(lifecycle_refusal(tool))


WORK_DIR_REFUSAL = ("On the workbench your files go under work/, for example work/check.py. The project record, the needs, "
                    "the design and the agent's own files are never written from the workbench: they have their own tools.")
