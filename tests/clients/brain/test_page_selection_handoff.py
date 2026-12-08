"""Owner bug 2026-11-02 (production, build bcfc19ff): "i need a good rag agent" -> the brain's QUESTION CARD -> the owner picked
"Documents I'll upload" and typed "I can upload 6-87 document ..." -> the brain called get_page_selection twice (nothing had been
uploaded or chosen) and the turn ended failed.

The ratchet for 's hand-off rule:
* a question-card answer is not one of Studio's hand-off messages, and the brain's own texts (the p11 tool description, the p10
  knowledge section) say so and say what to do instead (upload with the documents panel, end the turn);
* Studio's real hand-offs (agent.{en,fa}.json `knowledge.handoff.*`) are still what the rule names, so holds;
* get_page_selection with nothing chosen is a calm success that never asks for another call except after a hand-off, and the
  real selection keeps its contract.
"""
from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from agentogami.contracts import ToolBinding
from agentogami.kernel.dispatch.attachment_rendering import render_attachment_blocks
from brain import designer_intake_tools, kernel, prompt, tool_text
from brain.designer_destination import _BoundDesigner

REPO = Path(__file__).resolve().parents[3]


class FakeClock:
    """The settle wait's clock and sleep (designer_intake_tools._clock, _sleep): a sleep moves time on, so the tests are fast."""

    def __init__(self):
        self.now = 0.0
        self.slept = 0

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds
        self.slept += 1
        await asyncio.sleep(0)      # yield, as the real sleep does, so a parallel call can run meanwhile


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    fake = FakeClock()
    monkeypatch.setattr(designer_intake_tools, "_clock", fake)
    monkeypatch.setattr(designer_intake_tools, "_sleep", fake.sleep)
    return fake

# The owner's exact turn, joined as Studio joins a question-card answer (ui/src/components/TerminalQuestions.tsx `combined`: a
# question's chosen choices and its free text with ", ", the questions with "\n"). The production message the owner reported,
# "Documents I'll upload\nI dont know ...", is the two-question form (where it should answer from; what the agent is for).
CHOICE_EN, WORDS_EN = "Documents I'll upload", "I dont know , I can upload 6-87 document adn you read themadn build the system for me ok?"
CHOICE_FA, WORDS_FA = "سندهایی که بارگذاری می‌کنم", "نمی‌دانم، می‌توانم ۶ تا ۸۷ سند بارگذاری کنم و تو آن‌ها را بخوانی و سیستم را برایم بسازی، باشه؟"


def _combined(*answers: tuple[list[str], str]) -> str:
    """TerminalQuestions.tsx `combined`, in Python."""
    return "\n".join(", ".join([*selected, *([free.strip()] if free.strip() else [])]) for selected, free in answers)


OWNER_ANSWERS = {
    "en-one-question": _combined(([CHOICE_EN], WORDS_EN)),
    "en-two-questions": _combined(([CHOICE_EN], ""), ([], WORDS_EN)),
    "fa-one-question": _combined(([CHOICE_FA], WORDS_FA)),
    "fa-two-questions": _combined(([CHOICE_FA], ""), ([], WORDS_FA)),
}
assert OWNER_ANSWERS["en-two-questions"] == f"{CHOICE_EN}\n{WORDS_EN}"      # byte for byte the message the owner reported


def _flat(text: str) -> str:
    return " ".join(text.split())


def _studio(lang: str) -> dict:
    return json.loads((REPO / "ui" / "src" / "i18n" / "messages" / f"agent.{lang}.json").read_text(encoding="utf-8"))


def _p11_description() -> str:
    return _flat(tool_text.P11_DESCRIPTIONS["get_page_selection"])


def _ui(file: str, lang: str, key: str, fallback: str) -> str:
    """Studio's own string from ui/src/i18n/messages/<file>.<lang>.json when the key is there, else `fallback`, the exact text
    the parallel UI branch ships (its keys reach this branch only at the merge). After the merge a UI wording change is caught
    here: the brain's text must follow it. No skip either way."""
    messages = json.loads((REPO / "ui" / "src" / "i18n" / "messages" / f"{file}.{lang}.json").read_text(encoding="utf-8"))
    return messages.get(key, fallback)


# Several files from the Documents panel send ONE hand-off: agent.{en,fa}.json `knowledge.handoff.documents`.
DOCUMENTS_EN = _ui("agent", "en", "knowledge.handoff.documents", "I uploaded {n} documents for my agent. Please read them.")
DOCUMENTS_FA = _ui("agent", "fa", "knowledge.handoff.documents", "من {n} سند را برای دستیارم بارگذاری کردم. لطفاً آن‌ها را بخوانید.")
# The chat's checkbox under attached files on the design page, ticked by default: run.{en,fa}.json `studio.addToKnowledge`.
CHAT_BOX_EN = _ui("run", "en", "studio.addToKnowledge", "Add to my agent's knowledge")
CHAT_BOX_FA = _ui("run", "fa", "studio.addToKnowledge", "به دانش دستیارم اضافه شود")


