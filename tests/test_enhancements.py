"""Next round item f — propose_enhancement and the platform's shared list.

The owner's decisions on 0d6a53d, item 5: "one platform-level list shared across clients, per
HE SYSTEM-DESIGN UD-02 and §10. The client brain requests; the platform prepares. The
workspace keeps the request in the client's words. The shared list holds only the generic gap
(no client text, names or data) and how many workspaces asked for it."

Attack-asserting: the client's words, names and data never reach the shared store; a gap
outside the closed set, a request with no supported alternative, or one that does not trace
to the client's current statements REFUSES and writes nothing; a workspace is counted once
per gap.
"""

from __future__ import annotations

import json
import sqlite3
import threading

import pytest

from brain.facts import enhancement_gaps
from brain.prompt import render_system_prompt
from brain.ext.enhancements import EnhancementError, EnhancementList, known_gaps
from brain.ext.workspace import WorkspaceStore
from agentogami.testing.brain_pending_ports import ProposeEnhancement
from tests.legacy_brain_names import names as legacy_tool_names
from tests.native_brain import Conversation

# client words, names and data that must never reach the shared list
CANARIES = ("Rosewood Dental", "Dr. Amara Okafor", "555-0147", "ACME-PORTAL-7781",
            "reminders the evening before", "patient recall list")
NEEDS = [f"send {CANARIES[4]} to the {CANARIES[5]} of {CANARIES[0]}",
         f"use {CANARIES[1]}'s login {CANARIES[3]} for the supplier portal",
         "assumed: the clinic works weekdays only",
         f"send reminders by text to {CANARIES[2]} (supersedes: S1)"]


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces")


def _brain(store, version="v0", prompt_version="p8"):
    """A workspace whose needs are recorded (the native record fold, written as the document tool writes them) and the
    enhancement tool the brain of `version` was sent."""
    ws = store.create()
    conv = Conversation()
    out = conv.record("record_needs", {"statements": "\n".join(NEEDS)})
    assert not out.startswith("REFUSED"), out
    store.write_file(ws, "needs/user-needs.md", conv.state.needs + "\n", "brain")
    return ws, ProposeEnhancement(store, ws, legacy_tool_names(version, prompt_version))


def _ask(tools, **over) -> str:
    args = {"need_ids": "S4", "gap": "card:proactive_triggers",
            "why_not": f"nothing runs on a schedule, so no {CANARIES[4]}",
            "smallest_build": f"a scheduler that wakes the agent for {CANARIES[0]}",
            "alternative": f"the agent drafts the reminder text for {CANARIES[1]} to send"}
    return tools(**{**args, **over})


def _enh_md(store, ws) -> str:
    p = store._find(ws) / "needs" / "enhancements.md"
    return p.read_text(encoding="utf-8") if p.is_file() else ""


def _events(store, ws, kind) -> list[dict]:
    p = store._find(ws) / "events.jsonl"
    return [e for e in (json.loads(x) for x in p.read_text(encoding="utf-8").splitlines())
            if e["type"] == kind] if p.is_file() else []


def _shared(store) -> list[dict]:
    return EnhancementList(store.root / ".platform").counts()


def _shared_bytes(store) -> bytes:
    plat = store.root / ".platform"
    return b"".join(p.read_bytes() for p in sorted(plat.glob("enhancements.sqlite3*")))


# --------------------------------------------------------------------------- #
# the request: the workspace keeps the client's words; the platform counts the gap
# --------------------------------------------------------------------------- #

def test_a_request_lands_in_the_workspace_in_the_client_s_words(store) -> None:
    ws, tools = _brain(store)
    out = _ask(tools)
    assert out.startswith("recorded E1"), out
    md = _enh_md(store, ws)
    assert "## E1 — schedules (proactive_triggers) is not running in this build" in md
    assert f"[S4] {NEEDS[3]}" in md                     # the client's own statement
    assert "gap: card:proactive_triggers" in md
    assert f"offered now: the agent drafts the reminder text for {CANARIES[1]}" in md
    (ev,) = _events(store, ws, "enhancement_proposed")
    assert ev["payload"] == {"id": "E1", "gap": "card:proactive_triggers",
                             "need_ids": ["S4"], "counted": True}


def test_the_shared_list_holds_only_the_gap_and_a_count(store) -> None:
    ws, tools = _brain(store)
    assert _ask(tools).startswith("recorded")
    assert _shared(store) == [{"gap": "card:proactive_triggers",
                               "description": known_gaps()["card:proactive_triggers"],
                               "workspaces": 1}]
    conn = sqlite3.connect(store.root / ".platform" / "enhancements.sqlite3")
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master")]
        cols = [r[1] for r in conn.execute("PRAGMA table_info(gaps)")]
    finally:
        conn.close()
    assert tables[0] == "gaps" and cols == ["gap", "description", "workspaces"]


