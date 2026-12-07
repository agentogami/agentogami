"""item 10 S6.3: the exec custodian's deletion port (S6.1/S6.2 pattern).

Exec writes `cap_exec.journal` (one row per sandbox execution: the container name, the request, the result with
its scratch offers), `cap_exec.rpc` (code-bridge requests) and `cap_exec.pr_phases` (pre-send PR journal). The
workspace's rows are found the way every custodian finds them (S6.1 C2): the runs are the immutable 0027 origin
or, once the runtime purge removed them, the `erased_runs` receipts (`kernel/policy/erasure.py:workspace_runs`);
journal and rpc rows by `run_id`, pr_phases by the `op_id` of those runs' operations.

A terminal execution journal does not prove that Docker resources were removed, so this custodian
refuses unless the physical resources are VERIFIED absent: for every journal row the execution container
`agentogami-exec-<32 hex>`, its egress-broker container and its broker volume (`<name>-egress`, both), and the
staging root (`TemporaryDirectory(prefix="agentogami-exec-")`, one per invocation, removed by the invocation and
not attributable to a workspace afterwards: any remainder refuses). The check is an injected probe, so the
host's composition decides how Docker is reached; an unavailable or ambiguous answer refuses (only Docker's
explicit "No such ..." is absence). Nothing here removes a container, a volume or a directory: the owner of a
live execution finishes it, a leftover is an operator's cleanup.

Three private steps for one workspace, called by the retirement coordinator (S8), never by a route:

1. `exec_census(uow, workspace, probe)`: plain scoped reads under the retirement barrier, then the probe. It
   refuses busy work (a journal row still `begun`, an rpc request `started`, a PR phase `begun`: outcome
   unknown, never replayed) and any resource present or unverifiable. It returns one `operation` member per
   operation with exec rows and the scratch-offer blob names only the journal owns (04.53: "the sole durable
   owner is the execution receipt"); a name an artifact row, write intent or task file holds is that
   custodian's and is never frozen again (unique across custodians, S6.2 F6).
2. `check_exec_manifest(uow, census, probe)`: in the canonical binding-owned retirement transaction, after
   `publish_retirement` and before its COMMIT: the census again must equal the given one and the frozen
   members and names. Writes nothing.
3. `purge_exec_rows(uow, workspace, probe)`: only after that COMMIT, and BEFORE dispatch's purge (
   amending dispatch is the last operation-keyed purge; policy, tasks, triggers and exec go before it,
   runtime anywhere). `pr_phases` are found through the workspace's `operations` rows; once dispatch removed
   them the census is empty and the purge would delete nothing, silently leaving the phases (their request
   bodies) behind, so dispatch's purge refuses while any `pr_phases` row still names one of its operations.
   The probe again (a container may have
   appeared since), every row a frozen member, every name frozen; then it deletes journal, rpc and pr_phases
   rows and verifies absence. A replay deletes nothing more. Physical bytes are S9's.

Pattern from hermes-agent@0a374d16 hermes_cli/profiles.py:delete_profile (L1779-1869: stop writers, settle the
durable identity, then remove) and agentogami adapters/execution.py:_inspect_execution / egress.py:recover
(identity by explicit inspection), with changes: absence is verified, never inferred from a failed command.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Protocol

from sqlalchemy import delete, false, func, select

from agentogami.capabilities.exec.journal import journal
from agentogami.capabilities.exec.rpc import rpc
from agentogami.contracts import ExecResult, GuardViolation
from agentogami.hosts.pr_phases import phases as pr_phases
from agentogami.hosts.task_schema import files as task_files
from agentogami.kernel.policy.erasure import (
    CustodyRefused, erasure_scope, erasure_workspace, refuse_inside_retirement, retired_lifecycle, workspace_runs,
)
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

MAX_MEMBERS = 10_000
MAX_BLOBS = 20_000
_CONTAINER = re.compile(r"agentogami-exec-[0-9a-f]{32}")
_IDENTITY_DOMAIN = b"agentogami/erasure/exec/operation/v1\x00"
_PROVENANCE_DOMAIN = b"agentogami/erasure/exec/operation-provenance/v1\x00"


class ExecResourceProbe(Protocol):
    """How the host reaches the physical execution resources. Both methods are blocking and may raise: a raise
    is "cannot verify" and refuses."""

    def present(self, resources: tuple[tuple[str, str], ...]) -> frozenset[tuple[str, str]]:
        """The `(kind, name)` pairs (`container` or `volume`) that exist; absence only on an explicit answer."""

    def staging_clear(self) -> bool:
        """True only when no execution staging directory remains anywhere under the staging root."""


class DockerExecProbe:
    """The Docker CLI probe. Only Docker's explicit "No such container/volume/object" is absence.

    The environment is the minimal one `adapters/execution.py:_process_env` passes (no credentials, no Docker
    overrides); names are validated before they reach an argument list."""

    _ABSENT = {"container": (b"No such container", b"No such object"), "volume": (b"No such volume",)}

    def __init__(self, staging_root, *, docker: str = "docker", run=subprocess.run) -> None:
        self._root, self._docker, self._run = Path(staging_root), docker, run

    def present(self, resources):
        found = set()
        for kind, name in resources:
            if kind not in self._ABSENT or not re.fullmatch(r"agentogami-exec-[0-9a-f]{32}(?:-egress)?", name):
                raise GuardViolation("exec resource identity is invalid")
            command = ([self._docker, "inspect", "--type", "container", name] if kind == "container"
                       else [self._docker, "volume", "inspect", name])
            done = self._run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                             timeout=10, env={key: value for key, value in os.environ.items()
                                              if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP"}})
            if done.returncode == 0:
                found.add((kind, name))
            elif not any(text in done.stderr for text in self._ABSENT[kind]):
                raise RuntimeError("exec resource state cannot be verified")
        return frozenset(found)

    def staging_clear(self) -> bool:
        if not self._root.is_dir():
            raise RuntimeError("exec staging root is unavailable")
        return not any(entry.name.startswith("agentogami-exec-") for entry in self._root.iterdir())


class NoExecProbe:
    """A deployment with no execution sandbox: no container, broker or volume can exist, and no staging root does.

    A row that names a resource still cannot be verified absent (the probe raises, which refuses), so a deployment that
    once ran a sandbox and lost its configuration is refused rather than reported complete."""

    def present(self, resources):
        if resources:
            raise RuntimeError("exec resource state cannot be verified")
        return frozenset()

    def staging_clear(self) -> bool:
        return True


def _sha(domain: bytes, parts: list) -> str:
    return hashlib.sha256(domain + json.dumps(parts, ensure_ascii=True, separators=(",", ":")).encode("ascii")).hexdigest()


def _in(column, values):
    return column.in_(sorted(values)) if values else false()


@dataclass(frozen=True)
class ExecCensus:
    workspace: object
    op_ids: tuple[str, ...]
    members: tuple[dict, ...]
    blobs: tuple[str, ...]
    counts: dict = field(default_factory=dict, compare=False)

    @property
    def complete(self) -> bool:
        """Exec keeps nothing back: every row is the workspace's, or the census refused."""
        return True