def _handoffs() -> dict[tuple[str, str], str]:
    """Every hand-off Studio sends, (lang, key) -> its template, with the upload branch's plural documents key."""
    found = {(lang, key): text for lang in ("en", "fa") for key, text in _studio(lang).items() if key.startswith("knowledge.handoff.")}
    found.setdefault(("en", "knowledge.handoff.documents"), DOCUMENTS_EN)
    found.setdefault(("fa", "knowledge.handoff.documents"), DOCUMENTS_FA)
    return found


# Each Studio hand-off (en, with its placeholder filled, singular and plural) and the words the p11 description and the p10 section
# name for it (the p11 text is the shorter one: it is in every request, inside the context budget).
_RULE = ("When the message contains Studio's hand-off sentence (after their words, before any files: they chose a page or pages "
         "on the card, uploaded one or more documents, or confirmed a removal), call it first")
_CASES = [("knowledge.handoff.pagesOne", {"n": 1}, "I chose 1 page of my website on the card", "chose a page or pages on the card",
           "chose a page or pages of their website on the card"),
          ("knowledge.handoff.pagesOther", {"n": 3}, "I chose 3 pages of my website on the card", "chose a page or pages on the card",
           "chose a page or pages of their website on the card"),
          ("knowledge.handoff.document", {}, "I uploaded a document for my agent", "uploaded one or more documents",
           "uploaded a document or several documents for their agent"),
          ("knowledge.handoff.documents", {"n": 3}, "I uploaded 3 documents for my agent", "uploaded one or more documents",
           "uploaded a document or several documents for their agent"),
          ("knowledge.handoff.remove", {"name": "menu.pdf"}, "I confirmed removing menu.pdf", "confirmed a removal",
           "confirmed removing a source")]


def _fill(text: str, values: dict) -> str:
    return re.sub(r"\{(\w+)\}", lambda match: str(values[match.group(1)]), text)


@pytest.mark.parametrize("key,values,sent,cue,p10_cue", _CASES, ids=[case[0].rsplit(".", 1)[1] for case in _CASES])
def test_studio_handoffs_are_what_the_rule_names_so_d479_still_reads_the_selection(key, values, sent, cue, p10_cue):
    """holds: each real hand-off Studio sends, singular and plural (pages and documents), says what the p11 description
    and the p10 section name as the hand-off, and both still say to call get_page_selection first for it. The Persian form has
    the same placeholders."""
    handoffs = _handoffs()
    assert _fill(handoffs[("en", key)], values).startswith(sent), key
    assert cue in _p11_description() and _RULE in _p11_description()
    assert p10_cue in _flat(prompt._KNOWLEDGE_P10)
    assert "call get_page_selection first, then ingest_pages, ingest_document (once per selection" in _flat(prompt._KNOWLEDGE_P10)
    fa = handoffs[("fa", key)]
    assert set(re.findall(r"\{\w+\}", fa)) == set(re.findall(r"\{\w+\}", handoffs[("en", key)])) and "get_page_selection" not in fa
    if values:      # the filled Persian form is still a hand-off the brain gets in plain words
        assert "{" not in _fill(fa, values)


def test_several_documents_are_ingested_each_once_before_any_search():
    """The Documents panel and the chat's ticked box send several files as ONE hand-off: one selection per file under one run.
    The brain ingests each selection once, all before it searches, then checks what came through."""
    description = _p11_description()
    assert "one per file or page set" in description
    assert "never whole: ingest every selection first, each once, then start from the site overview" in _p11_core()
    assert "ingest_document (once per selection; one file is one selection)" in _flat(prompt._KNOWLEDGE_P10)


@pytest.mark.parametrize("answer", list(OWNER_ANSWERS.values()), ids=list(OWNER_ANSWERS))
def test_the_owners_question_card_answer_is_not_a_handoff(answer):
    """The attack: the owner's card answer says they WILL upload; it is none of Studio's hand-off messages (en or fa, the plural
    documents one included), and the brain's texts tell it not to read selections for a question-card answer but to point at
    the upload and end the turn."""
    handoffs = [re.compile(re.sub(r"\\\{\w+\\\}", ".+?", re.escape(text))) for text in _handoffs().values()]
    assert len(handoffs) == 10
    assert not any(handoff.search(answer) for handoff in handoffs), answer
    assert "I uploaded a document for my agent" not in answer and "بارگذاری کردم" not in answer
    description = _p11_description()
    assert "An answer to your own question card is not a hand-off" in description
    knowledge = _flat(prompt._KNOWLEDGE_P10)
    assert ("An answer to your own question card is not a hand-off: a client who picks documents there has uploaded nothing, "
            "so do not call get_page_selection") in knowledge
    assert f"Ask them to {_flat(prompt.UPLOAD_PLACE_P10)}. Then end your turn." in knowledge   # p10's frozen words
    assert f"do not call it for one, and end your turn after you ask them to {_flat(tool_text.UPLOAD_PLACE)}." in description


