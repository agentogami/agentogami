"""The brain's first durable write destination (spec 03 §4.4, /076/091).

The client supplies one authenticated tenant/workspace-bound destination through
ToolContext.deps. No model argument selects a tenant or constructs a host.
The retained legacy confirmation's compiler (ext/brain/hosted_spec), WorkspaceStore and an injected host remain the
build pipeline; status replacement is its sole desired-state commit point.
"""
from __future__ import annotations

import hashlib
import json
import re
from typing import Annotated
from types import MappingProxyType

from pydantic import BaseModel, ConfigDict, Field
from pydantic.json_schema import SkipJsonSchema

from agentogami.api import (
    AuthorizedAction, LookupAbsent, LookupFound, LookupIndeterminate, ToolOutcome, SpecRef,
)
from brain.buildspec import BuildSpecError, spec_diff
from brain.ext.workspace import PreparationRefused, WorkspaceError, WorkspaceStore


class BuildArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    # Optional. The brain's workspace is the run's bound one, so it is never asked for; one that is given must be that
    # workspace (`BrainBuildDestination.bound_workspace` refuses another by name). left out of the schema the model reads
    # as well ('s quality tools: capabilities/quality/workspace_arg.py), so the brain no longer copies it into every build.
    workspace_id: SkipJsonSchema[str | None] = Field(default=None, pattern=r"^ws_[0-9a-f]{12}$")
    spec_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    retire_tests: tuple[Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")], ...] = Field(default=(), strict=False, description=(
        "Ids of test questions written from the client's words (read_agent_quality lists them) that this design makes wrong, because "
        "the client changed their mind. The build card lists each with those words, and approving it retires them."))


class BuildReceipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: int = Field(ge=1)
    agent_id: str = Field(min_length=1)
    spec_hash: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")
    spec_ref: SpecRef | None = None
    # review HIGH-2: the immutable build manifest this receipt committed (design/spec-provenance/k-*.json)
    manifest_sha256: str | None = Field(default=None, pattern=r"^sha256:[0-9a-f]{64}$")


