"""Owner report 2026-11-01 ratchet: Studio's documents-card hand-off is plain words (no tool names in the client's mouth), so the e2e_a
scripted designer must still route it into its ingest flow (first call `get_page_selection`), in English and Persian, from the very
strings Studio sends (ui/src/i18n/messages/agent.{en,fa}.json `knowledge.handoff.document`). Offline: the gateway is imported, never run."""
import importlib.util
import json
from pathlib import Path

import pytest

# Loaded at collection, as the gateway's own import: a test run earlier in the same process may drop pydantic modules from sys.modules,
# and the gateway's pydantic-ai import would then fail on a fresh generic model.
import agentogami.testing.census.models  # noqa: F401

ROOT = Path(__file__).resolve().parents[1]


def _gateway():
    spec = importlib.util.spec_from_file_location("e2e_a_gateway_under_test", ROOT / "tests_e2e" / "e2e_a" / "gateway.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("lang", ["en", "fa"])
def test_the_plain_words_document_handoff_starts_the_scripted_ingest(lang):
    text = json.loads((ROOT / "ui" / "src" / "i18n" / "messages" / f"agent.{lang}.json").read_text(encoding="utf-8"))["knowledge.handoff.document"]
    assert "ingest_" not in text and "get_page_selection" not in text
    gateway = _gateway()
    reply, flow, step = gateway.designer_reply({"messages": [{"role": "user", "content": [{"type": "text", "text": text}]}]})
    assert (flow, step) == ("ingest", "get_page_selection")
    assert isinstance(reply, gateway.ToolCall) and reply.name == "get_page_selection"


def test_lib_ts_sends_the_studio_wording():
    """The e2e_a helper's API hand-offs (lib.ts) use the same plain words, so its edge journeys ingest too."""
    lib = (ROOT / "tests_e2e" / "e2e_a" / "lib.ts").read_text(encoding="utf-8")
    assert "use get_page_selection" not in lib
    gateway = _gateway()
    checked = 0
    for line in lib.splitlines():
        if "this.send(ws, 'I uploaded" in line:
            sent = line.split("this.send(ws, '", 1)[1].split("');", 1)[0]
            assert gateway._document_handoff(sent.lower()), sent
            checked += 1
    assert checked >= 2, "lib.ts's document hand-offs (ingest and ingestMany) were not found; update this test with them"