def test_the_upload_place_the_brain_names_is_studios_own_label():
    """Production renders p11, whose static prompt never says where uploads go: the p11 description (and both empty notes) carry
    the place by Studio's real labels, English and Persian: the chat's "Attach files" with its knowledge box ticked (the
    Documents panel left the client's view), and that an unticked chat file is read but is not knowledge. A renamed label
    fails here. p10's frozen section keeps the words it ran with."""
    place = tool_text.UPLOAD_PLACE
    assert f'"{_ui("run", "en", "attach.button", "Attach files")}" ("{_ui("run", "fa", "attach.button", "پیوست فایل")}")' in place
    for lang in ("en", "fa"):
        assert f'"{_studio(lang)["knowledge.docs.title"]}"' not in place, (lang, "the Documents panel is no place in Talk")
    assert f'"{CHAT_BOX_EN}"' in place and f'"{CHAT_BOX_FA}"' in place
    assert f'"{CHAT_BOX_EN}" ("{CHAT_BOX_FA}") ticked (unticked, you only read it)' in _flat(place)
    assert "paperclip is not" not in place, "the flat 'a paperclip file is not knowledge' is no longer true"
    for text in (_p11_description(), _flat(designer_intake_tools.NOTHING_CHOSEN), _flat(designer_intake_tools.NOTHING_ARRIVED)):
        assert _flat(place) in text
    assert _flat(prompt.UPLOAD_PLACE_P10) in _flat(prompt._KNOWLEDGE_P10)


def test_the_p11_core_reads_a_large_mixed_language_document_set_mindfully():
    """Owner's real case: 8 long Persian and English reports (about 2 MB of text). The p11 core: (i) ingest every selection before
    searching, (ii) a few targeted searches per document, not a fixed small number in total, (iii) the agent's instructions
    grounded in what the documents cover, with a citation rule and a "say so" rule, (iv) the user's language, and searches in
    both languages."""
    core = _flat(prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names()))
    assert "never whole: ingest every selection first, each once, then start from the site overview and each ingest outline" in core  # (i)
    assert "search each document until you know what it covers (search_knowledge, fetch_passage)" in core                  # (ii)
    assert "3-5 representative passages" not in core
    # (iii) lives in the playbook the brain opens to write the instructions (context budget: the core is in every request)
    playbook = _flat((REPO / "clients" / "brain" / "skills" / "designing-agent-instructions" / "SKILL.md").read_text(encoding="utf-8"))
    assert ("An agent that answers from documents has instructions that name what they cover (topics, languages, document "
            "names), answer in the user's language, cite the document each answer comes from, and say so when the documents do "
            "not say.") in playbook
    assert "at most one search per language per document (mixed Persian and English: both)" in core                       # (iv)


def test_the_p10_docstring_says_the_same():
    """Under the p10 rollback the description is the body's own docstring: it carries the same rules."""
    binding = next(value for value in vars(kernel).values()
                   if isinstance(value, ToolBinding) and value.spec.name == "get_page_selection")
    body = binding.fn
    while hasattr(body, "__wrapped__"):
        body = body.__wrapped__
    source = _flat(inspect.getsource(body))      # describe() may have replaced the live docstring with the p11 text
    assert "An answer to your own question card is not a choice made here: do not call it for one" in source
    assert "Empty is not an error" in source and "ingest_document (once per selection)" in source


def _bound(rows, run_id):
    async def selections():
        return rows() if callable(rows) else rows
    return _BoundDesigner(destination=None, run_id=run_id, generation=1, selections=selections)


def _call(rows, run_id=None):
    bound = _bound(rows, run_id or f"r-{uuid.uuid4()}")
    action = SimpleNamespace(prepared=SimpleNamespace(args={}))       # no call key: the guards pass straight to the body
    outcome = asyncio.run(designer_intake_tools.get_page_selection.fn(action, SimpleNamespace(deps=bound)))
    return outcome, json.loads(outcome.model_result)


def test_nothing_chosen_is_a_calm_success_that_does_not_ask_to_be_called_again():
    """Nothing uploaded, nothing ticked: a success (never a failed read or a retry), the same shape as a real result, and a note
    that says it is not an error and allows one more call only after a hand-off."""
    outcome, body = _call([])
    assert outcome.kind.value == "success"
    assert body == {"selections": [], "untrusted": True, "note": designer_intake_tools.NOTHING_CHOSEN}
    note = body["note"]
    assert "This is not an error." in note
    assert ("If the client's message was a hand-off (they chose a page or pages on the card, uploaded documents or confirmed "
            "removing a source), their choice may still be arriving: call this once more. Otherwise do not call it again.") in note
    assert note.endswith("Then end your turn.") and "((" not in note and "chose pages on the card" not in note
    # the attack: the old note told the model to call again unconditionally, which is the loop the owner saw
    assert "Call this once more;" not in note and "if still empty" not in note


