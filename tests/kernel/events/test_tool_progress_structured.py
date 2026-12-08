"""02.24 review regression: JSON escaping must not hide registered synthetic secrets."""
import copy
import json

import pytest

from agentogami.contracts import ToolOutcome
from agentogami.kernel.dispatch.live import _primary, _result
from agentogami.kernel.events.deltas import DeltaChannel
from agentogami.kernel.events.redact import discard_secret_value, register_secret_value
from agentogami.kernel.events.sse import delta_frame
from agentogami.kernel.events.tool_progress import ToolCompleted, ToolStarted
from agentogami.testing.db import run_async

SECRETS = ("probe\nkey8", 'probe"key8', "probe\\key8")  # synthetic, never credentials


def publish_previews(args, result):
    """The production primary/result materializers, real channel and actual SSE encoder."""
    async def scenario():
        channel = DeltaChannel()
        async with channel.subscribe("r") as feed:
            error, text = _result(result)
            channel.publish("r", ToolStarted("call", "read", _primary(args)))
            channel.publish("r", ToolCompleted("call", "read", 0.125, error, text))
            channel.end("r")
            items = [item async for item in feed]
        # Decode the SSE JSON envelope as a client does, before interpreting preview JSON.
        return [json.loads(delta_frame(item).split(b"data: ", 1)[1]) for item in items]

    return run_async(scenario())


@pytest.mark.parametrize("secret", SECRETS, ids=["newline", "quote", "backslash"])
@pytest.mark.parametrize("serialized", [False, True], ids=["structured", "json-string"])
@pytest.mark.parametrize("placement", ["key", "nested-value"])
def test_structured_tool_previews_scrub_before_encoding_without_mutating_data(secret, serialized, placement):
    payload = {secret: "ok"} if placement == "key" else {"v": [{"k": secret}]}
    data = {"normal": "usable", "data": [payload], "error": "returned"}
    args = {"query": json.dumps(payload) if serialized else [payload]}
    result = ToolOutcome.success(model_result=json.dumps(data) if serialized else data)
    before_args, before_result = copy.deepcopy(args), copy.deepcopy(result)

    register_secret_value(secret)
    try:
        started, completed = publish_previews(args, result)
    finally:
        discard_secret_value(secret)

    expected = {"[REDACTED]": "ok"} if placement == "key" else {"v": [{"k": "[REDACTED]"}]}
    started_value = json.loads(started["preview"])
    completed_value = json.loads(completed["preview"])
    assert started_value == expected, "primary preview reconstructs an escaped registered value"
    assert completed_value == {"normal": "usable", "data": [expected], "error": "returned"}, \
        "completed preview reconstructs an escaped registered value"
    assert completed["error"] is True
    assert args == before_args and result == before_result
    assert data == {"normal": "usable", "data": [payload], "error": "returned"}
    assert "probe" not in json.dumps((started_value, completed_value))


@pytest.mark.parametrize("secret", SECRETS, ids=["newline", "quote", "backslash"])
@pytest.mark.parametrize("serialized", [False, True], ids=["structured", "json-string"])
def test_structured_tool_secret_is_scrubbed_before_both_preview_cut_boundaries(secret, serialized):
    # JSON's nested prefix is 14 characters, putting the credential at position 31/491.
    primary = {"q": [{"v": "x" * 17 + secret + " tail" * 10}]}
    returned = {"q": [{"v": "y" * 477 + secret + " tail" * 10}]}
    args = {"query": json.dumps(primary) if serialized else [primary]}
    result = ToolOutcome.success(model_result=json.dumps(returned) if serialized else returned)
    before = copy.deepcopy((args, result))

    register_secret_value(secret)
    try:
        started, completed = publish_previews(args, result)
    finally:
        discard_secret_value(secret)

    assert len(started["preview"]) == 40 and len(completed["preview"]) == 500
    assert started["preview"].endswith("...") and completed["preview"].endswith("...")
    assert "probe" not in started["preview"] + completed["preview"], "a cut exposed a credential prefix"
    assert completed["error"] is False
    assert (args, result) == before
