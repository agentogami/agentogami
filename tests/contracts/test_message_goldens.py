"""T01.18: the pinned SDK reads back the message history our rows store, and tells us when it stops.

Work item 01.18; spec 01 section 4.2 ("Message rows store the SDK version instead, because PydanticAI
messages carry none"), section 8 ("The pin moves only in a PR that passes T01.01-T01.18 on the new
version and round-trips the N-1 message goldens") and Appendix A's ``ModelMessagesTypeAdapter`` row;
design section 8.1 (the ``messages`` table keeps serialized SDK messages with the SDK version),
section 12.6 (a run resumes only on a readable message format) and section 14 scenario 15 ("Old
fixtures round-trip").

``ModelMessagesTypeAdapter`` has no format version, so the SDK will not say when its format changes.
The goldens are the tripwire: histories written by a real agent run on the pinned SDK, committed with
the SDK version they were written with. This file proves, offline, on the installed SDK:

* ``test_message_history_roundtrip_pinned_sdk``: every golden loads, dumps back to the same JSON
  (see "Equal" below), keeps every tool call id paired with its answer, still holds the shape it
  stands for (a tool call, a retry, a deferral, a denial, bytes) and records the SDK version of its
  folder.
* ``test_goldens_cover_every_scenario_for_the_pinned_sdk``: the folder of the pinned SDK holds exactly
  the expected goldens, each recorded with the pinned version, so none can be deleted or left behind.
* ``test_goldens_are_what_the_pinned_sdk_writes``: a fresh run of the same scenarios gives the same
  JSON, so a golden is the SDK's own output and cannot be edited by hand without a failure.
* ``test_a_resume_appends_to_the_paused_history``: a resumed run only appends to the paused history,
  which is what an insert-only ``messages`` table needs (spec 02 state-events section 4).
* ``test_the_json_comparison_tells_additions_from_breaks`` and
  ``test_the_pairing_check_rejects_broken_histories``: the checks themselves can fail.

"Equal" is JSON-equal, not byte-equal. The golden files are indented for review, and the ``messages``
rows will hold JSON (a JSON column does not keep bytes either), so what we promise is that the same
JSON value comes back. The test dumps with ``dump_json`` (bytes as base64, the path a row takes),
parses the bytes and compares them with the golden; it also reloads the dump and compares the message
objects, and does the same for each message alone, because a row holds one message
(spec 02 state-events section 4, ``messages``).

Who wrote the golden decides how strict "equal" is (``differences``). A golden written by the
installed SDK comes back exactly equal. A golden written by another version (the N-1 folder on a new
pin, or the pinned folder on the canary's newer SDK) must come back with every field and value it has,
but the newer SDK may add fields with a default: that is not a break, and demanding equality there
would force every pin move to regenerate the old goldens, which defeats them. A dropped, renamed or
changed field fails. What a newer SDK now writes differently shows in
``test_goldens_are_what_the_pinned_sdk_writes``.

Layout and the N-1 rule. ``golden/messages/pydantic-ai-slim-<version>/<scenario>.json``: one folder per
SDK version. When the pin moves (spec 01 section 8), change the pin, install it, run
``python tests/contracts/message_golden_writer.py``, which writes the new folder beside the old one
(it refuses to run on an SDK other than the pin), and commit both. The old folder is the N-1 golden:
this test finds every folder, so it keeps round-tripping the old histories on the new SDK, and the pin
moves only if it does. Never edit or regenerate an older folder; delete one only when it is no longer
the N-1. Today there is one folder, so there is no N-1 yet.

The scheduled canary (``.github/workflows/sdk-canary.yml``) runs this file against the latest
PydanticAI. ``PIN`` is read from ``pyproject.toml``, not from the installed SDK, so there the pinned
folder is read by the newest SDK: that is the N-1 check, early. It never gates.

"""

from __future__ import annotations

import asyncio
import json
from importlib.metadata import version as installed_version
from pathlib import Path
from typing import Any

import pytest
from pydantic_ai.messages import (
    BinaryContent,
    ModelMessage,
    ModelMessagesTypeAdapter,
    ModelRequest,
    ModelResponse,
    RetryPromptPart,
    ToolCallPart,
    ToolReturnPart,
    UserPromptPart,
)

import message_golden_writer
from test_sdk_pins import kernel_pins

GOLDEN_ROOT = Path(__file__).resolve().parent / "golden" / "messages"
FOLDER_PREFIX = "pydantic-ai-slim-"
PIN = kernel_pins()["pydantic-ai-slim"]
INSTALLED = installed_version("pydantic-ai-slim")

