"""The person's words of a turn that did not finish reach the model on the next turn (pilot_client lesson "A failed turn
stays in the thread"; gap check rows S12 and T8).

A turn that ends `failed` or `limit_reached` is left out of the session's history (`Runtime._history`: completed runs only,
decision 2 of 02.32), so before a person who wrote a request, met a failure and then wrote "please continue" was answered
by a model that never saw the request. Now the next turn's first request carries the input of each such turn since the last
completed one, after one fixed platform line per turn, and never anything else of it: no tool call, no result, no model text.

The census on the anthropic wire counts every request, so each test reads what the model was sent.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
import runtime_probe_tools  # noqa: F401 - compose imports `tools.modules` by path; it must be in sys.modules
from execute_harness import LOOK, Call, Rig, StreamCensus, Turn
from pydantic_ai import ModelMessagesTypeAdapter
from pydantic_ai.messages import ModelRequest, ModelResponse, ToolCallPart, UserPromptPart
from runtime_harness import RuntimeDb, new_id, run_values
from sqlalchemy import insert

from agentogami.contracts import Conflict, ConflictKind
from agentogami.kernel.runtime.failed_turns import CARRIED_OPENING, MAX_CARRIED_CHARS, MAX_CARRIED_TURNS
from agentogami.kernel.state import tables

pytestmark = pytest.mark.postgres

ASK = "make the tone formal and add a refund rule"


FLAGGED = "Your request was flagged by our safety system as potentially violating our usage policy."


class FailingCensus(StreamCensus):
    """The census, answering the requests whose index is in `fail` with a provider's error instead of the next scripted turn:
    a plain 400 (`invalid_request_error`, `Fatal(bad_request)`, never retried) by default, or, by `kinds[index]`, `flagged`
    (a 400 with a provider's safety-block wording, `Fatal(policy)`) or `inband_flagged` (that wording in an error event of a
    stream answered 200)."""

    def __init__(self, turns: list[Turn], fail: set[int], kinds: dict[int, str] | None = None) -> None:
        super().__init__(turns)
        self.fail = fail
        self.kinds = kinds or {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        index = len(self.requests)
        if index in self.fail:
            await request.aread()
            from agentogami.testing.census.models import SentRequest
            self.requests.append(SentRequest(method=request.method, url=str(request.url), headers=(), body=request.content))
            kind = self.kinds.get(index, "plain")
            error = {"type": "error", "error": {"type": "invalid_request_error",
                                                "message": "scripted refusal" if kind == "plain" else FLAGGED}}
            if kind == "inband_flagged":
                body = f"event: error\ndata: {json.dumps(error)}\n\n".encode()
                return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body, request=request)
            return httpx.Response(400, json=error, request=request)
        return await super().handle_async_request(request)


def _rig(runtime_db: RuntimeDb, turns: list[Turn], fail: set[int], kinds: dict[int, str] | None = None) -> Rig:
    rig = Rig(runtime_db, turns)
    rig.census = FailingCensus(turns, fail, kinds)
    return rig


def _user_texts(body: dict[str, Any]) -> list[str]:
    """Every user text block of a request, in order."""
    texts = []
    for message in body["messages"]:
        if message["role"] != "user":
            continue
        content = message["content"]
        for block in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            if block.get("type") == "text":
                texts.append(block["text"])
    return texts


def test_the_words_of_a_failed_turn_reach_the_next_turn(runtime_db: RuntimeDb) -> None:
    """A public-chat kind of run (`Runtime.start`, origin unclassified, as the widget starts a visitor's turn): the first turn
    fails at the provider after the person's message is stored; the second turn's request carries those words, after the
    platform's fixed line, and before the person's new message."""
    rig = _rig(runtime_db, [Turn(text="Done: formal tone, refund rule added.")], fail={0})
    failed = rig.execute(ASK)
    assert failed.error is not None
    assert runtime_db.run_row(failed.lease.run_id)["status"] == "failed"

    second = rig.execute("please continue")
    assert second.error is None

    body = rig.census.bodies()[1]
    texts = _user_texts(body)
    carried = [text for text in texts if ASK in text]
    assert len(carried) == 1, texts
    assert carried[0].startswith("[platform note: an earlier message of this conversation was not answered"), carried[0]
    assert "(an error stopped it before it finished)" in carried[0]
    assert texts[-1] == "please continue"   # the person's new words stay last
    assert texts.index(carried[0]) < texts.index("please continue")


def _strip_cache(value: Any) -> Any:
    """`value` without the gateway's cache markers, which move to the newest history part on every request."""
    if isinstance(value, dict):
        return {key: _strip_cache(item) for key, item in value.items() if key != "cache_control"}
    if isinstance(value, list):
        return [_strip_cache(item) for item in value]
    return value


def test_the_turn_after_a_failure_keeps_the_cached_prefix_and_its_carry_stays(runtime_db: RuntimeDb) -> None:
    """The cache: the request after the failure sends the earlier completed turn exactly as before, the carried words after it;
    and the turn after that sends the whole request of the turn that carried them as its prefix (the carry is stored with that
    request, so it is the same bytes and is not carried twice)."""
    rig = _rig(runtime_db, [Turn(text="first answer"), Turn(text="Done."), Turn(text="ok")], fail={1})
    assert rig.execute("hello").error is None
    assert rig.execute(ASK).error is not None
    assert rig.execute("please continue").error is None
    assert rig.execute("and now?").error is None
    first, _failed, after, later = (_strip_cache(body["messages"]) for body in rig.census.bodies())
    assert after[:1] == first, "the completed turn before the failure is sent unchanged"
    assert later[:len(after)] == after, "the request that carried the words is the next turn's prefix"
    assert sum(ASK in text for text in _user_texts({"messages": later})) == 1, "carried once, never again"


def _seed_failed(runtime_db: RuntimeDb, rig: Rig, input: str, messages: list[Any], *, status: str = "failed") -> str:
    """A run of the rig's person in the rig's session that ended `status`, with `messages` stored, written by hand."""
    row = {**run_values(rig.session_id, status, client_id=rig.client_id), "input": input}
    runtime_db.execute(insert(tables.runs).values(row))
    for idx, message in enumerate(messages):
        runtime_db.execute(insert(tables.messages).values(
            client_id=rig.client_id, tenant_id="t1", run_id=row["run_id"], idx=idx, session_id=rig.session_id,
            segment_id="seg-" + row["run_id"], payload=ModelMessagesTypeAdapter.dump_python([message], mode="json")[0],
            sdk_version="1.107.1",
        ))
    return row["run_id"]


def test_a_failed_turns_pending_tool_call_is_never_replayed(runtime_db: RuntimeDb) -> None:
    """The failed turn stored a response whose tool call nobody answered: the next turn carries only the person's words; the
    call is neither sent (no tool_use, no tool_result of it) nor run."""
    rig = _rig(runtime_db, [Turn(text="Sure.")], fail=set())
    _seed_failed(runtime_db, rig, ASK, [
        ModelRequest(parts=[UserPromptPart(ASK)]),
        ModelResponse(parts=[ToolCallPart(LOOK, {"key": "pending"}, tool_call_id="toolu_pending")]),
    ])
    assert rig.execute("please continue").error is None
    [body] = rig.census.bodies()
    sent = json.dumps(body)
    assert "toolu_pending" not in sent and '"key": "pending"' not in sent and "tool_use" not in sent
    assert rig.probe.looked == []
    texts = _user_texts(body)
    assert [ASK in text for text in texts] == [True, False] and texts[-1] == "please continue"


def _op(runtime_db: RuntimeDb, rig: Rig, run_id: str, status: str) -> None:
    runtime_db.execute(insert(tables.operations).values(
        client_id=rig.client_id, tenant_id="t1", op_id="op_" + new_id("op"), run_id=run_id,
        tool_call_id="call_" + new_id("c"), tool="write_note", tool_version="1", effect="write_idempotent",
        args={"text": "the note"}, resource_key="note:" + new_id("n"), preconditions={}, description="d", digest="d" * 64,
        idempotency_key="k", status=status, generation=0, admitted_at=text_now(),
        receipt=None if status in ("admitted", "unknown") else {"ok": True},
        completed_at=None if status in ("admitted", "unknown") else text_now()))


def text_now() -> Any:
    from sqlalchemy import text
    return text("now()")


def test_an_uncertain_write_still_stops_the_conversation(runtime_db: RuntimeDb) -> None:
    """A turn whose write has an unknown outcome is `needs_reconciliation`, not failed: the next message is refused until the
    write is resolved (`resolve_first`), so nothing is sent and nothing is carried or run again."""
    rig = _rig(runtime_db, [], fail=set())
    stuck = _seed_failed(runtime_db, rig, ASK, [ModelRequest(parts=[UserPromptPart(ASK)])], status="needs_reconciliation")
    _op(runtime_db, rig, stuck, "unknown")

    async def go(engine: Any) -> BaseException | None:
        async with httpx.AsyncClient(transport=rig.census) as http_client:
            runtime = await rig.wired(engine, http_client)
            try:
                await runtime.start(rig.principal(), rig.session_id, "please continue", new_id("key"), supersede=True)
            except Conflict as conflict:
                return conflict
        return None

    refused = runtime_db.run(go)
    assert isinstance(refused, Conflict) and refused.kind is ConflictKind.RESOLVE_FIRST
    assert rig.census.requests == []


def test_a_failed_turn_that_already_wrote_says_so(runtime_db: RuntimeDb) -> None:
    """A failed turn that had carried out a write (an operation that succeeded): the carried line says some of its actions
    were already carried out, so the model checks before doing one again; the write's call is not sent."""
    rig = _rig(runtime_db, [Turn(text="Checking first.")], fail=set())
    failed = _seed_failed(runtime_db, rig, ASK, [ModelRequest(parts=[UserPromptPart(ASK)])])
    _op(runtime_db, rig, failed, "succeeded")
    assert rig.execute("please continue").error is None
    [carried] = [text for text in _user_texts(rig.census.bodies()[0]) if ASK in text]
    assert "Some of its actions were already carried out: check before doing one again." in carried
    assert "write_note" not in json.dumps(rig.census.bodies()[0])


def test_a_turn_already_carried_by_a_later_failed_turn_is_not_carried_again(runtime_db: RuntimeDb) -> None:
    """Carried once (the second net of C1): ASK fails, "please continue" carries it and fails too; the next turn carries only
    "please continue", never ASK a second time. A completed turn after that carries nothing."""
    rig = _rig(runtime_db, [Turn(text="Here I am."), Turn(text="ok")], fail={0, 1})
    assert rig.execute(ASK).error is not None
    assert rig.execute("please continue").error is not None
    assert rig.execute("hello?").error is None
    assert rig.execute("thanks").error is None
    bodies = rig.census.bodies()
    assert any(ASK in text for text in _user_texts(bodies[1])), "fixture: the second turn carried ASK"
    third = _user_texts(bodies[2])
    assert [text.rsplit("\n", 1)[1] for text in third if text.startswith(CARRIED_OPENING)] == ["please continue"]
    assert not any(ASK in text for text in third)
    assert sum(text.startswith(CARRIED_OPENING) for text in _user_texts(bodies[3])) == 1, "only the stored carry"


def test_many_short_failed_turns_stay_bounded(runtime_db: RuntimeDb) -> None:
    """The reviewer's probe (I2): 400 failed one-character turns that never sent a request (a widget whose budget ran out while
    a visitor kept writing). The next turn carries at most `MAX_CARRIED_TURNS` (3), the newest, and at most
    `MAX_CARRIED_CHARS` (8,000) characters of carried text, the platform lines counted."""
    assert (MAX_CARRIED_TURNS, MAX_CARRIED_CHARS) == (3, 8_000)
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    for n in range(400):
        _seed_failed(runtime_db, rig, f"{n}", [], status="limit_reached")
    assert rig.execute("please continue").error is None
    carried = [text for text in _user_texts(rig.census.bodies()[0]) if text.startswith(CARRIED_OPENING)]
    assert [text.rsplit("\n", 1)[1] for text in carried] == ["397", "398", "399"]
    assert sum(len(text) for text in carried) <= MAX_CARRIED_CHARS


def test_long_failed_turns_count_their_lines_against_the_cap(runtime_db: RuntimeDb) -> None:
    """Three failed turns of 3,000 characters: the cap counts each whole carried text, the line included, so the two newest are
    whole and the oldest is cut to what is left (its line says so); all of it within 8,000."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    for letter in "ABC":
        _seed_failed(runtime_db, rig, letter * 3_000, [])
    assert rig.execute("please continue").error is None
    carried = [text for text in _user_texts(rig.census.bodies()[0]) if text.startswith(CARRIED_OPENING)]
    words = [text.rsplit("\n", 1)[1] for text in carried]
    assert words[1:] == ["B" * 3_000, "C" * 3_000] and 0 < len(words[0]) < 3_000 and set(words[0]) == {"A"}
    assert ["cut to its start" in text for text in carried] == [True, False, False]
    assert sum(len(text) for text in carried) <= MAX_CARRIED_CHARS


def test_a_limit_reached_turn_names_its_limit_and_a_long_message_is_cut(runtime_db: RuntimeDb) -> None:
    """The fixed reason comes from the run row (`limit_reached(budget)` here), and a long message is cut so that the carried
    text, its line included, stays within `MAX_CARRIED_CHARS`; the line says so."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    long = "x" * (MAX_CARRIED_CHARS + 50)
    _seed_failed(runtime_db, rig, long, [], status="limit_reached")
    assert rig.execute("please continue").error is None
    [carried] = [text for text in _user_texts(rig.census.bodies()[0]) if text.startswith(CARRIED_OPENING)]
    assert "(it reached its spending limit)" in carried
    assert "The message is cut to its start." in carried
    assert len(carried) <= MAX_CARRIED_CHARS and carried.rsplit("\n", 1)[1] == "x" * len(carried.rsplit("\n", 1)[1])


def test_a_turn_the_content_filter_refused_is_not_carried(runtime_db: RuntimeDb) -> None:
    """The provider's content filter refused the turn (`ContentFilterError`): its words would be refused again, so the next
    turn does not carry them, and the conversation can go on."""
    rig = _rig(runtime_db, [Turn(text="", stop="refusal"), Turn(text="ok")], fail=set())
    refused = rig.execute(ASK)
    assert refused.error is not None
    assert any(event["type"] == "run.failed" and event["payload"].get("error") == "ContentFilterError"
               for event in runtime_db.events(refused.lease.run_id)), "fixture: the content filter refused the turn"
    assert rig.execute("please continue").error is None
    assert all(ASK not in text for text in _user_texts(rig.census.bodies()[1]))


@pytest.mark.parametrize("kind", ["flagged", "inband_flagged"])
def test_a_provider_safety_block_is_never_sent_again(runtime_db: RuntimeDb, kind: str) -> None:
    """C1, the reviewer's probe: the provider's safety system blocks the prompt (a 400, or an error event in a stream that
    answered 200, with the provider's wording), which the gateway types `Fatal(policy)`. `run.failed` names the fixed reason
    `provider_policy`, by the error's structure, and the next turns never send the flagged words again."""
    rig = _rig(runtime_db, [Turn(text="ok"), Turn(text="ok")], fail={0}, kinds={0: kind})
    first = rig.execute(ASK)
    assert first.error is not None
    [ended] = [event["payload"] for event in runtime_db.events(first.lease.run_id) if event["type"] == "run.failed"]
    assert (ended["error"], ended.get("reason")) == ("Fatal", "provider_policy")
    assert rig.execute("please continue").error is None
    assert rig.execute("hello again").error is None
    for body in rig.census.bodies()[1:]:
        assert not any(ASK in text for text in _user_texts(body)), "the flagged words went to the provider again"


def test_a_refusal_with_partial_text_is_not_carried(runtime_db: RuntimeDb) -> None:
    """A response the provider stopped with its content filter that carries text (`refusal` stop with partial text, the gateway's `ContentFilterError`): its turn's words are not carried either."""
    rig = _rig(runtime_db, [Turn(text="I can help with part of", stop="refusal"), Turn(text="ok")], fail=set())
    refused = rig.execute(ASK)
    assert refused.error is not None
    assert any(event["type"] == "run.failed" and event["payload"].get("error") == "ContentFilterError"
               for event in runtime_db.events(refused.lease.run_id)), "fixture: the gateway raised the content filter"
    assert rig.execute("please continue").error is None
    assert all(ASK not in text for text in _user_texts(rig.census.bodies()[1]))


def _child(runtime_db: RuntimeDb, rig: Rig, root_id: str, *, status: str = "completed", input: str = "child brief") -> str:
    child_id = new_id("run")
    runtime_db.execute(insert(tables.runs).values({
        **run_values("child_" + child_id, status, client_id=rig.client_id), "run_id": child_id,
        "root_run_id": root_id, "parent_run_id": root_id, "input": input}))
    return child_id


def test_a_write_by_the_failed_turns_child_gets_the_caution(runtime_db: RuntimeDb) -> None:
    """I1, the reviewer's probe: the failed turn's delegated child completed a write; the carried line says some of the turn's
    actions were already carried out."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    root = _seed_failed(runtime_db, rig, ASK, [])
    _op(runtime_db, rig, _child(runtime_db, rig, root), "succeeded")
    assert rig.execute("please continue").error is None
    [carried] = [text for text in _user_texts(rig.census.bodies()[0]) if ASK in text]
    assert "Some of its actions were already carried out" in carried


def test_a_turn_whose_child_has_an_unknown_write_is_not_carried(runtime_db: RuntimeDb) -> None:
    """I1: the failed turn's delegated child has a write whose outcome is unknown; the turn's words are not carried, so nothing
    invites the model to do it again."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    root = _seed_failed(runtime_db, rig, ASK, [])
    _op(runtime_db, rig, _child(runtime_db, rig, root, status="needs_reconciliation"), "unknown")
    assert rig.execute("please continue").error is None
    assert all(ASK not in text for text in _user_texts(rig.census.bodies()[0]))


def test_only_this_sessions_root_turns_of_this_tenant_are_carried(runtime_db: RuntimeDb) -> None:
    """I4, the reviewer's probes: a failed run of another session of the same person, of another tenant under the same session
    id, and a failed child run inside the session (a delegated run's brief) are not carried; this session's own failed root
    turn is."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    _seed_failed(runtime_db, rig, "MINE-EARLIER words", [])
    other = {**run_values(rig.session_id, "failed", client_id=rig.client_id, tenant_id="t2"), "input": "T2-SECRET words"}
    runtime_db.execute(insert(tables.runs).values(other))
    done = _seed_failed(runtime_db, rig, "ROOT-COMPLETED", [], status="completed")
    elsewhere = {**run_values(new_id("session"), "failed", client_id=rig.client_id), "input": "OTHER-SESSION words"}
    runtime_db.execute(insert(tables.runs).values(elsewhere))   # after the completed turn: only the session filter stops it
    runtime_db.execute(insert(tables.runs).values({
        **run_values(rig.session_id, "failed", client_id=rig.client_id), "root_run_id": done, "parent_run_id": done,
        "input": "CHILD-BRIEF platform text"}))
    _seed_failed(runtime_db, rig, "MINE-LATER words", [])
    assert rig.execute("please continue").error is None
    sent = json.dumps(rig.census.bodies()[0])
    for absent in ("T2-SECRET", "OTHER-SESSION", "CHILD-BRIEF", "MINE-EARLIER"):
        assert absent not in sent, absent   # MINE-EARLIER: before the completed turn
    assert "MINE-LATER" in sent   # the probe reaches the carry path


def test_a_workspace_run_that_is_not_a_persons_is_not_carried(runtime_db: RuntimeDb) -> None:
    """I4: a failed workspace-attributed run whose admission does not say a person sent it (the autopilot's wake, a task's
    starter: here no `authenticated_human` origin) is the platform's text and is not carried; an unattributed failed turn (the
    widget's visitor) is."""
    rig = _rig(runtime_db, [Turn(text="ok")], fail=set())
    _seed_failed(runtime_db, rig, "VISITOR words", [])
    woken = {**run_values(rig.session_id, "failed", client_id=rig.client_id), "input": "WAKE platform event",
             "workspace_id": "ws_0123456789ab", "workspace_owner_subject_id": "u1"}
    runtime_db.execute(insert(tables.runs).values(woken))
    assert rig.execute("please continue").error is None
    sent = json.dumps(rig.census.bodies()[0])
    assert "WAKE platform event" not in sent and "VISITOR words" in sent


def test_a_carried_turn_and_the_request_tails_statements_keep_the_conversation_append_only(runtime_db: RuntimeDb) -> None:
    """with the real request tail (a client volatile function and the status block) beside the carried words of
    a failed turn. The carried part is one more part of the next turn's first request: stored with it, stated nothing of its
    own, and sent unchanged on every later request; the failed turn's own statements never come back through the carry (it
    brings the person's words under one fixed platform line only); every request after the failure extends the one before."""
    reads = []

    async def volatile(identity, messages):
        reads.append(identity.run_id)
        return f"## Client state\nread {len(reads)} for {identity.run_id[-6:]}"

    turns = [Turn(text="first answer"), Turn(text="Done."), Turn(text="ok")]
    rig = Rig(runtime_db, turns, volatile=volatile, status_block=True)
    rig.census = FailingCensus(turns, {1})
    assert rig.execute("hello").error is None
    failed = rig.execute(ASK)
    assert failed.error is not None
    assert rig.execute("please continue").error is None
    assert rig.execute("and now?").error is None
    first, failed_body, after, later = (_strip_cache(body["messages"]) for body in rig.census.bodies())
    assert after[:1] == first, "the completed turn before the failure is sent unchanged"
    assert later[:len(after)] == after, "the request that carried the words, its statements included, is the next prefix"
    carried = [text for text in _user_texts({"messages": after}) if ASK in text]
    assert len(carried) == 1 and "## Client state" not in carried[0] and "[status block" not in carried[0], carried
    failed_statement = next(text for text in _user_texts({"messages": failed_body}) if text.startswith("## Client state"))
    assert failed_statement not in json.dumps(after) and failed_statement not in json.dumps(later), (
        "the failed turn's statements stay with it")