def test_a_selection_that_is_not_this_runs_kind_or_has_no_source_is_still_nothing():
    """A document or removal row without a source offers nothing to read: the calm empty result, not a half selection."""
    _, body = _call([{"job_id": "j1", "index_name": "client-knowledge", "selection": {"kind": "document", "sources": []}},
                     {"job_id": "j2", "index_name": "client-knowledge", "selection": {"kind": "remove", "sources": []}}])
    assert body["selections"] == [] and body["note"] == designer_intake_tools.NOTHING_CHOSEN


def test_the_real_selection_keeps_its_contract():
    """After a real upload the selection comes back exactly as before (id, index, artifact) with the read-once note."""
    outcome, body = _call([{"job_id": "j1", "index_name": "client-knowledge",
                            "selection": {"kind": "document", "sources": ["art-1"]}}])
    assert outcome.kind.value == "success"
    assert body["selections"] == [{"selection": "j1", "index": "client-knowledge", "kind": "document", "artifact_id": "art-1"}]
    assert body["note"] == designer_intake_tools.FOUND
    assert body["note"] == ("Use exactly these. Read every selection returned here once. A selection marked moves_to_current_index "
                            "holds a document that is in an older index: it is not yet in the current one, so it must be read now "
                            "even if it is the same file. If the client's message named more documents than were returned here, read "
                            "once more after ingesting these.")
    assert "Reading costs money" not in body["note"], "run_e491d96c read this as leave a same-content file alone"


def test_a_re_upload_that_moves_a_document_to_the_current_index_is_marked_and_a_plain_one_is_not():
    """production run_e491d96c: six re-uploaded files stayed `selected`. The host's flag reaches the brain, per selection."""
    _, body = _call([{"job_id": "j1", "index_name": "client-knowledge-m3", "moves_to_current_index": True,
                      "selection": {"kind": "document", "sources": ["art-1"]}},
                     {"job_id": "j2", "index_name": "client-knowledge-m3",
                      "selection": {"kind": "document", "sources": ["art-2"]}}])
    assert body["selections"] == [
        {"selection": "j1", "index": "client-knowledge-m3", "kind": "document", "artifact_id": "art-1", "moves_to_current_index": True},
        {"selection": "j2", "index": "client-knowledge-m3", "kind": "document", "artifact_id": "art-2"}]


@pytest.mark.parametrize("reads", [2, 3])
def test_the_second_empty_read_of_a_run_is_final(reads):
    """Review of bfb7a484 (the loop): the first empty read may allow one more call (a hand-off's choice still arriving); every
    later empty read of the same run says nothing arrived and not to call again, in words that fit a client who never used a
    card. Another run starts again at the first note."""
    run = f"r-{uuid.uuid4()}"
    notes = [_call([], run)[1]["note"] for _ in range(reads)]
    assert notes[0] == designer_intake_tools.NOTHING_CHOSEN
    assert notes[1:] == [designer_intake_tools.NOTHING_ARRIVED] * (reads - 1)
    final = designer_intake_tools.NOTHING_ARRIVED
    assert final.startswith("Nothing arrived for this run. Do not call this again this turn. Tell the client their files or "
                            "pages did not come through, and how to add them")
    assert "once more" not in final and "press the button on the card again" not in final
    assert _call([])[1]["note"] == designer_intake_tools.NOTHING_CHOSEN          # a fresh run


# -- through the guarded dispatch path (brain/guards.py `guarded`, which counts the turn by `prepared.call_key`) --------------
def _act(run_id, call_id):
    return SimpleNamespace(prepared=SimpleNamespace(call_key=(run_id, call_id), tool="get_page_selection", args={}),
                           idempotency_key=f"op-{run_id}-{call_id}", generation=1)


def _dispatched(bound, run_id, call_id):
    outcome = asyncio.run(designer_intake_tools.get_page_selection.fn(_act(run_id, call_id), SimpleNamespace(deps=bound)))
    return json.loads(outcome.model_result)["note"]


def test_two_empty_reads_and_a_replay_through_the_guard():
    """Two distinct calls: the first note, then the final one. A replay of the first call (a resume or a lost response: the same
    call id) is not counted again and gets its own first note back; a third call is still final."""
    run = f"r-{uuid.uuid4()}"
    bound = _bound([], run)
    first = _dispatched(bound, run, "call-1")
    second = _dispatched(bound, run, "call-2")
    replay = _dispatched(bound, run, "call-1")
    third = _dispatched(bound, run, "call-3")
    assert first == designer_intake_tools.NOTHING_CHOSEN
    assert second == third == designer_intake_tools.NOTHING_ARRIVED
    assert replay == first, "a replayed call is not a new empty read"
    again = _dispatched(bound, run, "call-2")
    assert again == designer_intake_tools.NOTHING_ARRIVED