def test_attack_no_client_word_name_or_datum_reaches_the_shared_store(store) -> None:
    ws, tools = _brain(store)
    for gap in ("card:proactive_triggers", "other", "documents:load"):
        assert _ask(tools, need_ids="S2,S4", gap=gap).startswith("recorded")
    raw = _shared_bytes(store)
    assert raw
    for canary in CANARIES + (ws, ws[3:]):
        assert canary.encode("utf-8") not in raw, canary
    for row in _shared(store):
        assert row["description"] == known_gaps()[row["gap"]]
    # and the workspace keeps every word the request carries (S1, replaced, is not cited)
    md = _enh_md(store, ws)
    for canary in CANARIES[:5]:
        assert canary in md, canary
    assert CANARIES[5] not in md


def test_a_workspace_is_counted_once_per_gap(store) -> None:
    ws, tools = _brain(store)
    assert "counted" in _ask(tools)
    second = _ask(tools, need_ids="S2")
    assert second.startswith("recorded E2") and "already counted" in second
    assert _shared(store)[0]["workspaces"] == 1
    assert [e["payload"]["counted"] for e in _events(store, ws, "enhancement_proposed")] == \
        [True, False]
    _, other = _brain(store)
    assert _ask(other).startswith("recorded E1")
    assert _shared(store)[0]["workspaces"] == 2


def test_a_new_tool_set_for_the_same_workspace_does_not_count_it_again(store) -> None:
    ws, tools = _brain(store)
    _ask(tools)
    again = ProposeEnhancement(store, ws, legacy_tool_names("v0", "p8"))
    assert "already counted" in _ask(again)
    assert _shared(store)[0]["workspaces"] == 1


def test_parallel_requests_from_one_workspace_count_once(store) -> None:
    ws, tools = _brain(store)
    barrier = threading.Barrier(4)
    outs = []

    def go():
        barrier.wait()
        outs.append(_ask(tools))
    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert all(o.startswith("recorded") for o in outs)
    assert _shared(store)[0]["workspaces"] == 1
    assert sum(e["payload"]["counted"] for e in _events(store, ws, "enhancement_proposed")) == 1


# --------------------------------------------------------------------------- #
# refusals — nothing written anywhere
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("over, why", [
    ({"need_ids": ""}, "the ids of the client's statements"),
    ({"need_ids": "S9"}, "S9 is not in the client's needs list"),
    ({"need_ids": "S1"}, "S1 was replaced by S4"),
    ({"need_ids": "S3"}, "S3 is an assumption"),
    ({"gap": "Rosewood Dental supplier portal"}, "not a gap this platform lists"),
    ({"gap": "card:skills"}, "not a gap this platform lists"),
    ({"alternative": "  "}, "first offer what this build can do now"),
    ({"why_not": ""}, "why this build cannot"),
    ({"smallest_build": ""}, "the smallest build"),
])
def test_attack_a_bad_request_is_refused_and_nothing_written(store, over, why) -> None:
    ws, tools = _brain(store)
    out = _ask(tools, **over)
    assert out.startswith("REFUSED") and why in out and "Nothing was written" in out
    assert _enh_md(store, ws) == ""
    assert _events(store, ws, "enhancement_proposed") == []
    assert not (store.root / ".platform" / "enhancements.sqlite3").exists()


def test_the_gaps_follow_the_tools_this_brain_is_sent(store) -> None:
    ws, v2 = _brain(store, "v2")           # v2 has the connection tools
    out = _ask(v2, gap="connections")
    assert out.startswith("REFUSED") and "not a gap this platform lists" in out
    assert _ask(v2, gap="channels:outbound").startswith("recorded")
    _, v0 = _brain(store)
    assert _ask(v0, gap="connections").startswith("recorded")


def test_the_tool_lists_its_gaps_as_a_closed_set(store) -> None:
    for version in ("v0", "v1", "v2"):
        names = frozenset(legacy_tool_names(version, "p8"))
        _, tool = _brain(store, version)
        assert tool.gap_enum == sorted(enhancement_gaps(names | {"propose_enhancement"}))
        flat = " ".join(tool.description.split())
        for key, desc in enhancement_gaps(names | {"propose_enhancement"}).items():
            assert f"{key} ({desc})" in flat
        assert "never the client's words" in flat


def test_the_store_refuses_a_gap_outside_the_closed_set(tmp_path) -> None:
    lst = EnhancementList(tmp_path)
    with pytest.raises(EnhancementError):
        lst.count("Rosewood Dental")
    assert not (tmp_path / "enhancements.sqlite3").exists()
    lst.count("other")
    assert lst.counts() == [{"gap": "other", "description": known_gaps()["other"],
                             "workspaces": 1}]


# --------------------------------------------------------------------------- #
# versions and the prompt
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("version", ["v0", "v1", "v2", "v3"])
def test_p8_sends_it_in_every_version_and_the_prompt_advises_it(store, version) -> None:
    names = legacy_tool_names(version, "p8")
    assert "propose_enhancement" in names
    text = " ".join(render_system_prompt(stage="understand", version=version,
                                         tools=names).split())
    assert "propose_enhancement: when this build cannot meet a need, first offer what it " \
           "can do now" in text
    assert "a propose_enhancement request" in text