@dataclass(frozen=True)
class ExecPurge:
    """Rows deleted by this call (zero on a replay); absence is verified before it returns."""

    journal: int
    rpc: int
    pr_phases: int


@dataclass
class _Rows:
    journal: dict  # op_id -> row
    rpc: list
    phases: list
    busy: set
    names: set
    resources: tuple

    def op_ids(self) -> set[str]:
        return set(self.journal) | {row["parent_op_id"] for row in self.rpc} | {row["op_id"] for row in self.phases}

    def members(self, scope) -> set[tuple[str, str, str]]:
        found = set()
        for op_id in self.op_ids():
            row = self.journal.get(op_id)
            found.add(("operation", _sha(_IDENTITY_DOMAIN, [scope.client_id, scope.tenant_id, op_id]),
                       _sha(_PROVENANCE_DOMAIN, [op_id, None if row is None else row["fingerprint"],
                                                  None if row is None else row["container_name"],
                                                  sum(1 for r in self.rpc if r["parent_op_id"] == op_id),
                                                  sum(1 for r in self.phases if r["op_id"] == op_id)])))
        return found


async def _exec_rows(uow, scope, workspace) -> _Rows:
    run_ids, _, _ = await workspace_runs(uow, scope, workspace)
    ops = tables.operations
    op_ids = set((await uow.session.execute(select(ops.c.op_id).where(
        *in_scope(ops, scope), _in(ops.c.run_id, run_ids)))).scalars()) if run_ids else set()
    rows = _Rows({}, [], [], set(), set(), ())
    for row in (await uow.session.execute(select(journal).where(
            *in_scope(journal, scope), _in(journal.c.run_id, run_ids)))).mappings():
        rows.journal[row["op_id"]] = dict(row)
        if row["state"] == "begun" or row["result"] is None:
            rows.busy.add(row["op_id"])  # outcome unknown: never replayed, never erased
        elif not _CONTAINER.fullmatch(row["container_name"] or ""):
            raise GuardViolation("exec journal container identity is invalid")
        if row["result"] is not None:
            rows.names.update(file.ref.name for file in ExecResult.model_validate(row["result"]).scratch_files)
    for row in (await uow.session.execute(select(rpc.c.run_id, rpc.c.parent_op_id, rpc.c.tool_call_id, rpc.c.state,
            rpc.c.sequence).where(*in_scope(rpc, scope), _in(rpc.c.run_id, run_ids)))).mappings():
        rows.rpc.append(dict(row))
        if row["state"] == "started":
            rows.busy.add(row["parent_op_id"])
    for row in (await uow.session.execute(select(pr_phases.c.op_id, pr_phases.c.step, pr_phases.c.state).where(
            *in_scope(pr_phases, scope), _in(pr_phases.c.op_id, op_ids)))).mappings():
        rows.phases.append(dict(row))
        if row["state"] == "begun":
            rows.busy.add(row["op_id"])
    resources = set()
    for row in rows.journal.values():
        name = row["container_name"]
        resources.update((("container", name), ("container", name + "-egress"), ("volume", name + "-egress")))
    rows.resources = tuple(sorted(resources))
    if rows.names:
        # A name an artifact row, write intent or task file holds is that custodian's, never frozen here twice.
        art, intents = tables.artifacts, tables.artifact_write_intents
        names = sorted(rows.names)
        held = set((await uow.session.execute(select(art.c.name).where(
            art.c.client_id == scope.client_id, art.c.name.in_(names)))).scalars())
        for row in (await uow.session.execute(select(intents.c.blob_name, intents.c.temporary_name).where(
                intents.c.client_id == scope.client_id, intents.c.blob_name.in_(names)
                | intents.c.temporary_name.in_(names)))).all():
            held.update((row.blob_name, row.temporary_name))
        held.update((await uow.session.execute(select(task_files.c.blob_name).where(
            task_files.c.client_id == scope.client_id, task_files.c.blob_name.in_(names)))).scalars())
        rows.names -= held
    return rows