def test_a_read_after_the_selection_was_returned_says_it_was_returned_not_nothing():
    """Once this run's selection came back, the ingest claims it and a later read is empty: the note says the selection was
    already returned above, never that nothing arrived or that the client should upload again. A new run starts afresh."""
    run = f"r-{uuid.uuid4()}"
    rows = [[{"job_id": "j1", "index_name": "client-knowledge", "selection": {"kind": "document", "sources": ["art-1"]}},
             {"job_id": "j2", "index_name": "client-knowledge", "selection": {"kind": "document", "sources": ["art-2"]}}]]
    bound = _bound(lambda: rows[0], run)
    returned = asyncio.run(designer_intake_tools.get_page_selection.fn(_act(run, "call-1"), SimpleNamespace(deps=bound)))
    assert [item["artifact_id"] for item in json.loads(returned.model_result)["selections"]] == ["art-1", "art-2"]
    rows[0] = []        # both claimed by their ingest
    note = _dispatched(bound, run, "call-2")
    assert note == designer_intake_tools.ALREADY_RETURNED
    assert note == "The selection was already returned above in this run; use it, do not ask the client to upload again."
    fresh = f"r-{uuid.uuid4()}"
    assert _dispatched(_bound([], fresh), fresh, "call-1") == designer_intake_tools.NOTHING_CHOSEN



# -- review round 3 -------------------------------------------------------------------------------------------------------
def test_the_handoff_is_found_where_the_real_prompt_puts_it_before_the_attachments():
    """The brain's prompt is `run.input + "\n\n" + attachment blocks` (kernel/runtime/lifecycle.py, the run's first prompt), so
    on the chat-tick path the hand-off sentence ends the client's own words and the attached files follow it. The rule says the
    message CONTAINS the hand-off, never that it ends with it."""
    words = "Here are our two annual reports. " + _fill(DOCUMENTS_EN, {"n": 2})
    catalog = SimpleNamespace(name="report-2025.pdf", tokens=40, artifact_ref="art-1", converter_version="1")
    shown = words + "\n\n" + render_attachment_blocks([(catalog, "Revenue grew 12% in 2025.")], 200_000)
    template = re.compile(re.sub(r"\\\{\w+\\\}", ".+?", re.escape(DOCUMENTS_EN)))
    assert template.search(shown) and not template.search(shown[-200:]), "the hand-off is inside the prompt, before the files"
    assert "Attachment: report-2025.pdf" in shown[shown.index("Please read them."):]
    assert "contains Studio's hand-off sentence (after their words, before any files:" in _p11_description()
    assert "contains Studio's hand-off sentence (at the end of the client's own words; attached files may follow" in _flat(prompt._KNOWLEDGE_P10)
    for text in (_p11_description(), _flat(prompt._KNOWLEDGE_P10)):
        assert "is or ends with" not in text


def test_the_knowledge_searches_are_capped_in_the_prompt():
    """The knowledge tools are capability tools the brain's 24-call guard does not count, so the p11 core caps the searches:
    one per language per document, about 16 in all for a large set, ingest first, and finish the map and report near the limits."""
    core = _flat(prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names()))
    assert ("at most one search per language per document (mixed Persian and English: both), about 16 in all; near your "
            "limits, finish the map and report.") in core
    assert core.index("ingest every selection first") < core.index("at most one search per language per document")


def _doc_row(job, artifact):
    return {"job_id": job, "index_name": "client-knowledge", "selection": {"kind": "document", "sources": [artifact]}}


def _arriving(clock, schedule):
    """A selections reader: each (time, row) is offered once the fake clock reaches its time."""
    return lambda: [row for at, row in schedule if clock.now >= at]


def test_eight_selections_posted_over_two_seconds_all_come_back_in_one_read(clock):
    """Studio starts the run, then posts eight files' selections over 2 s: the first read waits for them (a fresh read every
    0.25 s, until none new for 1.5 s) and returns all eight, well under the 6 s cap."""
    run = f"r-{uuid.uuid4()}"
    schedule = [(0.25 * n, _doc_row(f"j{n}", f"art-{n}")) for n in range(1, 9)]       # the last at 2.0 s
    bound = _bound(_arriving(clock, schedule), run)
    outcome = asyncio.run(designer_intake_tools.get_page_selection.fn(_act(run, "call-1"), SimpleNamespace(deps=bound)))
    body = json.loads(outcome.model_result)
    assert [item["artifact_id"] for item in body["selections"]] == [f"art-{n}" for n in range(1, 9)]
    assert body["note"] == designer_intake_tools.FOUND
    assert 3.5 <= clock.now < designer_intake_tools.SETTLE_CAP_S, clock.now          # 2.0 s + 1.5 s quiet


