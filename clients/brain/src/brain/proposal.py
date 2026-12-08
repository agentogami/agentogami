"""Governed whole-file proposal (spec 03 row 03.26; clients/brain section 3).

Reuse tools.py:propose_spec's full JSON/hash/facts and draft_check's literal,
compiler, design and canonical conversation guards. WorkspaceStore supplies
the contained 2 MiB, cross-process atomic writer; Hermes@0a374d167
utils.py:atomic_write_text's fsync/replace precautions already live there.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from agentogami.api import NEVER, EffectClass, ToolOutcome, ToolSpec, render_json, tool
from brain.build import BrainBuildDestination
from brain.ext.workspace import MAX_AGENT_NAME_CHARS, WorkspaceError, validate_design_title

# The inherited act run deadline is 3,600 s (profiles/assist.yaml); receipt
# events actually survive for the whole workspace lifetime, with no pruning.
# This conservative advertised window covers an entire default run, not only
# the file overwrite: spec_proposed and its auxiliary notification dedupe too.
PROPOSAL_REPLAY_WINDOW_S = 3600.0


class ProposalArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    spec: str
    design_title: Annotated[str, StringConstraints(strict=True, max_length=MAX_AGENT_NAME_CHARS),
                            AfterValidator(validate_design_title)] | None = Field(default=None,
        description='Short plain-text design display title for Home, alongside spec JSON. '
                    'Display metadata only; never a compiler name, instruction or verified state. '
                    'The person can rename it and their name always wins.')


class BrainProposalDestination:
    def __init__(self, bound: BrainBuildDestination):
        self.bound = bound
        self.store, self.workspace_id = bound.store, bound.workspace_id

    def _check_binding(self, action):
        wid = self.workspace_id
        if (action.prepared.tool, action.prepared.tool_version, action.prepared.resource_key) != (
                "propose_spec", "1", f"brain:workspace:{wid}:proposal"):
            raise WorkspaceError("proposal destination binding changed")
        self.bound._status(wid)

    def recover(self, action):
        with self.store.writer(self.workspace_id):
            self._check_binding(action)
            try:
                content = json.dumps(json.loads(action.prepared.args["spec"]), indent=2)
            except (ValueError, TypeError, RecursionError):
                return None  # the ordinary draft validator records the refusal
            title = ProposalArgs.model_validate(dict(action.prepared.args)).design_title
            result = self.store._write_proposal(self.workspace_id, content, action.idempotency_key, design_title=title)
            if result is None:
                return None
            payload = json.loads(result)
            return ToolOutcome.success(receipt={"workspace_id": self.workspace_id,
                                                "spec_hash": payload["spec_hash"]}, model_result=result)

    def has_recovery(self, action):
        """Read evidence only; the original execute boundary still owns every resend."""
        with self.store.writer(self.workspace_id):
            self._check_binding(action)
            try:
                content = json.dumps(json.loads(action.prepared.args["spec"]), indent=2)
            except (ValueError, TypeError, RecursionError):
                return False
            digest = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
            title = ProposalArgs.model_validate(dict(action.prepared.args)).design_title
            if self.store._proposal_receipt(self.workspace_id, action.idempotency_key, digest, title) is not None:
                return True
            intent = self.store._proposal_intent(self.workspace_id)
            if intent is None or intent["key"] != action.idempotency_key:
                return False
            if intent["hash"] != digest or intent['facts'].get('design_title') != title:
                raise WorkspaceError("proposal key belongs to different content")
            return True

    def notes_for(self, action, messages) -> str:
        """The honesty notes for this design over this conversation (`proposal_notes`); read-only."""
        from brain.buildspec import resolve
        from brain import records
        from brain.proposal_notes import proposal_notes
        from brain.tools import _compiled_part
        from brain.ext.research import ResearchStore
        resolved = resolve(_compiled_part(json.loads(action.prepared.args["spec"])))
        return proposal_notes(resolved, records.brain_state(messages), ResearchStore(self.store.root / ".platform"))

    def execute(self, action, notes: str = ""):
        from brain.buildspec import resolve, resolved_defaults
        from brain.tools import _compiled_part, _check_research_citation
        from brain.ext.research import ResearchStore
        wid, store = self.workspace_id, self.store
        recovered = self.recover(action)
        if recovered is not None:
            return recovered
        # Validation in the call-bound adapter precedes every effect. Read the
        # complete canonical arguments, never a model-supplied caller/context.
        parsed = json.loads(action.prepared.args["spec"])
        resolved = resolve(_compiled_part(parsed))
        content = json.dumps(parsed, indent=2)
        digest = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        _, research_note, gap = _check_research_citation(ResearchStore(store.root / ".platform"), resolved)
        facts = {"enabled_cards": resolved["enabled_cards"], "auto_enabled": resolved["auto_enabled"],
                 "hash": digest, "research": resolved.get("research"), "provisional": bool(gap),
                 "gap": gap or None, "limits": resolved_defaults(resolved)}
        title = ProposalArgs.model_validate(dict(action.prepared.args)).design_title
        if title is not None:
            facts['design_title'] = title
        receipt = {"workspace_id": wid, "spec_hash": digest}
        with store.writer(wid):
            self._check_binding(action)
            result = store._write_proposal(wid, content, action.idempotency_key, facts=facts,
                result=json.dumps({**facts, **receipt, "note": research_note + notes}), design_title=title)
        return ToolOutcome.success(receipt=receipt, model_result=result)


def _destination(ctx):
    from brain.bound_services import _BoundBrain
    if isinstance(ctx.deps, _BoundBrain):
        return BrainProposalDestination(ctx.deps.build)
    if isinstance(ctx.deps, BrainProposalDestination):
        return ctx.deps
    if isinstance(ctx.deps, BrainBuildDestination):
        return BrainProposalDestination(ctx.deps)
    raise WorkspaceError("proposal destination is not bound by the authenticated host")


def _resource(args, ctx):
    destination = _destination(ctx)
    destination.bound._status(destination.workspace_id)
    return f"brain:workspace:{destination.workspace_id}:proposal"


async def _execute(action, ctx):
    """Propose a complete BuildSpec JSON object; the client must approve its build.

    spec: {"v": 1, "toggles": {}, "system_prompt": "...",
           "dials": {"max_cost_usd": 1.0}}. Fix every refusal before asking
    brain.build_agent to build the returned spec_hash in this workspace.
    """
    destination = _destination(ctx)
    if await asyncio.to_thread(destination.has_recovery, action):
        return await asyncio.to_thread(destination.execute, action)
    if not ctx._messages:
        # Scanner recovery has no authoritative call-time conversation. Never
        # turn missing accepted notes/research into an empty, permissive state.
        return ToolOutcome.uncertain(model_result="proposal history unavailable for recovery")
    from brain.draft_check import check_draft
    from brain.bound_services import _BoundBrain
    report = await asyncio.to_thread(check_draft, action.prepared.args["spec"], messages=ctx._messages,
        _notes=ctx.deps.notes if isinstance(ctx.deps, _BoundBrain) else None,
        _prepare=getattr(destination.bound, '_prepare_draft', None))
    if not report.ok:
        return ToolOutcome.no_effect_failure(model_result=render_json(report))
    if destination.bound.budget_ceiling is not None:
        from brain.buildspec import BuildSpecError
        from brain.hosted_spec import _kernel_hosted_budget
        try:
            _kernel_hosted_budget(json.loads(action.prepared.args["spec"]), destination.bound.budget_ceiling)
        except BuildSpecError as error:
            return ToolOutcome.no_effect_failure(model_result=str(error))
    notes = await asyncio.to_thread(destination.notes_for, action, ctx._messages)
    typed = getattr(destination.bound, "_typed", None)
    draft = await asyncio.to_thread(typed) if typed is not None else None
    # Say plainly which hash brain.build_agent will use. The host ignores a proposal's hash while a typed draft with a
    # purpose exists (the draft is the design), and builds the proposal otherwise.
    mine = "sha256:" + hashlib.sha256(json.dumps(json.loads(action.prepared.args["spec"]), indent=2).encode("utf-8")).hexdigest()
    if draft is not None:
        notes += (f" Build hash: brain.build_agent builds the typed draft, sha256:{draft.spec_hash} (the build_hash propose_agent_ops "
                  f"returned). This proposal, {mine}, is not built while that draft exists.")
    else:
        notes += f" Build hash: brain.build_agent builds this proposal, {mine}."
    return await asyncio.to_thread(destination.execute, action, notes=notes)


_execute._agentogami_platform_history_consumer = True


def _lost_response_setup(*, note=None):
    from brain.tests.proposal_setup import setup
    return setup(note=note)


propose_spec = tool(ToolSpec(
    name="propose_spec", version="1", input_model=ProposalArgs,
    scopes=("workspace.propose",), effect=EffectClass.WRITE_IDEMPOTENT, approval=NEVER,
    resolve_resource=_resource, idempotency_window_s=PROPOSAL_REPLAY_WINDOW_S,
))(_execute)

from agentogami.api import NativeToolLostResponseFixture

propose_spec = propose_spec.model_copy(update={"fixtures": (
    NativeToolLostResponseFixture(propose_spec.spec, _execute, _lost_response_setup),
)})


# The turn guards (ext/brain/guards.py) wrap the body; a proposal replaces the one before it, so a second applied one
# in the same turn is already done (G3). A refused proposal is not an apply and can be fixed and sent again.
from brain.guards import guarded  # noqa: E402

from brain.tool_text import describe  # noqa: E402  (Lane P: p11 rules live in the description)

propose_spec = describe(guarded(propose_spec, once=lambda action: "propose_spec",
                                replay=lambda action, ctx: _destination(ctx).has_recovery(action)))