async def _verify_absent(rows: _Rows, probe: ExecResourceProbe) -> None:
    """Refuse unless every owned resource and the staging root are verified absent."""
    try:
        present, clear = await asyncio.to_thread(lambda: (probe.present(rows.resources), probe.staging_clear()))
    except GuardViolation:
        raise
    except Exception:
        raise GuardViolation("exec resources cannot be verified absent") from None
    if present:
        raise GuardViolation("an exec container, broker or volume of this workspace still exists")
    if not clear:
        raise GuardViolation("exec staging is not empty")


async def exec_census(uow, workspace, probe: ExecResourceProbe) -> ExecCensus:
    """Plain scoped reads, then the probe. Raises `CustodyRefused` / `GuardViolation` (nothing written)."""
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    rows = await _exec_rows(uow, scope, workspace)
    if rows.busy:
        raise CustodyRefused("exec", busy=sorted(rows.busy))
    await _verify_absent(rows, probe)
    members = rows.members(scope)
    if len(members) > MAX_MEMBERS or len(rows.names) > MAX_BLOBS:
        raise GuardViolation("workspace exec rows exceed the manifest bound")
    counts = {"journal": len(rows.journal), "rpc": len(rows.rpc), "pr_phases": len(rows.phases)}
    return ExecCensus(
        workspace=workspace, op_ids=tuple(sorted(rows.op_ids())),
        members=tuple({"custodian": "exec", "kind": kind, "identity_digest": identity, "provenance_digest": provenance}
                      for kind, identity, provenance in sorted(members, key=lambda item: item[1])),
        blobs=tuple(sorted(rows.names)), counts=counts)


