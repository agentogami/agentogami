"""05.74: the brain's conversation records and propose-time guards, driven through the native pure folds.

The legacy `make_brain_tools` factory held one closure per conversation. Its behaviour now lives in `ext/brain/records.py`
(`_transition`: one record; `BrainState`: the fold; `design_refusal`: the propose-time guards over that state), which the
native tools (`BrainNoteDestination`, the proposal destination and `check_spec`) all call. These helpers let a test speak
in the legacy tool vocabulary over those functions, with no legacy tool object."""
from __future__ import annotations

import dataclasses
import json

from agentogami.buildspec_schema import resolve
from brain import records
from brain.tools import _compiled_part


class Conversation:
    """One conversation's state. `record` returns the model-facing text: the ack JSON, or `REFUSED: ...`."""

    def __init__(self) -> None:
        self.state = records.BrainState()

    def record(self, name: str, args: dict) -> str:
        try:
            self.state, ack = records._transition(self.state, name, args)
        except records.RecordRefused as refused:
            text = str(refused)
            return text if text.startswith("REFUSED") else "REFUSED: " + text
        return json.dumps(ack)

    def open_topic(self, snapshot_id: str, topic: str) -> None:
        """What a complete `research_read topic:<id>` leaves in the state."""
        self._open(records.OpenedRecord(snapshot_id, "", topic))

    def open_recommendation(self, snapshot_id: str, recommendation_id: str, labels=()) -> None:
        """What a complete `research_read rec:<id>` leaves in the state."""
        self._open(records.OpenedRecord(snapshot_id, recommendation_id, recommendation_id.split(".")[0], tuple(labels)))

    def _open(self, record: records.OpenedRecord) -> None:
        self.state = dataclasses.replace(self.state, opened=(*self.state.opened, record))

    def read(self, handlers, ref: str, page: int | None = None):
        """A `research_read` through the native research body, folded the way `brain_state` folds a completed read pair.
        Returns the tool's result (`.output`, `.is_error`)."""
        from pydantic_ai.messages import ToolCallPart
        args = {"ref": ref} if page is None else {"ref": ref, "page": page}
        out = handlers["research_read"](**args)
        if not out.is_error:
            self.state = records._read(self.state, ToolCallPart("research_read", args, tool_call_id="read"),
                                       json.loads(out.output))
        return out

    def propose(self, spec_json: str, research) -> str:
        """The propose-time guard the native proposal and `check_spec` run: '' when the design may go forward."""
        resolved = resolve(_compiled_part(json.loads(spec_json)))
        return records.design_refusal(self.state, resolved, research)


class NoteSession:
    """The native note destination over a real workspace store: what the opt-in document tools write (`needs/user-needs.md`,
    `decision-log.md`). `call` returns the model-facing result text."""

    def __init__(self, store, tenant_id: str = "t1") -> None:
        from brain.build_destination import BrainBuildDestination
        from brain.document_tools import BrainNoteDestination
        self.store, self.workspace_id = store, store.create(tenant_id)
        self.destination = BrainNoteDestination(BrainBuildDestination(store, None, tenant_id=tenant_id,
                                                                      workspace_id=self.workspace_id))
        self._count = 0

    def call(self, name: str, args: dict) -> str:
        from types import SimpleNamespace
        self._count += 1
        action = SimpleNamespace(idempotency_key=f"note-{self._count}", prepared=SimpleNamespace(
            tool=name, tool_version="1", resource_key=self.destination.resource(name), args=args,
            preconditions=self.destination.preconditions(name)))
        return self.destination.execute(action).model_result

    def read(self, rel: str) -> str:
        try:
            return self.store.read_file(self.workspace_id, rel)
        except Exception:  # noqa: BLE001 - an absent file reads as empty
            return ""