class BrainBuildDestination:
    async def execute_async(self, action):
        """Retained legacy destinations keep their blocking implementation."""
        import asyncio
        return await asyncio.to_thread(self.execute, action)

    def __init__(self, store: WorkspaceStore, host, *, tenant_id: str, workspace_id: str,
                 on_usage=None, principal=None, budget_ceiling=None):
        if not re.fullmatch(r"ws_[0-9a-f]{12}", workspace_id):
            raise WorkspaceError("invalid workspace id")
        self.store, self.host = store, host
        self.tenant_id, self.workspace_id = tenant_id, workspace_id
        if principal is not None and principal.tenant_id != tenant_id:
            raise WorkspaceError("workspace principal tenant changed")
        if principal is not None and budget_ceiling is None:
            raise WorkspaceError("authenticated build needs the trusted budget ceiling")
        self.budget_ceiling = budget_ceiling
        # Actual product workspaces use a hashed filesystem owner plus this
        # exact binding. Direct 03.24 fixtures retain their tenant-only layout;
        # the actual host always supplies the strict authenticated principal.
        self._principal_binding = (None if principal is None else MappingProxyType({
            name: getattr(principal, name) for name in ("client_id", "tenant_id", "subject_id")}))
        self.on_usage = on_usage
        self._status(workspace_id)

    def bound_workspace(self, given):
        """The workspace a build names: this run's bound one. A model never chooses another: a different id is refused by name."""
        if given is not None and given != self.workspace_id:
            raise PreparationRefused("workspace_id is not this session's workspace: leave it out, brain.build_agent builds the "
                                     "workspace this session is bound to")
        return self.workspace_id

    def _status(self, workspace_id):
        if workspace_id != self.workspace_id:
            raise WorkspaceError("unknown workspace")
        self.store._trusted_archive_workspace(workspace_id)
        status = self.store.status(workspace_id)
        if (status.get("principal") != self._principal_binding if self._principal_binding is not None
                else status.get("user_id") != self.tenant_id):
            raise WorkspaceError("unknown workspace")
        if not isinstance(status.get("build_keys", {}), dict):
            raise WorkspaceError("unreadable build receipts")
        for receipt in status.get("build_keys", {}).values():
            BuildReceipt.model_validate(receipt)
        return status

    def preconditions(self, workspace_id, spec_hash=None, retire_tests=()):
        if retire_tests:
            raise PreparationRefused("this workspace has no test questions a build can retire: leave retire_tests out")
        with self.store.writer(self.workspace_id):
            status = self._status(workspace_id)
            return {"expected_spec_version": status.get("spec_current"),
                    "expected_agent_id": status.get("client_agent_id")}

    def lookup(self, key):
        try:
            with self.store.writer(self.workspace_id):
                status = self._status(self.workspace_id)
                receipt = status.get("build_keys", {}).get(key)
                if receipt is not None:
                    return LookupFound(receipt=receipt)
                # 's explicit destination protocol: a late original MUST
                # check this same key under this same lock before its CAS.
                # Cancellation does not claim the thread stopped. An absent
                # result only permits a same-key resend through dispatch's
                # current fence/cancel/deadline/policy checks.
                return LookupAbsent()
        except Exception:
            return LookupIndeterminate(reason="workspace status unavailable")

    def describe(self, args, preconditions):
        from brain.hosted_spec import _compile_workspace_proposal
        with self.store.writer(self.workspace_id):
            self._status(self.bound_workspace(args.workspace_id))
            content = self.store.read_file(self.workspace_id, "design/proposed-spec.json")
            if "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest() != args.spec_hash:
                raise WorkspaceError("approved proposal hash changed")
            try:
                _, resolved = _compile_workspace_proposal(self.store, self.workspace_id, content, hosted=True,
                                                          kernel_budget_ceiling=self.budget_ceiling)
            except BuildSpecError as error:
                # Preparation refuses before an operation/approval exists.
                # Preserve the destination's named audit while dispatch keeps
                # its sanitized generic refusal for the model.
                self.store.record_event(self.workspace_id, "compile_failed", {"error": str(error)})
                raise
            version = preconditions["expected_spec_version"]
            prior = {} if version is None else self.store.spec_version(self.workspace_id, version)
            return json.dumps({"workspace_id": self.workspace_id, "spec_hash": args.spec_hash,
                               **dict(preconditions), "diff": spec_diff(prior, resolved)}, sort_keys=True)

    def _recover_archives(self):
        ws, wid = self.store, self.workspace_id
        recovery = ws.recover_agent_archives(wid)
        descriptors, faults = ws.list_agent_archives()
        relevant = [d for d in descriptors if d.get("workspace_id") == wid]
        if recovery.get("pending") or recovery.get("faults") or any(f.get("workspace_id") == wid for f in faults):
            raise WorkspaceError("retired-agent archive recovery is incomplete")
        for item in relevant:
            if sum(d.get("agent_id") == item["agent_id"] for d in descriptors) != 1:
                raise WorkspaceError("retired-agent identity is ambiguous")
            self.host.register_archive(ws, item)

    def _stage_archive(self, old_agent, old_version, agent_id, version):
        if old_agent is None:
            return None
        from brain.hosted_spec import _empty_usage
        ws, host, wid = self.store, self.host, self.workspace_id
        resolved = ws.spec_version(wid, old_version)
        if host.is_resident(old_agent):
            transcript, usage = host.transcript(old_agent), host.usage(old_agent)
            durable = host.usage_is_durable(old_agent)
        else:
            # The retained legacy host reads its own cold transcript; the destination imports no server or persistence.
            transcript = host.strict_transcript(ws, wid, resolved)
            totals = ws.usage_totals(account_id=self._status(wid)["user_id"], workspace_id=wid)
            usage = _empty_usage()
            for row in totals.get("by_agent", []):
                if row.get("agent_id") == old_agent:
                    for field in usage:
                        usage[field] += row["usage"].get(field, 0)
            durable = True
        return ws.prepare_agent_archive(wid, agent_id=old_agent, successor_agent_id=agent_id,
            successor_spec_version=version, resolved=resolved, transcript=transcript,
            usage=usage, usage_durable=durable, reason="superseded by confirmed re-resolve")

    def _kb_factory(self, agent_id):
        from brain.intake import WorkspaceKB
        def on_cite(source_id, source):
            self.store.hub.publish(f"agent:{agent_id}", "citation", self.workspace_id,
                                   {"source_id": source_id, "source": source})
        return WorkspaceKB(self.store, self.workspace_id), on_cite

    def _rehydrate_current(self, status):
        """Repair the committed projection without manufacturing a new build."""
        from brain.hosted_spec import _workspace_bound_spec, _workspace_memory_path
        wid, agent_id = self.workspace_id, status.get("client_agent_id")
        if agent_id is None or self.host.is_resident(agent_id):
            return
        resolved = _workspace_bound_spec(self.store, wid, self.store.current_spec(wid), hosted=True,
                                         kernel_budget_ceiling=self.budget_ceiling)
        self.host.rehydrate(agent_id, resolved, retriever_factory=self._kb_factory,
            memory_path=_workspace_memory_path(self.store, wid), on_usage=self.on_usage,
            account_id=status["user_id"], workspace_id=wid, restore_history=True)
        self._recover_archives()

    def execute(self, action: AuthorizedAction) -> ToolOutcome:
        """Blocking destination work; the native binding runs this in a thread."""
        ws, wid, host = self.store, self.workspace_id, self.host
        prepared_id = reservation = archive_token = None
        committed = False
        binding_attempted = False
        try:
            args = BuildArgs.model_validate(dict(action.prepared.args))
            if (action.prepared.tool, action.prepared.tool_version, action.prepared.resource_key) != (
                    "brain.build_agent", "1", f"brain:workspace:{wid}"):
                raise WorkspaceError("build action does not name this destination")
            if action.approval_id is None and action.grant_id is None:
                return ToolOutcome.no_effect_failure(model_result="build requires a consumed human approval or grant")
            with ws.build_lock(wid):
                with ws.writer(wid):
                    status = self._status(self.bound_workspace(args.workspace_id))
                    receipt = status.get("build_keys", {}).get(action.idempotency_key)
                    if receipt is not None:
                        if (receipt["version"], receipt["agent_id"]) == (status.get("spec_current"), status.get("client_agent_id")):
                            self._rehydrate_current(status)
                        return ToolOutcome.success(receipt=receipt, model_result=receipt)
                    expected = dict(action.prepared.preconditions)
                    if status.get("spec_ref") is not None:
                        return ToolOutcome.no_effect_failure(model_result="kernel workspace requires kernel build destination")
                    old_version, old_agent = expected["expected_spec_version"], expected["expected_agent_id"]
                    if (status.get("spec_current"), status.get("client_agent_id")) != (old_version, old_agent):
                        return ToolOutcome.no_effect_failure(model_result="workspace binding changed; prepare again")
                    # An unresolved predecessor archive fences this switch before
                    # confirmation, version writes or quiescing the live agent.
                    # Already committed receipts above keep repair semantics.
                    self._recover_archives()
                content = ws.read_file(wid, "design/proposed-spec.json")
                if "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest() != args.spec_hash:
                    return ToolOutcome.no_effect_failure(model_result="approved proposal hash changed")
                from brain.hosted_spec import _compile_workspace_proposal, _workspace_memory_path
                try:
                    _, resolved = _compile_workspace_proposal(ws, wid, content, hosted=True,
                                                              kernel_budget_ceiling=self.budget_ceiling)
                except BuildSpecError as error:
                    ws.record_event(wid, "compile_failed", {"error": str(error)})
                    return ToolOutcome.no_effect_failure(model_result=str(error))
                current = status.get("built_specs", {}).get(args.spec_hash)
                if current and current.get("spec_version") == status.get("spec_current") \
                        and current.get("agent_id") == status.get("client_agent_id"):
                    self._rehydrate_current(status)
                    return ToolOutcome.no_effect_failure(model_result="spec is already current")
                reservation = host.quiesce_for_supersession(old_agent,
                    reason="superseded by confirmed re-resolve", workspace_id=wid)
                prepared_id, _ = host.prepare(resolved, retriever_factory=self._kb_factory,
                    memory_path=_workspace_memory_path(ws, wid), on_usage=self.on_usage,
                    account_id=status["user_id"], workspace_id=wid, restore_history=True)
                ws.record_event(wid, "compile_passed", {"cards": resolved["enabled_cards"]})
                confirmation = ws.record_user_confirmation(wid, subject="spec", subject_ref=args.spec_hash,
                    decision="confirm", request_id=action.approval_id or action.prepared.op_id,
                    grant_id=action.grant_id)
                version = ws.write_spec_version(wid, resolved, spec_hash=args.spec_hash)
                if old_version is not None:
                    ws.write_spec_diff(wid, old_version, version,
                        spec_diff(ws.spec_version(wid, old_version), resolved,
                                  evidence={"driven_by": confirmation["event_id"]}))
                built = {"built": True, "agent_id": prepared_id, "spec_version": version}
                with ws.writer(wid):
                    status = self._status(wid)
                    receipt = status.get("build_keys", {}).get(action.idempotency_key)
                    if receipt is not None:
                        return ToolOutcome.success(receipt=receipt, model_result=receipt)
                    if (status.get("spec_current"), status.get("client_agent_id")) != (old_version, old_agent):
                        return ToolOutcome.no_effect_failure(model_result="workspace binding changed; prepare again")
                    archive_token = self._stage_archive(old_agent, old_version, prepared_id, version)
                    binding_attempted = True
                    result = ws.commit_agent_binding(wid, expected_version=old_version, expected_agent_id=old_agent,
                        version=version, agent_id=prepared_id, reason="build", spec_hash=args.spec_hash,
                        built=built, key=action.idempotency_key)
                    receipt = result["receipt"]
                    committed = True
                # Binding is desired state. All remaining steps are repairable
                # projections; no exception restores the old binding.
                try:
                    host.activate(prepared_id, supersession=reservation, retain_superseded=archive_token is not None)
                    if archive_token is not None:
                        descriptor = ws.commit_agent_archive(wid, archive_token)
                        host.register_archive(ws, descriptor)
                    ws.remember_result(wid, action.approval_id or action.prepared.op_id,
                                       {**confirmation, **built})
                except Exception:
                    pass  # _rehydrate_current and archive recovery repair this
                return ToolOutcome.success(receipt=receipt, model_result=receipt)
        except Exception:
            return ToolOutcome.uncertain(model_result="build outcome requires lookup")
        finally:
            if prepared_id is not None:
                host.discard_prepared(prepared_id)
            if not committed:
                # An acknowledgement may be lost AFTER status replacement.
                # Unknown or found leaves the predecessor quiescent; neither
                # may reopen it or erase the staged retirement.
                absent = not binding_attempted or isinstance(self.lookup(action.idempotency_key), LookupAbsent)
                if absent:
                    if archive_token is not None:
                        ws.abort_agent_archive(wid, archive_token)
                    if reservation is not None:
                        try:
                            with ws.writer(wid):
                                # A different process may have committed even
                                # when this attempt never entered its own CAS.
                                # Reopen only the still-current predecessor.
                                if self._status(wid).get("client_agent_id") == action.prepared.preconditions.get("expected_agent_id"):
                                    host.cancel_supersession(reservation)
                        except Exception:
                            pass  # unknown desired state keeps it quiescent
