"""T02.75 (the review's I-2): spilling a result must not defeat the no-progress stop.

The checkpoint (02.32, `lifecycle._checkpoint`) records each call's result as the model got it, and the
no-progress stop (02.62) needs a repeated call's results to repeat. A result over its tool's 10K tokens is
spilled (02.75), so the model gets a `<persisted-output>` block that names a new artifact each time: before the
fix the block of one raw result differed on every call, `_results_repeat` was never true, and a model that
repeated one large call forever was never stopped. The block now carries the stored content's sha256, and the
guard fingerprints a block by it alone (`budget.progress.result_fingerprint`).

- `test_a_repeated_large_result_still_stops_the_run_as_no_progress`: five identical calls, each returning the
  same 12K-token result: the run stops as `no_progress` at the 5th lap exactly as it does with the spill off
  (the model gets the inline truncation, one text four times), though with the spill on every block names its
  own artifact row.
- `test_large_results_that_differ_do_not_stop_the_run`: the control. The results differ only in their middle,
  which is in neither preview, so the five blocks differ only in their reference and their sha256: no stop,
  and the run completes.

Postgres, the execute tests' rig (`execute_harness.Rig`), the census transport, and for the spill the
filesystem store with runtime's real run fence (`Rig.wired(artifacts=...)`).
"""

from __future__ import annotations

import itertools
import re
from pathlib import Path
from typing import Any

import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, CountingBudget, Rig, Turn
from pydantic_ai.messages import ToolReturnPart
from runtime_harness import RuntimeDb

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.contracts import PreparedAction
from agentogami.kernel.dispatch.spill import PERSISTED_OUTPUT_TAG
from agentogami.kernel.runtime import RunStop, lifecycle

pytestmark = pytest.mark.postgres

_FILLER = "row of filler text for the spill tests\n"
_REF = re.compile(r"^Full output saved to: artifact ([0-9a-f]{32})$", re.MULTILINE)
_SHA = re.compile(r"^sha256: ([0-9a-f]{64})$", re.MULTILINE)


class RecordingStop(RunStop):
    made: list[RunStop] = []

    def __init__(self) -> None:
        super().__init__()
        RecordingStop.made.append(self)


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> list[RunStop]:
    """Each `RunStop` `execute` makes, kept for the test to read its reason."""
    RecordingStop.made = []
    monkeypatch.setattr(lifecycle, "RunStop", RecordingStop)
    return RecordingStop.made


def large(n: int) -> str:
    """A result of about 12,000 tokens (48,000 ASCII characters; the tool's limit is 10,000): the same start and
    the same end for every `n`, and `n` in the middle, where neither preview reaches."""
    half = _FILLER * (24_000 // len(_FILLER))
    return f"START\n{half}MIDDLE {n}\n{half}END"


def store_of(rig: Rig, root: Path) -> FilesystemArtifactStore:
    async def referenced(names: list[str]) -> set[str]:
        return set(names)

    return FilesystemArtifactStore(root, client_id=rig.client_id, referenced=referenced)


def answers(rig: Rig, run_id: str) -> list[str]:
    """Each tool return stored for the run, in order: what the model was sent."""
    return [
        part.content for message in rig.stored(run_id) for part in message.parts if isinstance(part, ToolReturnPart)
    ]


def stored_events(rig: Rig, run_id: str) -> list[dict[str, Any]]:
    return [event for event in rig.events(run_id) if event["type"] == "artifact.stored"]


@pytest.mark.parametrize("spill", [False, True], ids=["spill-off", "spill-on"])
def test_a_repeated_large_result_still_stops_the_run_as_no_progress(
    runtime_db: RuntimeDb, stops: list[RunStop], tmp_path: Path, spill: bool
) -> None:
    """The 5th identical call, with the same large result four times, is a `ProgressStop` whether the result is
    spilled or truncated inline: the stop is set with `no_progress`, the 5th call never runs, and no further
    model request is sent."""
    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 5 + [Turn(text="never asked")])
    big = large(0)

    async def look(prepared: PreparedAction) -> str:
        return big

    rig.probe.on_look = look
    outcome = rig.execute(budget_type=CountingBudget, artifacts=store_of(rig, tmp_path / "store") if spill else None)

    assert outcome.error is None
    [stop] = stops
    assert stop.reason() == "no_progress"
    assert len(rig.census.requests) == 5
    assert [key for _, key in rig.probe.looked] == ["same"] * 4  # the 5th lap never ran
    run_id = outcome.lease.run_id
    ran = answers(rig, run_id)
    assert len(ran) == 4  # 03.03: the fifth call waits for its initiating person's decision.
    assert rig.result(run_id).status.value == "waiting_approval"
    assert len(rig.result(run_id).pending_approvals) == 1
    if spill:
        # Four spills of one raw result: four artifacts, four references, one sha256: the guard's fingerprint.
        assert all(block.startswith(PERSISTED_OUTPUT_TAG) for block in ran)
        refs = [_REF.search(block).group(1) for block in ran]  # type: ignore[union-attr]
        shas = {_SHA.search(block).group(1) for block in ran}  # type: ignore[union-attr]
        assert len(set(refs)) == 4 and len(shas) == 1
        rows = runtime_db.rows("artifacts", "run_id = :r", {"r": run_id})
        assert sorted(row["artifact_id"] for row in rows) == sorted(refs)
        assert {row["sha256"] for row in rows} == shas
        assert sorted(event["payload"]["artifact_id"] for event in stored_events(rig, run_id)) == sorted(refs)
    else:
        assert len(set(ran)) == 1 and PERSISTED_OUTPUT_TAG not in ran[0]  # the truncation, the same text each time


def test_large_results_that_differ_do_not_stop_the_run(
    runtime_db: RuntimeDb, stops: list[RunStop], tmp_path: Path
) -> None:
    """The control: five identical calls whose large results differ, only in the middle. The previews are the
    same, so the blocks differ in their reference and their sha256 alone, and the sha256 is what tells the
    results apart: the guard sees no repeat of results, no stop is set, and the run completes."""
    same = Turn(calls=(Call(LOOK, {"key": "same"}),))
    rig = Rig(runtime_db, [same] * 5 + [Turn(text="done")])
    counter = itertools.count()

    async def look(prepared: PreparedAction) -> str:
        return large(next(counter))

    rig.probe.on_look = look
    outcome = rig.execute(budget_type=CountingBudget, artifacts=store_of(rig, tmp_path / "store"))

    assert outcome.error is None
    [stop] = stops
    assert stop.reason() is None
    assert len(rig.census.requests) == 6
    assert [key for _, key in rig.probe.looked] == ["same"] * 5
    run_id = outcome.lease.run_id
    blocks = answers(rig, run_id)
    assert len(blocks) == 5 and all(block.startswith(PERSISTED_OUTPUT_TAG) for block in blocks)
    assert len({_SHA.search(block).group(1) for block in blocks}) == 5  # type: ignore[union-attr]
    assert len({block.split("Preview (first")[1] for block in blocks}) == 1  # the previews are all the same
    run = runtime_db.run_row(run_id)
    assert (run["status"], run["result"]) == ("completed", "done")
    assert len(stored_events(rig, run_id)) == 5
