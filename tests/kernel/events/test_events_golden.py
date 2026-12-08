"""T02.20, the event goldens (work item 02.20; spec 01 section 4.2): one redacted envelope per
`EventType` member, written by `event_golden_writer.py`. A change to the envelope, the redaction or a
payload schema cannot land without the goldens changing in the same commit; each golden reads back as an
`Event` and renders to the same bytes. The database round trip is
`test_events_outbox.py::test_event_payload_redacted_and_golden_roundtrip`.
"""

from __future__ import annotations

import event_golden_writer as writer
from agentogami.contracts import Event, EventType


def test_event_goldens_are_current_redacted_and_read_back_as_events() -> None:
    assert writer.check() == [], f"run `{writer.REGENERATE}`"
    assert sorted(writer.expected_files()) == sorted(writer.file_name(t) for t in EventType)
    for event_type in EventType:
        text = (writer.GOLDEN_DIR / writer.file_name(event_type)).read_text(encoding="utf-8")
        event = Event.model_validate_json(text)
        assert (event.type, event.schema_version) == (event_type, 1)
        assert writer.render(event) == text
        assert "sk-ant-" not in text and "AKIA" not in text and "<secret>" not in text
        # An open payload carries secret-shaped examples that the golden shows redacted; a pinned type's
        # payload (`PINNED_PAYLOADS`) is its emitter's own fields, which hold nothing to redact.
        assert ("[REDACTED]" in text) == (event_type not in writer.PINNED_PAYLOADS), event_type