# The goldens of the pinned SDK, by name. A literal list: a missing file must fail, not shrink the
# parametrization.
SCENARIOS = (
    "tool_call",
    "retry_bad_arguments",
    "retry_model_retry",
    "deferral_pending",
    "deferral_approved",
    "denial",
    "binary_content",
)

# What each golden must still contain. The names are the SDK's: a part's ``part_kind``, and
# ``tool-return:<outcome>`` or ``retry-prompt:<errors|text>`` where the part has a variant.
SHAPES = {
    "tool_call": {"system-prompt", "user-prompt", "text", "tool-call", "tool-return:success"},
    "retry_bad_arguments": {"tool-call", "retry-prompt:errors", "tool-return:success"},
    "retry_model_retry": {"tool-call", "retry-prompt:text", "tool-return:success"},
    "deferral_pending": {"tool-call", "tool-return:success"},
    "deferral_approved": {"tool-call", "tool-return:success", "text"},
    "denial": {"tool-call", "tool-return:success", "tool-return:denied", "text"},
    "binary_content": {"user-prompt", "binary-content", "text"},
}

# The tool call ids each golden holds, and which of them have no answer yet. Literals, written down
# here and not derived from the messages; the check below derives them from the messages.
TOOL_CALL_IDS = {
    "tool_call": {"call-weather-1"},
    "retry_bad_arguments": {"call-add-1", "call-add-2"},
    "retry_model_retry": {"call-city-1", "call-city-2"},
    "deferral_pending": {"call-order-1", "call-work-order-1"},
    "deferral_approved": {"call-order-1", "call-work-order-1"},
    "denial": {"call-order-1", "call-work-order-1"},
    "binary_content": set(),
}
UNANSWERED = {"deferral_pending": {"call-work-order-1"}}


def golden_path(version: str, name: str) -> Path:
    return GOLDEN_ROOT / f"{FOLDER_PREFIX}{version}" / f"{name}.json"


def load_golden(version: str, name: str) -> dict[str, Any]:
    path = golden_path(version, name)
    assert path.is_file(), (
        f"{path} is missing. Write the goldens of the pinned SDK with "
        f"`python tests/contracts/message_golden_writer.py`, or restore the file"
    )
    return json.loads(path.read_text(encoding="utf-8"))


def older_goldens() -> list[tuple[str, str]]:
    """(version, scenario) of every golden whose folder is not the pin's: the N-1 goldens."""
    found: list[tuple[str, str]] = []
    for folder in sorted(GOLDEN_ROOT.glob(f"{FOLDER_PREFIX}*")):
        version = folder.name.removeprefix(FOLDER_PREFIX)
        if version != PIN:
            found.extend((version, path.stem) for path in sorted(folder.glob("*.json")))
    return found


GOLDENS = [(PIN, name) for name in SCENARIOS] + older_goldens()


def read_messages(payload: list[dict[str, Any]]) -> list[ModelMessage]:
    """Load stored messages the way a row is read: from JSON bytes."""
    return ModelMessagesTypeAdapter.validate_json(json.dumps(payload).encode("utf-8"))


def pairing(messages: list[ModelMessage]) -> tuple[list[str], set[str], set[str]]:
    """(problems, every tool call id, the ids with no answer yet).

    An answer is a ``ToolReturnPart``, or a ``RetryPromptPart`` made for a tool (``tool_name`` set; a
    retry for an output validator carries a random id that no call made). An answer must come after
    its call, name the same tool and be the only one for that id.
    """
    problems: list[str] = []
    called: dict[str, str] = {}
    answered: set[str] = set()
    for message in messages:
        for part in message.parts:
            if isinstance(part, ToolCallPart):
                if part.tool_call_id in called:
                    problems.append(f"tool call id {part.tool_call_id} is used by two calls")
                called[part.tool_call_id] = part.tool_name
            elif isinstance(part, (ToolReturnPart, RetryPromptPart)) and part.tool_name:
                if part.tool_call_id not in called:
                    problems.append(f"{part.part_kind} {part.tool_call_id} answers no earlier tool call")
                elif called[part.tool_call_id] != part.tool_name:
                    problems.append(
                        f"{part.part_kind} {part.tool_call_id} names {part.tool_name}, "
                        f"the call was {called[part.tool_call_id]}"
                    )
                elif part.tool_call_id in answered:
                    problems.append(f"tool call id {part.tool_call_id} is answered twice")
                answered.add(part.tool_call_id)
    return problems, set(called), set(called) - answered


