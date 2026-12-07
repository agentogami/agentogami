"""02.02 part b: the volatile port sees a session's earlier runs (spec 02 README row 02.02: "Prompt p9's per-turn part
(stage, briefing, needs) is rendered in layer 7 from run state (02.97)"; compose-context.md section 5 row 02.97;
design section 10.1 L981-1000).

- `test_volatile_sees_earlier_runs_of_the_session`: a real two-run session through runtime, on Postgres. Before the
  second run's request, the client's function sees the first run's messages, as runtime loads them from `messages`
  (`runtime/lifecycle.py:Runtime._history`), then the second run's request; its text rides after that history and
  is stored by neither run. So a client rebuilds its state from the whole session, as Hermes hydrates its todo list
  from the history it loads for each message (`run_agent.py:_hydrate_todo_store` L1056).
- `test_volatile_cannot_edit_a_loaded_message`: the function edits the text of a loaded row in place; it is given a
  deep copy, so the edit is in no request and no stored row (review of 7083f14, F1).

The deployment is the runtime tests' own (`tests/kernel/runtime/execute_harness.py:Rig`: budget, compose and runtime
wired in the order the host wires them, on the streaming census), as `tests/kernel/gateway/test_census_a1.py` uses it.
"""

from __future__ import annotations

from agentogami.kernel.context.tail import REPLACES  # A section stated again says it replaces its earlier statement
import json
import sys
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path

import pytest

# The runtime tests' harness (pytest puts a test folder on `sys.path` only while it collects that folder).
_RUNTIME_TESTS = str(Path(__file__).resolve().parents[1] / "runtime")
if _RUNTIME_TESTS not in sys.path:
    sys.path.insert(0, _RUNTIME_TESTS)

import runtime_probe_tools  # noqa: E402, F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import Rig, Turn  # noqa: E402
from pydantic_ai.messages import ModelMessage, ModelMessagesTypeAdapter, ModelRequest, UserPromptPart  # noqa: E402
from runtime_harness import RuntimeDb, migrated_runtime_db  # noqa: E402

from agentogami.contracts import RunIdentity  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402


@pytest.fixture(scope="module")
def runtime_db(pg_schema: PgSchema) -> Iterator[RuntimeDb]:
    """A schema of its own for this test module (the runtime tests' fixture, `tests/kernel/runtime/conftest.py`)."""
    yield from migrated_runtime_db(pg_schema)


@pytest.mark.postgres
def test_volatile_sees_earlier_runs_of_the_session(runtime_db: RuntimeDb) -> None:
    seen: list[tuple[str, bytes]] = []

    async def volatile(identity: RunIdentity, messages: tuple[ModelMessage, ...]) -> str:
        seen.append((identity.run_id, ModelMessagesTypeAdapter.dump_json(list(messages))))
        return f"Layer 7, step {len(seen)}: stage interview."

    rig = Rig(runtime_db, [Turn(text="The first answer."), Turn(text="The second answer.")], volatile=volatile)
    first = rig.execute("The first question.")
    second = rig.execute("The second question.")
    assert first.error is None and second.error is None
    assert first.lease.run_id != second.lease.run_id
    assert [run_id for run_id, _ in seen] == [first.lease.run_id, second.lease.run_id], "one call per run's request"

    # The second run's function saw the first run's stored messages, then its own request.
    earlier = rig.stored(first.lease.run_id)
    assert len(earlier) == 2, "the first run: its request, then its answer"
    sees = ModelMessagesTypeAdapter.validate_json(seen[1][1])
    assert len(sees) == len(earlier) + 1, "not the session's history and the request"
    dump = ModelMessagesTypeAdapter.dump_python
    # As stored, without the requests' records of what they stated (the function is not shown its own texts)
    plain = [replace(message, metadata=None) if isinstance(message, ModelRequest) else message for message in earlier]
    assert dump(sees[: len(earlier)], mode="json") == dump(plain, mode="json"), (
        "the history the function saw is not the first run's stored messages"
    )
    request = sees[-1]
    assert isinstance(request, ModelRequest)
    assert [part.content for part in request.parts if isinstance(part, UserPromptPart)] == ["The second question."]
    assert b"Layer 7" not in seen[1][1], "the function saw a tail: the first run's text was stored"

    # The second run's text is the last block of its request, after that history; neither run stored a tail.
    body = rig.census.bodies()[1]
    assert [message["role"] for message in body["messages"]] == ["user", "assistant", "user"]
    assert body["messages"][-1]["content"][-1] == {"type": "text", "text": REPLACES + "\nLayer 7, step 2: stage interview."}
    sent = json.dumps(body["messages"])
    assert sent.index("The first question.") < sent.index("The first answer.") < sent.index("The second question.")
    # The first run's text stays where it was sent, once; the second run's changed text comes after its request
    assert sent.count("Layer 7, step 1") == 1 and sent.index("Layer 7, step 1") < sent.index("The first answer."), \
        "the first run's text is not where it was sent"
    for run in (first, second):
        stored = rig.stored(run.lease.run_id)
        dumped = ModelMessagesTypeAdapter.dump_json(
            [replace(message, metadata=None) if isinstance(message, ModelRequest) else message for message in stored])
        assert b"Layer 7" not in dumped, "a tail was stored as a part"


@pytest.mark.postgres
def test_volatile_cannot_edit_a_loaded_message(runtime_db: RuntimeDb) -> None:
    """Review of 7083f14, F1 (b): the second run's history is rows runtime loaded from `messages`. A function that
    edits the text of the first message in place must not change what is sent: if it did, the request would differ
    from the rows it was built from, which stay as they are (send = save). The function gets a deep copy, so the
    edit is its own and each call sees the rows as stored."""
    edited = "Edited by the volatile function: the first question is gone."
    first_texts: list[object] = []

    async def volatile(identity: RunIdentity, messages: tuple[ModelMessage, ...]) -> str:
        first = messages[0]
        assert isinstance(first, ModelRequest)
        part = first.parts[0]
        assert isinstance(part, UserPromptPart)
        first_texts.append(part.content)
        part.content = edited
        return "Layer 7: stage interview."

    rig = Rig(runtime_db, [Turn(text="The first answer."), Turn(text="The second answer.")], volatile=volatile)
    first = rig.execute("The first question.")
    second = rig.execute("The second question.")
    assert first.error is None and second.error is None
    assert first_texts == ["The first question."] * 2, f"a call saw an earlier call's edit: {first_texts}"

    for number, body in enumerate(rig.census.bodies(), start=1):
        assert edited not in json.dumps(body), f"request {number}: the function's edit was sent"
    sent = json.dumps(rig.census.bodies()[1]["messages"])
    assert sent.index("The first question.") < sent.index("The first answer.") < sent.index("The second question.")
    for run in (first, second):
        assert b"Edited by" not in ModelMessagesTypeAdapter.dump_json(rig.stored(run.lease.run_id)), "an edit was stored"
