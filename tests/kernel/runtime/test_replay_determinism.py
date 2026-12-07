"""Ring-0 L10 on the kernel: a scripted run replays deterministically (05.71; design section 13.2-13.3, the census
transport and the red board are the kernel's record-replay layer; docs/ENGINE-LAWS.md L10).

The legacy law replayed a recorded cassette through the real loop twice and compared the trajectories
(`tests/ring0/test_engine_laws.py::TestL10ReplayDeterministic::test_cassette_replay_deterministic`). The kernel's
replay is the census transport: a script of model turns answers the real composer, runtime, budget and gateway on
Postgres. Two runs of one script, with a tool call between the turns, send byte-identical requests and store
identical messages, whatever run, session or tenant they belong to.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, Rig, Turn
from runtime_harness import RuntimeDb


def _trajectory(rig: Rig, run_id: str) -> tuple[list[Any], list[Any]]:
    """What the model was sent, and what the run stored, as plain JSON."""
    sent = [json.loads(json.dumps(body["messages"])) for body in rig.census.bodies()]
    stored = [
        [(part.part_kind, getattr(part, "tool_name", None), repr(getattr(part, "content", None)),
          repr(getattr(part, "args", None))) for part in message.parts]
        for message in rig.stored(run_id)
    ]  # no timestamps, run or conversation ids: those belong to the run
    return sent, stored


@pytest.mark.law("L10")
def test_a_scripted_run_replays_to_the_same_trajectory(runtime_db: RuntimeDb) -> None:
    script = [Turn(calls=(Call(LOOK, {"key": "a"}),)), Turn(text="all seen")]
    trajectories = []
    for _ in range(2):
        rig = Rig(runtime_db, list(script))
        outcome = rig.execute("look at a")
        assert outcome.error is None
        run_id = outcome.lease.run_id
        assert runtime_db.run_row(run_id)["status"] == "completed"
        trajectories.append(_trajectory(rig, run_id))

    (sent_a, stored_a), (sent_b, stored_b) = trajectories
    assert len(sent_a) == 2 and sent_a == sent_b
    assert stored_a and stored_a == stored_b