def differences(expected: Any, actual: Any, *, additions_ok: bool, path: str = "$") -> list[str]:
    """Where ``actual`` is not ``expected``, as JSON values.

    With ``additions_ok`` False the two must be equal. With it True, ``actual`` may carry extra keys
    (fields a newer SDK added with a default) but must keep every key and value of ``expected``.
    """
    if isinstance(expected, dict) and isinstance(actual, dict):
        found: list[str] = []
        for key in expected:
            if key not in actual:
                found.append(f"{path}.{key} was dropped")
            else:
                found += differences(expected[key], actual[key], additions_ok=additions_ok, path=f"{path}.{key}")
        if not additions_ok:
            found += [f"{path}.{key} was added" for key in actual if key not in expected]
        return found
    if isinstance(expected, list) and isinstance(actual, list) and len(expected) == len(actual):
        found = []
        for index, (want, got) in enumerate(zip(expected, actual)):
            found += differences(want, got, additions_ok=additions_ok, path=f"{path}[{index}]")
        return found
    return [] if expected == actual else [f"{path}: {expected!r} became {actual!r}"]


def shapes(messages: list[ModelMessage]) -> set[str]:
    found: set[str] = set()
    for message in messages:
        for part in message.parts:
            found.add(part.part_kind)
            if isinstance(part, ToolReturnPart):
                found.add(f"tool-return:{part.outcome}")
            elif isinstance(part, RetryPromptPart) and part.tool_name:
                found.add("retry-prompt:errors" if isinstance(part.content, list) else "retry-prompt:text")
            elif isinstance(part, UserPromptPart) and not isinstance(part.content, str):
                if any(isinstance(item, BinaryContent) for item in part.content):
                    found.add("binary-content")
    return found


# ---------------------------------------------------------------------------
# T01.18
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("version, name", GOLDENS, ids=lambda value: str(value))
def test_message_history_roundtrip_pinned_sdk(version: str, name: str) -> None:
    """A stored history loads, dumps back equal and keeps its tool call ids paired.

    Runs on the installed SDK for every golden of every folder, so the goldens of an older SDK
    (the N-1 folder) are read by the pinned one. The SDK version a golden records must be the
    version of its folder (the pinned one, for the pinned folder). A golden the installed SDK
    wrote must come back equal; one that another version wrote may come back with fields added.
    """
    golden = load_golden(version, name)
    assert golden["sdk_version"] == version, (
        f"{name} records SDK {golden['sdk_version']}, but sits in the folder of {version}"
    )
    assert golden["scenario"] == name

    stored = golden["messages"]
    messages = read_messages(stored)
    assert len(messages) == len(stored)

    # JSON-equal: the dump (bytes as base64) is the stored value; objects survive a second pass.
    additions_ok = version != INSTALLED  # written by another SDK version: new defaulted fields are fine
    blob = ModelMessagesTypeAdapter.dump_json(messages)
    changed = differences(stored, json.loads(blob), additions_ok=additions_ok)
    assert not changed, f"{name}: SDK {INSTALLED} dumps this history differently from the golden of {version}: {changed[:5]}"
    assert ModelMessagesTypeAdapter.validate_json(blob) == messages

    # One message per row (spec 02 state-events section 4): each alone round-trips to the same message.
    for index, entry in enumerate(stored):
        row = json.dumps([entry]).encode("utf-8")
        (loaded,) = ModelMessagesTypeAdapter.validate_json(row)
        assert loaded == messages[index], f"{name}: message {index} differs when read alone"
        again = json.loads(ModelMessagesTypeAdapter.dump_json([loaded]))
        assert not differences([entry], again, additions_ok=additions_ok), f"{name}: message {index} dumps differently alone"

    # Every tool call id is paired with its answer, and is the id the golden declares.
    problems, call_ids, unanswered = pairing(messages)
    assert not problems, f"{name}: {problems}"
    assert call_ids == set(golden["tool_call_ids"]) == TOOL_CALL_IDS[name]
    assert unanswered == set(golden["pending_tool_call_ids"]) == UNANSWERED.get(name, set())

    # The golden still stands for what its name says.
    assert SHAPES[name] <= shapes(messages), f"{name} lost a shape: {SHAPES[name] - shapes(messages)}"