def test_a_selection_arriving_during_the_wait_or_after_the_answer_is_returned_never_orphaned(clock):
    """Rows that come while a read waits are in its answer; a row that comes after the answer is returned by the next read
    (it is new), never refused with ALREADY_RETURNED; a read with nothing new says ALREADY_RETURNED without waiting."""
    run = f"r-{uuid.uuid4()}"
    schedule = [(0.0, _doc_row("j1", "art-1")), (1.0, _doc_row("j2", "art-2")), (20.0, _doc_row("j3", "art-3"))]
    bound = _bound(_arriving(clock, schedule), run)
    first = _dispatched_body(bound, run, "call-1")
    assert [item["artifact_id"] for item in first["selections"]] == ["art-1", "art-2"]     # j2 arrived during the wait
    clock.now = 25.0
    later = _dispatched_body(bound, run, "call-2")
    assert [item["artifact_id"] for item in later["selections"]] == ["art-3"] and later["note"] == designer_intake_tools.FOUND
    before = clock.now
    again = _dispatched_body(bound, run, "call-3")
    assert again["selections"] == [] and again["note"] == designer_intake_tools.ALREADY_RETURNED
    assert clock.now == before, "nothing new: no wait"


def test_no_selection_ever_waits_the_cap_once_then_the_next_read_is_final_at_once(clock):
    """Nothing is ever posted: the run's first read waits at most 6 s (the cap) and says NOTHING_CHOSEN; the next read does not
    wait and says NOTHING_ARRIVED. The wait sleeps (asyncio.sleep in production), never blocks the loop."""
    run = f"r-{uuid.uuid4()}"
    bound = _bound([], run)
    assert _dispatched(bound, run, "call-1") == designer_intake_tools.NOTHING_CHOSEN
    assert designer_intake_tools.SETTLE_CAP_S <= clock.now < designer_intake_tools.SETTLE_CAP_S + 0.5, clock.now
    assert clock.slept == int(designer_intake_tools.SETTLE_CAP_S / designer_intake_tools.SETTLE_POLL_S)
    waited = clock.now
    assert _dispatched(bound, run, "call-2") == designer_intake_tools.NOTHING_ARRIVED
    assert clock.now == waited


def test_the_wait_yields_to_the_event_loop(monkeypatch):
    """With the real clock and asyncio.sleep (short timings for the test), another task posts the selection while the read
    waits, and the read returns it: the wait never blocks the loop, and each pass reads afresh."""
    import time
    monkeypatch.setattr(designer_intake_tools, "_clock", time.monotonic)
    monkeypatch.setattr(designer_intake_tools, "_sleep", asyncio.sleep)
    monkeypatch.setattr(designer_intake_tools, "SETTLE_POLL_S", 0.01)
    monkeypatch.setattr(designer_intake_tools, "SETTLE_QUIET_S", 0.05)
    monkeypatch.setattr(designer_intake_tools, "SETTLE_CAP_S", 1.0)
    run, posted = f"r-{uuid.uuid4()}", []
    bound = _bound(lambda: list(posted), run)

    async def scenario():
        async def studio():
            await asyncio.sleep(0.03)
            posted.append(_doc_row("j1", "art-1"))
        poster = asyncio.create_task(studio())
        outcome = await designer_intake_tools.get_page_selection.fn(_act(run, "call-1"), SimpleNamespace(deps=bound))
        await poster
        return json.loads(outcome.model_result)
    body = asyncio.run(scenario())
    assert [item["artifact_id"] for item in body["selections"]] == ["art-1"]
    source = inspect.getsource(designer_intake_tools)
    assert "_sleep = asyncio.sleep" in source and "_clock = time.monotonic" in source


def _dispatched_body(bound, run_id, call_id):
    outcome = asyncio.run(designer_intake_tools.get_page_selection.fn(_act(run_id, call_id), SimpleNamespace(deps=bound)))
    return json.loads(outcome.model_result)


# -- review round 4: two calls of one model response ------------------------------------------------------------------------
def _together(bound, run_id, *call_ids):
    async def both():
        return await asyncio.gather(*(designer_intake_tools.get_page_selection.fn(_act(run_id, call), SimpleNamespace(deps=bound))
                                      for call in call_ids))
    return [json.loads(outcome.model_result) for outcome in asyncio.run(both())]


