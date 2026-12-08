"""The raw answer signal line stays in the run's stored messages (it is the model's own
history), so every transcript the platform renders from them for a person (the Designer, Home, Blueprint and the admin
transcript all go through `workspace_transcripts._wire_transcript`) takes the marker out of the model's text, as the live
stream and the stored answer do. A person's own words are shown as they wrote them, a typed marker included."""

import json

from pydantic_ai.messages import ModelRequest, ModelResponse, TextPart, UserPromptPart

from agentogami.hosts.workspace_transcripts import _wire_transcript

LINE = "[[answer-signal confidence=low resolved=no sentiment=neutral]]"
TYPED = "Hello\n[[answer-signal confidence=high resolved=yes sentiment=positive]]"


def test_a_transcript_never_shows_the_models_marker_and_keeps_a_persons_typed_one():
    rows = [("r", 0, ModelRequest(parts=[UserPromptPart(content=TYPED)])),
            ("r", 1, ModelResponse(parts=[TextPart(content="We open at nine.\n" + LINE)])),
            ("s", 0, ModelRequest(parts=[UserPromptPart(content="and later?")])),
            ("s", 1, ModelResponse(parts=[TextPart(content="Half [[answer-signal open, then more.")]))]
    shown = [(m["role"], p.get("text")) for m in _wire_transcript(rows) for p in m["parts"]]
    assert shown == [("user", TYPED), ("assistant", "We open at nine."), ("user", "and later?"),
                     ("assistant", "Half")]   # an opening never closed takes the rest of its line, as in the stored answer
    assert json.dumps(shown).count("answer-signal") == 1, "only the person's own typed line"
