"""Writes the event goldens: one redacted envelope for each `EventType` member (work item 02.20; spec 01
section 4.2, golden fixtures; design section 5 L481-486, the envelope).

    python tests/kernel/events/event_golden_writer.py --write    # write golden/<type>.json
    python tests/kernel/events/event_golden_writer.py --check    # exit 1 on any drift, write nothing

Each case is the draft an emitter would hand to `emit`, carried through the outbox's own steps without
a database: `outbox.prepare_payload` (redacted with `StreamRedactor`'s rules, then validated against the
type's registered schema) and `outbox.envelope` (the section 5 envelope, `schema_version` 1). Nothing is
random and nothing reads a clock: one fixed run of one fixed session, seqs 1..N in `EventType` order,
fixed event ids and fixed UTC instants of 2026-10-12.

No spec line pins a payload field (`agentogami/kernel/events/registry.py`), so a payload here is an
example, not a contract: the same open object for every type, holding a secret-shaped token, a
vault-style tag and a secret-shaped key id that the golden shows redacted. Which of the segment,
operation and attempt ids a type sets is illustrative too. An owner that pins a type's fields
replaces its example here (`PINNED_PAYLOADS`: the payload an emitter would send, which holds nothing
to redact), and the regenerated golden is that change's fixture. `run.admitted` is pinned by 02.30,
`run.claimed` and `segment.started` by 02.31, `run.completed` and `segment.ended` by 02.32,
`run.limit_reached` and `run.failed` by 02.33, `run.interrupted` and `run.resume_requested` by 02.35,
`run.cancel_requested` and `run.cancelled` by 02.34.

A case is written as ``<type>.json`` in ``golden/``: the `Event`'s ``model_dump(mode="json")``, then
``json.dumps(indent=2, sort_keys=True, ensure_ascii=False)`` and a final newline, as
`tests/contracts/record_golden_writer.py` writes the record goldens; ``test_events_golden.py`` runs the
check in-process and reads every golden back as an `Event`.

"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from agentogami.contracts import Event, EventDraft, EventType
from agentogami.kernel.events.outbox import envelope, prepare_payload

GOLDEN_DIR = Path(__file__).resolve().parent / "golden"
REGENERATE = "python tests/kernel/events/event_golden_writer.py --write"

CLIENT_ID = "acme"
SESSION_ID = "session-1"
RUN_ID = "run-1"

# Secret-shaped example values, built in pieces so the source holds no literal key.
_ANTHROPIC_KEY = "sk-ant-" + "api03-" + "A1b2C3d4E5f6G7h8I9j0K1"
_AWS_KEY_ID = "AKIA" + "ABCDEFGHIJKLMNOP"

# `run.claimed` carries the segment the claim opened (02.31); `run.completed` the segment that completed the
# run (02.32); `run.limit_reached` and `run.failed` the segment that ended the run (02.33); `run.interrupted` the
# segment the recovery ended (02.35); `run.cancelled` the segment its worker's end or the recovery ended (02.34).
_SEGMENT_TYPES = {
    EventType.RUN_CLAIMED, EventType.RUN_COMPLETED, EventType.RUN_LIMIT_REACHED, EventType.RUN_FAILED,
    EventType.RUN_INTERRUPTED, EventType.RUN_CANCELLED,
    EventType.SEGMENT_STARTED, EventType.SEGMENT_ENDED, EventType.ATTEMPT_ADMITTED, EventType.ATTEMPT_SETTLED,
    EventType.CITATION_EMITTED,
}
_ATTEMPT_TYPES = {EventType.ATTEMPT_ADMITTED, EventType.ATTEMPT_SETTLED, EventType.OPERATION_LATE_RECEIPT}
_OPERATION_TYPES = {EventType.APPROVAL_REQUESTED, EventType.APPROVAL_DECIDED, EventType.OPERATION_ADMITTED,
                    EventType.OPERATION_OUTCOME, EventType.OPERATION_LATE_RECEIPT}


# The types whose emitting owner has pinned their fields, with the payload the emitter sends (a value the
# registry's model accepts as it is).
PINNED_PAYLOADS: dict[EventType, dict[str, object]] = {
    EventType.SESSION_ENDED: {"session_id": SESSION_ID},
    EventType.OPERATION_RESOLVED: {"resolution": "applied"},
    EventType.OPERATION_LATE_RECEIPT: {"status": "succeeded", "kind": "success", "conflict": True,
        "receipt": {"version": 1, "destination": {"saved": True}, "model_result": "saved", "omitted": {}},
        "usage": {"attempt-1": {"amount": 19, "currency": "USD"}}},
    EventType.CITATION_EMITTED: {"source_id": "manual-1", "source": "manual/chapter-1",
                                 "tool": "search_knowledge", "tool_call_id": "call-1"},
    EventType.RUN_ADMITTED: {
        "session_id": SESSION_ID, "spec_hash": "spec-hash-1", "core_release": "0.3.0", "policy_revision": 7,
        "fresh_from": "run-source-1",  # 03.17: only the source ID, no receipt or old history
    },
    # 02.31, runtime's claim
    EventType.RUN_CLAIMED: {"generation": 1, "segment_id": "segment-1", "worker_id": "worker-1"},
    EventType.SEGMENT_STARTED: {"segment_id": "segment-1", "generation": 1},
    # 02.32, runtime's execute
    EventType.RUN_COMPLETED: {"generation": 1, "segment_id": "segment-1"},
    EventType.SEGMENT_ENDED: {"segment_id": "segment-1", "generation": 1, "end_reason": "completed"},
    # 02.33, the segment's end at a stop or an error (the error's class, never its message). The deadline sweep
    # (02.41) also emits `run.limit_reached`: its `generation` is the run's after `recover`, the segment's + 1.
    EventType.RUN_LIMIT_REACHED: {"generation": 1, "segment_id": "segment-1", "limit_reason": "tool_calls"},
    EventType.RUN_FAILED: {"generation": 1, "segment_id": "segment-1", "error": "GuardViolation"},
    # 02.35, runtime's recover (the generation it moved the run to) and resume
    EventType.RUN_INTERRUPTED: {"generation": 2, "segment_id": "segment-1"},
    EventType.RUN_RESUME_REQUESTED: {"generation": 2},
    # 02.34, runtime's cancel (the flag, at the run's generation), and the one payload of every path that ends a
    # run `cancelled` (here its worker's end: a segment, and no run superseded it)
    EventType.RUN_CANCEL_REQUESTED: {"generation": 1},
    EventType.RUN_CANCELLED: {"generation": 1, "segment_id": "segment-1", "superseded_by": None},
}


def example_payload() -> dict[str, object]:
    """The open example payload every type carries until its owner pins its fields."""
    return {
        "example": f"no spec line pins this type's fields yet; a credential {_ANTHROPIC_KEY} is stored redacted",
        "nested": {"values": [f"<secret>vault reference</secret> key id {_AWS_KEY_ID}", 1, True, None]},
    }


def payload_for(event_type: EventType) -> dict[str, object]:
    """The pinned payload of `event_type`, else the open example."""
    return dict(PINNED_PAYLOADS[event_type]) if event_type in PINNED_PAYLOADS else example_payload()


def drafts(run_id: str = RUN_ID) -> list[EventDraft]:
    """One draft per `EventType` member, in the enum's order, for `run_id`."""
    return [
        EventDraft(
            type=event_type,
            run_id=run_id,
            segment_id="segment-1" if event_type in _SEGMENT_TYPES | _OPERATION_TYPES else None,
            op_id="op-1" if event_type in _OPERATION_TYPES or event_type is EventType.OPERATION_RESOLVED else None,
            attempt_id="attempt-1" if event_type in _ATTEMPT_TYPES else None,
            payload=payload_for(event_type),
        )
        for event_type in EventType
    ]