def test_two_parallel_reads_never_return_the_same_selections(clock):
    """Two get_page_selection calls in one response run one after the other per run: the first waits and returns the three
    selections, the second gets only what is new (nothing), so ALREADY_RETURNED, and does not wait again."""
    run = f"r-{uuid.uuid4()}"
    bound = _bound([_doc_row(f"j{n}", f"art-{n}") for n in (1, 2, 3)], run)
    first, second = _together(bound, run, "call-1", "call-2")
    assert [item["artifact_id"] for item in first["selections"]] == ["art-1", "art-2", "art-3"] and first["note"] == designer_intake_tools.FOUND
    assert second == {"selections": [], "untrusted": True, "note": designer_intake_tools.ALREADY_RETURNED}
    assert clock.now == designer_intake_tools.SETTLE_QUIET_S, "only the first call waited"


def test_two_parallel_reads_of_nothing_wait_once_and_the_second_is_final(clock):
    """Nothing is posted: the first call waits the cap and says NOTHING_CHOSEN; the parallel second one, after it, says
    NOTHING_ARRIVED without a second wait."""
    run = f"r-{uuid.uuid4()}"
    bound = _bound([], run)
    first, second = _together(bound, run, "call-1", "call-2")
    assert first["note"] == designer_intake_tools.NOTHING_CHOSEN and second["note"] == designer_intake_tools.NOTHING_ARRIVED
    assert clock.now == designer_intake_tools.SETTLE_CAP_S


def test_a_parallel_read_returns_a_selection_that_arrived_while_it_waited_for_the_lock(clock):
    """The second call gets what is new: a selection posted once the first call's answer was settled (while the second waited
    for the lock) is returned to the second call only, never to both and never lost."""
    run = f"r-{uuid.uuid4()}"

    def rows():     # j2 is posted the moment the first answer has taken j1
        answered = run in designer_intake_tools._RUNS and "j1" in designer_intake_tools._RUNS[run].returned
        return [_doc_row("j1", "art-1"), *([_doc_row("j2", "art-2")] if answered else [])]
    first, second = _together(_bound(rows, run), run, "call-1", "call-2")
    assert [item["artifact_id"] for item in first["selections"]] == ["art-1"]
    assert [item["artifact_id"] for item in second["selections"]] == ["art-2"] and second["note"] == designer_intake_tools.FOUND


def test_the_brain_says_files_are_added_in_batches_and_names_no_number_of_files():
    """Live run 2026-11-03 (Stack 1): a client with 6-87 documents was told to upload them all in one go, but one add has a limit
   . Production 2026-11-08: the brain told a client "up to 4 files" while Studio's box said "Up to 8 files" for that
    account. The brain's text is static and cannot know the account's limit, so it names none and points at Studio's own box; it
    still says more documents go in batches, each read when added, and that the agent is built once all are in. It is in every
    text that names the upload doors (the p11 description the live brain reads, the p10 section and both empty notes)."""
    batches = "Studio shows how many files one add takes; more in batches, each read when added; build once all are in"
    assert batches in _flat(tool_text.UPLOAD_PLACE) and batches in _flat(prompt.UPLOAD_PLACE_P10)
    for text in (_p11_description(), _flat(prompt._KNOWLEDGE_P10), _flat(designer_intake_tools.NOTHING_CHOSEN),
                 _flat(designer_intake_tools.NOTHING_ARRIVED)):
        assert batches in text
        assert "in one go" not in text and "all at once" not in text
        assert not re.search(r"\b(4|8|four|eight) files\b|paid or admin", text), "a number of files here is wrong for some accounts"


# -- live run 2026-11-03: the self-test's end ------------------------------------------------------------------------------
# Studio's notice when a self-test finishes, run.{en,fa}.json: the message its button sends (`studio.selfTestHandoff`) and the
# button's label (`studio.selfTestContinue`).
CONTINUE_EN = _ui("run", "en", "studio.selfTestHandoff", "The self-test has finished. Please continue.")
CONTINUE_FA = _ui("run", "fa", "studio.selfTestHandoff", "خودآزمایی تمام شد. لطفاً ادامه دهید.")
BUTTON_EN = _ui("run", "en", "studio.selfTestContinue", "Continue with the designer")
BUTTON_FA = _ui("run", "fa", "studio.selfTestContinue", "ادامه با طراح")


def _p11_core() -> str:
    return _flat(prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names()))


@pytest.mark.parametrize("sent", [CONTINUE_EN, CONTINUE_FA], ids=["en", "fa"])
def test_the_self_test_continue_handoff_reads_the_quality_result_first(sent):
    """The client's "continue" after a self-test is a request for its result: the p11 core names Studio's exact sentence in
    both languages and says read_agent_quality first, and the existing result rules (improve what failed, or the review card
    and Go live when the gate is met) follow it."""
    core = _p11_core()
    assert sent in core
    assert f'"{CONTINUE_EN}" ("{CONTINUE_FA}") asks for it: read_agent_quality first.' in core
    assert core.index(sent) < core.index("When the status line says the Go live gate is met, report the result and say the Review "
                                         "your agent panel and Go live are next")
    assert "failures mean one redesign for all of them and one build card" in core