def _frozen(row) -> tuple[set[tuple[str, str, str]], set[str]]:
    document = row["manifest"] or {}
    members = {(member["kind"], member["identity_digest"], member["provenance_digest"])
               for member in document.get("members", ()) if member.get("custodian") == "exec"}
    blobs = {blob["name"] for blob in document.get("blobs", ()) if blob.get("custodian") == "exec"}
    return members, blobs


async def check_exec_manifest(uow, census: ExecCensus, probe: ExecResourceProbe) -> None:
    """In the retirement transaction, after `publish_retirement` and before its COMMIT. Writes nothing."""
    permit = getattr(uow, "_workspace_retirement_permit", None)
    if (not isinstance(census, ExecCensus) or permit is None or permit.uow is not uow
            or uow.session.get_transaction() is not permit.transaction or permit.workspace != census.workspace):
        raise GuardViolation("workspace retirement permit is unavailable")
    workspace = erasure_workspace(census.workspace)
    row = await retired_lifecycle(uow, workspace, ("retiring",))
    again = await exec_census(uow, workspace, probe)
    members, blobs = _frozen(row)
    if again != census or {(m["kind"], m["identity_digest"], m["provenance_digest"]) for m in census.members} != members:
        raise GuardViolation("exec erasure census differs from the frozen manifest")
    if set(census.blobs) != blobs:
        raise GuardViolation("exec erasure blob names differ from the frozen manifest")


async def purge_exec_rows(uow, workspace, probe: ExecResourceProbe) -> ExecPurge:
    """After the retirement COMMIT: verify absence again, then delete the workspace's exec rows."""
    refuse_inside_retirement(uow)
    workspace = erasure_workspace(workspace)
    scope = erasure_scope(uow, workspace)
    row = await retired_lifecycle(uow, workspace)
    rows = await _exec_rows(uow, scope, workspace)
    if rows.busy:
        raise GuardViolation("workspace exec rows changed after the retirement")
    members, blobs = _frozen(row)
    if not rows.members(scope) <= members:
        raise GuardViolation("workspace exec rows differ from the frozen manifest")
    if not rows.names <= blobs:
        raise GuardViolation("a stored name is not frozen in the retirement manifest")
    await _verify_absent(rows, probe)
    counts = dict.fromkeys(("journal", "rpc", "pr_phases"), 0)
    run_ids, _, _ = await workspace_runs(uow, scope, workspace)
    if rows.journal:
        counts["journal"] = (await uow.session.execute(delete(journal).where(
            *in_scope(journal, scope), _in(journal.c.run_id, run_ids),
            journal.c.op_id.in_(sorted(rows.journal))))).rowcount
    if rows.rpc:
        counts["rpc"] = (await uow.session.execute(delete(rpc).where(
            *in_scope(rpc, scope), _in(rpc.c.run_id, run_ids)))).rowcount
    if rows.phases:
        counts["pr_phases"] = (await uow.session.execute(delete(pr_phases).where(
            *in_scope(pr_phases, scope), pr_phases.c.op_id.in_(sorted({r["op_id"] for r in rows.phases}))))).rowcount
    left = await _exec_rows(uow, scope, workspace)
    if left.journal or left.rpc or left.phases:
        raise GuardViolation("workspace exec erasure left rows")
    return ExecPurge(**counts)


__all__ = ["DockerExecProbe", "NoExecProbe", "ExecCensus", "ExecPurge", "ExecResourceProbe", "check_exec_manifest",
           "exec_census", "purge_exec_rows"]