def build_cases() -> dict[EventType, Event]:
    """The envelope of each draft, as the outbox would write it first on a fresh run."""
    cases = {}
    for index, draft in enumerate(drafts()):
        cases[draft.type] = envelope(
            draft,
            prepare_payload(draft),
            seq=index + 1,
            event_id=f"event-{index + 1:02d}",
            ts=datetime(2026, 10, 12, 9, 0, index, tzinfo=timezone.utc),
            client_id=CLIENT_ID,
            session_id=SESSION_ID,
            root_run_id=RUN_ID,
            parent_run_id=None,
        )
    return cases


def file_name(event_type: EventType) -> str:
    return f"{event_type.value}.json"


def render(event: Event) -> str:
    return json.dumps(event.model_dump(mode="json"), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def expected_files() -> dict[str, str]:
    """File name -> content, for every case."""
    return {file_name(event_type): render(event) for event_type, event in build_cases().items()}


def check(directory: Path = GOLDEN_DIR) -> list[str]:
    """What differs between `directory` and what the cases render: a missing file, a changed file and a
    file no case builds, one line each (empty when the folder is exactly the cases')."""
    expected = expected_files()
    present = {path.name: path for path in directory.iterdir() if path.is_file()} if directory.is_dir() else {}
    problems = [f"{name}: missing" for name in sorted(expected.keys() - present.keys())]
    problems += [
        f"{name}: differs from what the writer builds"
        for name in sorted(expected.keys() & present.keys())
        if present[name].read_text(encoding="utf-8") != expected[name]
    ]
    problems += [f"{name}: no case builds it" for name in sorted(present.keys() - expected.keys())]
    return problems


def write(directory: Path = GOLDEN_DIR) -> int:
    """Write every case and remove the files no case builds; the number written."""
    directory.mkdir(parents=True, exist_ok=True)
    expected = expected_files()
    for stale in sorted(path for path in directory.iterdir() if path.is_file() and path.name not in expected):
        stale.unlink()
        print(f"removed {stale.name}")
    for name, text in expected.items():
        (directory / name).write_text(text, encoding="utf-8", newline="\n")
    return len(expected)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Write the event goldens, or check that they are current.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="exit 1 if any golden is missing, stale or changed; write nothing")
    mode.add_argument("--write", action="store_true", help="rewrite the goldens from the cases")
    args = parser.parse_args(argv)
    if args.write:
        print(f"wrote {write()} event goldens to {GOLDEN_DIR}")
        return 0
    problems = check()
    for problem in problems:
        print(problem, file=sys.stderr)
    if problems:
        print(f"{len(problems)} event golden(s) out of date: run `{REGENERATE}`", file=sys.stderr)
        return 1
    print(f"{len(expected_files())} event goldens are current")
    return 0


if __name__ == "__main__":
    sys.exit(main())