def test_goldens_cover_every_scenario_for_the_pinned_sdk() -> None:
    """The pinned SDK's folder holds exactly the expected goldens, recorded with the pinned version."""
    folder = GOLDEN_ROOT / f"{FOLDER_PREFIX}{PIN}"
    assert folder.is_dir(), f"no golden folder for the pinned SDK {PIN}: {folder}"
    assert sorted(path.stem for path in folder.glob("*.json")) == sorted(SCENARIOS)
    for name in SCENARIOS:
        assert load_golden(PIN, name)["sdk_version"] == PIN


# ---------------------------------------------------------------------------
# The goldens are the SDK's own output
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def fresh() -> dict[str, dict[str, Any]]:
    return asyncio.run(message_golden_writer.build_goldens())


@pytest.mark.parametrize("name", SCENARIOS)
def test_goldens_are_what_the_pinned_sdk_writes(name: str, fresh: dict[str, dict[str, Any]]) -> None:
    """A fresh run of the scenario gives the committed JSON (clock and run ids fixed).

    ``sdk_version`` is left out: on the canary the installed SDK is a newer one, and a difference
    in what it writes (a field it now adds, say) is the drift this test reports. It does not gate
    there: the pinned SDK is the one that must pass.
    """
    golden = load_golden(PIN, name)
    keys = ("scenario", "tool_call_ids", "pending_tool_call_ids", "messages")
    assert {key: fresh[name][key] for key in keys} == {key: golden[key] for key in keys}


def test_a_resume_appends_to_the_paused_history() -> None:
    """The approved and the denied resume both start with the paused history, message for message."""
    paused = load_golden(PIN, "deferral_pending")["messages"]
    for name in ("deferral_approved", "denial"):
        resumed = load_golden(PIN, name)["messages"]
        assert len(resumed) > len(paused)
        assert resumed[: len(paused)] == paused, f"{name} rewrote the paused history"


# ---------------------------------------------------------------------------
# The checks themselves can fail (so a pass means something)
# ---------------------------------------------------------------------------


def _call(call_id: str, tool: str = "add") -> ModelResponse:
    return ModelResponse(parts=[ToolCallPart(tool, {"a": 1}, tool_call_id=call_id)])


def _answer(call_id: str, tool: str = "add") -> ModelRequest:
    return ModelRequest(parts=[ToolReturnPart(tool, 1, tool_call_id=call_id)])


def test_the_json_comparison_tells_additions_from_breaks() -> None:
    golden = {"parts": [{"content": "hi", "part_kind": "user-prompt"}], "kind": "request"}
    newer = {"parts": [{"content": "hi", "part_kind": "user-prompt", "cost": None}], "kind": "request", "state": "complete"}
    assert differences(golden, golden, additions_ok=False) == []
    assert differences(golden, newer, additions_ok=True) == [], "a newer SDK may add defaulted fields"
    added = differences(golden, newer, additions_ok=False)
    assert "$.parts[0].cost was added" in added and "$.state was added" in added
    dropped = differences(newer, golden, additions_ok=True)
    assert "$.state was dropped" in dropped and "$.parts[0].cost was dropped" in dropped
    renamed = {**golden, "kind": "response"}
    assert differences(golden, renamed, additions_ok=True) == ["$.kind: 'request' became 'response'"]
    assert differences([golden], [golden, golden], additions_ok=True), "a message lost or gained is a break"


def test_the_pairing_check_rejects_broken_histories() -> None:
    assert pairing([_call("c1"), _answer("c1")]) == ([], {"c1"}, set())
    assert pairing([_call("c1")]) == ([], {"c1"}, {"c1"})

    orphan = pairing([_answer("c9")])[0]
    assert orphan and "answers no earlier tool call" in orphan[0]
    early = pairing([_answer("c1"), _call("c1")])[0]
    assert early and "answers no earlier tool call" in early[0]
    twice = pairing([_call("c1"), _call("c1")])[0]
    assert twice and "used by two calls" in twice[0]
    double = pairing([_call("c1"), _answer("c1"), _answer("c1")])[0]
    assert double and "answered twice" in double[0]
    renamed = pairing([_call("c1", "add"), _answer("c1", "subtract")])[0]
    assert renamed and "names subtract" in renamed[0]
    retry = ModelRequest(parts=[RetryPromptPart("again", tool_name="add", tool_call_id="c1")])
    assert pairing([_call("c1"), retry]) == ([], {"c1"}, set()), "a retry answers its call"
    unbound = ModelRequest(parts=[RetryPromptPart("again")])
    assert pairing([_call("c1"), unbound]) == ([], {"c1"}, {"c1"}), "an output retry answers no call"