def test_the_brain_never_promises_to_report_a_self_test_on_its_own():
    """No brain turn starts when an evaluation ends (turns come from the client's events), so the core says so, never promises
    to report by itself, and points the client at Studio's button or a message. the button is often absent (the
    notice shows only for a finished report the designer has not read yet), so "just say go on" is the other way."""
    core = _p11_core()
    # RF-21: inside an autopilot window the host does wake it (an event the client's build approval authorized); the brain reads
    # that from the status line, never guesses it, and outside a window the old rule stands
    assert ('You get no turn when it ends unless the status line shows an open autopilot window; never promise to report: '
            'they press "Continue with the designer" ("ادامه با طراح") if it is shown, or say go on.') in core
    for promise in ("I'll report", "I will report", "report back when"):
        assert promise not in core, promise


def test_a_test_problem_case_is_never_a_reason_to_change_the_agent():
    """A case the result marks as a test problem (an invalid judge verdict) is never a redesign. a self-test with cases
    that have no result is reported with the client's rerun button; the brain never reruns it on its own."""
    core = _p11_core()
    assert ("A finished self-test with cases that have no result is final for that run: report it and say they can press "
            f'"{RERUN_EN}" ("{RERUN_FA}") on the Quality tab; never rerun it;') in core
    assert "rerun once if the cost left covers it" not in core
    assert "A test problem (an invalid judge verdict) never changes the agent:" in core


def test_the_self_test_strings_are_byte_exact_on_one_line_in_both_languages():
    """Round-6 review: the brain names the button in both languages (as UPLOAD_PLACE does), and each cue and label stands on one
    line of the raw prompt the model reads and of the committed p11 agent.yaml (clients/brain/rollback/agent.p11.yaml), byte for byte, never split by the wrap."""
    raw = prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names())
    agent_yaml = (REPO / "clients" / "brain" / "rollback" / "agent.p11.yaml").read_text(encoding="utf-8")   # p12 is the default since 2026-11-19; this is the p11 file
    for text in (raw, agent_yaml):
        for exact in (f'"{CONTINUE_EN}"', f'"{CONTINUE_FA}"', f'"{BUTTON_EN}"', f'"{BUTTON_FA}"'):
            assert exact in text, exact
    assert f'they press "{BUTTON_EN}" ("{BUTTON_FA}") if it is shown, or say go on.' in _flat(raw)


# Studio's rerun button on the Quality tab (live run 2026-11-03: the brain sent the client to a button that did not exist), added
# on fix/upload-limits 1f4ef92a as agent.{en,fa}.json `quality.rerun.button`.
RERUN_EN = _ui("agent", "en", "quality.rerun.button", "Run the self-test again")
RERUN_FA = _ui("agent", "fa", "quality.rerun.button", "اجرای دوبارهٔ خودآزمایی")


def _rerun_labels() -> tuple[str, str]:
    return RERUN_EN, RERUN_FA


def test_a_rerun_of_the_same_build_names_studios_rerun_button_in_both_languages():
    """The brain cannot rerun a finished self-test of the same build; the client can, with the Quality tab's button. The p11
    core names it byte for byte, on one line, in English and Persian, with the Quality tab's own labels, and then the continue
    button, so the brain never points at a button that does not exist."""
    rerun_en, rerun_fa = _rerun_labels()
    tab_en, tab_fa = _studio("en")["tab.quality"], _studio("fa")["tab.quality"]
    raw = prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names())
    agent_yaml = (REPO / "clients" / "brain" / "rollback" / "agent.p11.yaml").read_text(encoding="utf-8")   # p12 is the default since 2026-11-19; this is the p11 file
    for text in (raw, agent_yaml):
        assert f'"{rerun_en}"' in text and f'"{rerun_fa}"' in text
    assert f'report it and say they can press "{rerun_en}" ("{rerun_fa}") on the {tab_en} tab;' in _flat(raw)
    assert tab_fa


def test_the_brain_reruns_once_itself_only_when_the_misses_are_test_problems():
    """Eval_run runs a finished self-test of the same build once more only when its only misses are cases the automatic
    checker could not judge. The p11 core: then the brain reruns it once itself, within the cap, without changing the agent,
    and says it is running again; any other rerun, or a rerun that again ends with a test problem, is the client's button.
    The P32 rule and "never a reason to change the agent" stay, before it."""
    core = _p11_core()
    rule = "if those are its only misses, rerun it once yourself, else they press that button."
    assert rule in core
    p32 = "A finished self-test with cases that have no result is final for that run: report it and say they can press"
    never = "A test problem (an invalid judge verdict) never changes the agent:"
    assert core.index(p32) < core.index(never) < core.index(rule)
    assert "You get no turn when it ends unless the status line shows an open autopilot window; never promise to report" in core
