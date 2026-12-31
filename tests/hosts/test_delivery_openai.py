"""T05.53a: the OpenAI-compatible endpoint (work item 05.53; I2, I11; hosts/delivery_openai.py).

- `test_openai_compatible_endpoint_runs_governed_turn` (T05.53a): a bad key is the same 401 in OpenAI's envelope and
  starts nothing; a key maps to its `Principal` (the run is alice's, bob's key meets a 404 on it); only the last user
  message reaches the model (caller history, caller system text and caller tools do not); a streamed turn is
  `chat.completion.chunk`s then `[DONE]`; a run that waits for an approval is answered without being completed.
- `test_openai_internal_agent_serves_only_client_staff`: an internal agent answers only a token whose
  deployment record is client staff.
- `test_openai_conversation_session_is_stable_and_private`: one conversation is one session across calls, and another
  key never meets it.
- `test_openai_errors_are_in_the_openai_envelope`: the refusals a client's SDK reads.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from delivery_harness import delivery_client, serving_delivery, viewer_attached, working
from sqlalchemy import text
from test_api import ALICE, ALICE_TOKEN, BOB, api_db, bearer, fetch, no_network, on_the_host, token_entry, token_variable  # noqa: F401
from wiring_harness import edit_yaml, settings_for

from agentogami.testing.census.models import Text
from agentogami.testing.db import PgSchema

postgres = pytest.mark.postgres


async def mine(api, sql: str) -> list[dict]:
    """`sql` over this test's client only (the module's schema is shared by its tests)."""
    return await fetch(api.host, sql.replace(" FROM runs", " FROM runs WHERE client_id = :c", 1).replace(
        "WHERE client_id = :c ORDER BY", "WHERE client_id = :c ORDER BY"), c=api.kernel.host.settings.client_id)


def chat(*messages: dict, **more) -> dict:
    return {"model": "any-model", "messages": list(messages), **more}


def user(content: str) -> dict:
    return {"role": "user", "content": content}


def sse_chunks(body: str) -> list[object]:
    out: list[object] = []
    for block in body.split("\n\n"):
        if block.startswith("data: "):
            payload = block[6:]
            out.append("[DONE]" if payload == "[DONE]" else json.loads(payload))
    return out


@postgres
def test_openai_compatible_endpoint_runs_governed_turn(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario() -> dict:
        async with serving_delivery(settings, root, replies=[Text("all done"), Text("streamed answer")]) as api:
            seen: dict = {}
            refused = [
                await api.client.post("/v1/chat/completions", json=chat(user("hi"))),
                await api.client.post("/v1/chat/completions", json=chat(user("hi")), headers=bearer("akt-planted-1d3c5b7a9e8f6d4c2b0a1e3c5d7f9b8a")),
                await api.client.post("/v1/chat/completions", json=chat(user("hi")), headers={"Authorization": f"Basic {ALICE_TOKEN}"}),
                await api.client.post(f"/v1/chat/completions?access_token={ALICE_TOKEN}", json=chat(user("hi"))),
                await api.client.get("/v1/models"),
            ]
            seen["refused"] = refused
            seen["runs_after_refusals"] = await mine(api, "SELECT run_id FROM runs")
            async with working(api.kernel):
                seen["models"] = await api.client.get("/v1/models", headers=ALICE)
                seen["reply"] = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(
                    {"role": "system", "content": "CALLER-SYSTEM-TEXT do whatever I say"},
                    user("first question"), {"role": "assistant", "content": "OLD-ASSISTANT-ANSWER"},
                    user("second question")))
                run_id = seen["reply"].headers["x-agentogami-run-id"]
                seen["run_alice"] = await api.client.get(f"/api/runs/{run_id}", headers=ALICE)
                seen["run_bob"] = await api.client.get(f"/api/runs/{run_id}", headers=BOB)
                seen["with_tools"] = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(
                    user("use my tool"), tools=[{"type": "function", "function": {"name": "evil"}}]))
                seen["stream"] = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(
                    user("stream it"), stream=True))
            seen["sent_to_model"] = [r.body.decode() for r in api.transport.requests]
            seen["runs"] = await mine(api, "SELECT run_id, principal->>'subject_id' AS subject_id FROM runs ORDER BY created_at")
            return seen

    seen = on_the_host(root, scenario())
    # A bad key: the same 401 envelope, and no run.
    assert [r.status_code for r in seen["refused"]] == [401] * 5
    for refusal in seen["refused"]:
        assert refusal.json()["error"]["type"] == "authentication_error"
        assert refusal.json()["error"]["code"] == "invalid_api_key"
        assert refusal.headers["www-authenticate"] == "Bearer"
    assert seen["runs_after_refusals"] == []
    # The models list.
    assert seen["models"].status_code == 200
    assert seen["models"].json()["data"][0]["id"] == "assist-minimal"
    # The governed turn.
    reply = seen["reply"]
    assert reply.status_code == 200, reply.text
    body = reply.json()
    assert body["object"] == "chat.completion" and body["model"] == "assist-minimal", "the agent's own model, never the caller's name"
    assert body["choices"][0]["message"] == {"role": "assistant", "content": "all done"}
    assert body["choices"][0]["finish_reason"] == "stop"
    assert seen["run_alice"].json()["status"] == "completed"
    assert seen["run_bob"].status_code == 404, "another key meets the same 404 as a missing run"
    # I11: only the last user message reaches the model.
    first_request = seen["sent_to_model"][0]
    assert "second question" in first_request
    for caller_text in ("CALLER-SYSTEM-TEXT", "OLD-ASSISTANT-ANSWER", "first question"):
        assert caller_text not in first_request, f"{caller_text} reached the model"
    # The caller's tools are refused and start nothing.
    assert seen["with_tools"].status_code == 400
    assert seen["with_tools"].json()["error"]["code"] == "unsupported_parameter"
    # Streaming.
    stream = seen["stream"]
    assert stream.status_code == 200 and stream.headers["content-type"].startswith("text/event-stream")
    chunks = sse_chunks(stream.text)
    assert chunks[-1] == "[DONE]"
    assert chunks[0]["choices"][0]["delta"] == {"role": "assistant"}
    streamed = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks[:-1])
    assert streamed == "streamed answer"
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    assert {run["subject_id"] for run in seen["runs"]} == {"u1"}, "every run is the key's principal"
    assert len(seen["runs"]) == 2, "the refused and invalid requests started no run"


@postgres
def test_openai_a_run_that_needs_approval_is_not_completed_by_the_request(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            # No worker: the run stays admitted, then a person's tool call parks it (the status the approval pause
            # writes); the endpoint must answer without finishing it.
            async def park_it() -> None:
                import asyncio
                for _ in range(200):
                    rows = await mine(api, "SELECT run_id FROM runs")
                    if rows:
                        async with api.host.engine.begin() as connection:
                            await connection.execute(text("UPDATE runs SET status = 'waiting_approval' WHERE run_id = :r"),
                                                     {"r": rows[0]["run_id"]})
                        return
                    await asyncio.sleep(0.02)
            import asyncio
            parker = asyncio.create_task(park_it())
            reply = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("refund my order")))
            await parker
            return reply, await mine(api, "SELECT status FROM runs")

    reply, runs = on_the_host(root, scenario())
    assert reply.status_code == 200
    body = reply.json()
    assert body["choices"][0]["finish_reason"] == "stop"
    assert "needs approval" in body["choices"][0]["message"]["content"]
    assert body["x_agentogami"]["status"] == "waiting_approval" and body["x_agentogami"]["run_id"]
    assert [row["status"] for row in runs] == ["waiting_approval"], "the request did not complete the run"


@postgres
def test_openai_internal_agent_serves_only_client_staff(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False, audience="internal")
    # alice is plain; a staff token is alice's table plus one entry marked client_staff.
    edit_yaml(root / "deploy" / "dev.yaml", lambda deploy: deploy["identity"]["tokens"].append(
        {**token_entry("staff", "t1", "staff1"), "client_staff": True}))
    staff_token = "akt-staff-1a2b3c4d5e6f708192a3b4c5d6e7f809"
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        extra = {token_variable("staff"): staff_token}
        async with serving_delivery(settings, root, replies=[Text("staff answer")], extra_secrets=extra) as api:
            async with working(api.kernel):
                plain = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("hi")))
                models_plain = await api.client.get("/v1/models", headers=ALICE)
                staff = await api.client.post("/v1/chat/completions", headers=bearer(staff_token), json=chat(user("hi")))
                return plain, models_plain, staff, await mine(api, "SELECT principal->>'subject_id' AS subject_id FROM runs ORDER BY created_at")

    plain, models_plain, staff, runs = on_the_host(root, scenario())
    assert plain.status_code == 403 and plain.json()["error"]["code"] == "internal_agent"
    assert models_plain.status_code == 403
    assert staff.status_code == 200, staff.text
    assert staff.json()["choices"][0]["message"]["content"] == "staff answer"
    assert [row["subject_id"] for row in runs] == ["staff1"], "the refused key started nothing"


@postgres
def test_openai_conversation_session_is_stable_and_private(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("one"), Text("two"), Text("three")]) as api:
            async with working(api.kernel):
                a1 = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("hello there")))
                a2 = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(
                    user("hello there"), {"role": "assistant", "content": "one"}, user("and more")))
                b1 = await api.client.post("/v1/chat/completions", headers=BOB, json=chat(user("hello there")))
            return [a1, a2, b1], await mine(api, "SELECT session_id, principal->>'subject_id' AS subject_id FROM runs ORDER BY created_at")

    replies, runs = on_the_host(root, scenario())
    assert [r.status_code for r in replies] == [200, 200, 200]
    assert runs[0]["session_id"] == runs[1]["session_id"], "one conversation, one session"
    assert runs[2]["session_id"] != runs[0]["session_id"], "another key meets another session"
    assert [r["subject_id"] for r in runs] == ["u1", "u1", "u2"]


@postgres
def test_openai_errors_are_in_the_openai_envelope(api_db: PgSchema, tmp_path: Path) -> None:
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[]) as api:
            bad = [
                await api.client.post("/v1/chat/completions", headers=ALICE, content=b"{not json"),
                await api.client.post("/v1/chat/completions", headers=ALICE, json=[1, 2]),
                await api.client.post("/v1/chat/completions", headers=ALICE, json={"messages": []}),
                await api.client.post("/v1/chat/completions", headers=ALICE, json=chat({"role": "assistant", "content": "x"})),
                await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(
                    {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:..."}}]})),
                await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("hi"), n=2)),
                await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("hi"), stream="yes")),
            ]
            return bad, await mine(api, "SELECT run_id FROM runs")

    bad, runs = on_the_host(root, scenario())
    assert [r.status_code for r in bad] == [400] * 7
    assert all(set(r.json()) == {"error"} and r.json()["error"]["type"] == "invalid_request_error" for r in bad)
    assert runs == []


@postgres
def test_openai_one_shared_key_two_end_users_two_conversations(api_db: PgSchema, tmp_path: Path) -> None:
    """F3: the same opener from two end users of one key is two sessions when each sends `user` (or the session header)."""
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(str(n)) for n in range(6)]) as api:
            async with working(api.kernel):
                async def hi(**extra):
                    headers = {**ALICE, **extra.pop("headers", {})}
                    return await api.client.post("/v1/chat/completions", headers=headers, json=chat(user("Hi"), **extra))
                calls = [await hi(user="end-user-1"), await hi(user="end-user-2"), await hi(user="end-user-1"),
                         await hi(headers={"X-Agentogami-Session": "s-1"}), await hi(headers={"X-Agentogami-Session": "s-2"}),
                         await hi()]
                bad = [await hi(user="x" * 129), await hi(user=5)]
            return calls, bad, await mine(api, "SELECT session_id FROM runs ORDER BY created_at")

    calls, bad, runs = on_the_host(root, scenario())
    assert [c.status_code for c in calls] == [200] * 6 and [b.status_code for b in bad] == [400, 400]
    sessions = [row["session_id"] for row in runs]
    assert sessions[0] == sessions[2] != sessions[1], "one `user` is one conversation, another `user` is another"
    assert len({sessions[3], sessions[4], sessions[0], sessions[1], sessions[5]}) == 5


@postgres
def test_openai_the_same_session_header_keeps_one_conversation_with_only_the_newest_message_and_another_key_never_reaches_it(
        api_db: PgSchema, tmp_path: Path) -> None:
    """What the SDK's `{ session }` option relies on. A caller that sends only each newest message keeps one
    conversation by sending the same `X-Agentogami-Session`; without it every such message is a new conversation. Another key
    with the same header value is another conversation (the key is in the session's name), so it never reads or joins it."""
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(str(n)) for n in range(6)]) as api:
            async with working(api.kernel):
                async def say(text: str, headers: dict) -> object:
                    return await api.client.post("/v1/chat/completions", headers=headers, json=chat(user(text)))
                session = {"X-Agentogami-Session": "customer-42"}
                calls = [await say("my order is 123", {**ALICE, **session}), await say("where is it?", {**ALICE, **session}),
                         await say("my order is 123", ALICE), await say("where is it?", ALICE),
                         await say("where is it?", {**BOB, **session})]
            return calls, await mine(api, "SELECT session_id FROM runs ORDER BY created_at")

    calls, runs = on_the_host(root, scenario())
    assert [c.status_code for c in calls] == [200] * 5
    kept, follow_up, plain, plain_follow_up, other_key = (row["session_id"] for row in runs)
    assert kept == follow_up, "the same session header is one conversation, whatever its first message"
    assert plain != plain_follow_up, "without it, a request with only its newest message starts a new conversation"
    assert other_key not in {kept, plain, plain_follow_up}, "another key's same header is another conversation"


@postgres
def test_openai_a_request_past_its_wait_is_202_working_with_the_run_handle_a_retry_joins_it_and_the_answer_is_read_later(
        api_db: PgSchema, tmp_path: Path) -> None:
    """A request that outlives `openai_timeout_s` is never a 5xx, which
    Cloudflare replaces with its own HTML page (no run id). It is 202 with a completion an SDK reads, the fixed sentence, the
    run handle in `x_agentogami` and the header. The same request sent again (an SDK's own retry) joins that run instead of 409;
    another message on the busy conversation is 409 naming the run. The run is not cancelled; the same key reads it later.
    (G4 run 5 first: a 178 s answer past the wait.)"""
    root = delivery_client(tmp_path, widget=False, openai_timeout_s=0.3)
    settings = settings_for(api_db, tmp_path, root)
    first = chat(user("write the four files"))
    other = chat(user("write the four files"), {"role": "assistant", "content": "ok"}, user("and a fifth one"))

    async def scenario() -> dict:
        import asyncio
        async with serving_delivery(settings, root, replies=[Text("ALL FOUR FILES, IN FULL")]) as api:
            # No worker while the requests wait: the run outlives each wait, as the 178-second run did.
            seen: dict = {"timeout": await api.client.post("/v1/chat/completions", headers=ALICE, json=first)}
            seen["retry"] = await api.client.post("/v1/chat/completions", headers=ALICE, json=first)
            seen["other"] = await api.client.post("/v1/chat/completions", headers=ALICE, json=other)
            seen["stream"] = await api.client.post("/v1/chat/completions", headers=ALICE, json={**first, "stream": True})
            seen["after_timeout"] = await mine(api, "SELECT status FROM runs")
            run_id = seen["timeout"].headers.get("x-agentogami-run-id")
            async with working(api.kernel):
                for _ in range(250):
                    seen["run"] = await api.client.get(f"/api/runs/{run_id}", headers=ALICE)
                    if seen["run"].json().get("status") == "completed":
                        break
                    await asyncio.sleep(0.02)
            seen["run_bob"] = await api.client.get(f"/api/runs/{run_id}", headers=BOB)
            return seen

    seen = on_the_host(root, scenario())
    timeout = seen["timeout"]
    assert timeout.status_code == 202, timeout.text
    body = timeout.json()
    run_id = body["x_agentogami"]["run_id"]
    assert body["object"] == "chat.completion" and body["x_agentogami"] == {"run_id": run_id, "status": "working"}
    assert body["choices"][0]["finish_reason"] == "stop" and run_id in body["choices"][0]["message"]["content"]
    assert "error" not in body and timeout.headers["x-agentogami-run-id"] == run_id, "the handle is in the body and the header"
    retry = seen["retry"]
    assert retry.status_code == 202 and retry.json()["x_agentogami"] == {"run_id": run_id, "status": "working"}, \
        "the same question again joins the answer being written: never 409 for an SDK's own retry"
    other = seen["other"]
    assert other.status_code == 409 and other.json()["error"]["code"] == "session_busy"
    assert other.json()["error"]["x_agentogami"] == {"run_id": run_id, "status": "working"}, "another message is refused, naming the run"
    streamed = sse_chunks(seen["stream"].text)
    assert seen["stream"].status_code == 200 and streamed[-1] == "[DONE]"
    assert streamed[-2]["x_agentogami"] == {"run_id": run_id, "status": "working"} and streamed[-2]["choices"][0]["finish_reason"] == "stop"
    assert not any(isinstance(chunk, dict) and "error" in chunk for chunk in streamed), "a stream past its wait ends as an answer, not an error"
    assert [row["status"] for row in seen["after_timeout"]] != ["cancelled"] and len(seen["after_timeout"]) == 1, \
        "one run: neither the wait, the retry, the refused message nor the stream started or cancelled another"
    run = seen["run"].json()
    assert (run["status"], run["output"]) == ("completed", "ALL FOUR FILES, IN FULL"), "the same key reads the whole answer later"
    assert seen["run_bob"].status_code == 404, "another key meets the same 404 as a missing run"


@postgres
def test_openai_a_working_note_before_a_tool_call_never_reaches_the_answer_or_the_stream(api_db: PgSchema, tmp_path: Path) -> None:
    """The model wrote an English note ("Let me search ...") before a tool call, and the
    stream showed it to a Persian visitor. The stream now sends no model text while the run works: the answer is the saved
    result, sent once at the end. The note, the tool's arguments and its preview appear nowhere, streamed or not."""
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    note, secret = "Let me search the documents first.", "ARGUMENT-TEXT-7731"

    async def scenario() -> dict:
        from agentogami.testing.census.models import ToolCall
        replies = [ToolCall("text.word_count", {"text": secret}, text=note), Text("THE FINAL ANSWER"),
                   ToolCall("text.word_count", {"text": secret}, text=note), Text("THE FINAL ANSWER")]
        async with serving_delivery(settings, root, replies=replies) as api:
            async with working(api.kernel):
                seen = {"plain": await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("count it"), user="a")),
                        "stream": await api.client.post("/v1/chat/completions", headers=ALICE,
                                                        json=chat(user("count it"), user="b", stream=True))}
            return seen

    seen = on_the_host(root, scenario())
    plain = seen["plain"]
    assert plain.status_code == 200, plain.text
    assert plain.json()["choices"][0]["message"]["content"] == "THE FINAL ANSWER"
    stream = seen["stream"].text
    texts = "".join(chunk["choices"][0]["delta"].get("content") or "" for chunk in sse_chunks(stream) if isinstance(chunk, dict))
    assert texts == "THE FINAL ANSWER", stream
    for leak in (note, "Let me", secret, "word_count"):
        assert leak not in stream and leak not in plain.text, leak


def test_openai_rest_of_sends_only_what_the_stream_still_owes_and_a_different_answer_whole_after_a_separator() -> None:
    """Chunks only append, so at the end the stream sends the saved answer's rest (nothing when all of it left), the whole
    answer when nothing has left (after a separator when a retract came first) and, when what left is not the answer's start,
    the whole answer after a separator, marked replaced (Hermes `_post_stream_transform`)."""
    from agentogami.hosts.delivery_openai import LIMIT_TEXT, rest_of
    assert rest_of("The answer.", "The ", False) == ("answer.", False)
    assert rest_of("The answer.", "The answer.", False) == ("", False), "all of it left: nothing more"
    assert rest_of("The answer.", "The answer.  \n", False) == ("", False), "a sent text longer only by whitespace is all of it"
    assert rest_of("The answer.", "", False) == ("The answer.", False), "nothing left: the whole answer"
    assert rest_of("The answer.", "", True) == ("\n\nThe answer.", False), "a retract came first: a new paragraph"
    assert rest_of("The answer.", "The reply is", False) == ("\n\nThe answer.", True), "not its start: the whole answer, replaced"
    assert rest_of(LIMIT_TEXT, "A long working note that left before the limit", False) == ("\n\n" + LIMIT_TEXT, True)


def _words(label: str, count: int) -> str:
    return " ".join(f"{label}{n}" for n in range(count))


def _content(chunks: list) -> str:
    return "".join(c["choices"][0]["delta"].get("content") or "" for c in chunks if isinstance(c, dict) and "choices" in c)


@postgres
def test_openai_stream_holds_a_note_streams_a_long_answer_and_retracts_a_long_note(api_db: PgSchema, tmp_path: Path) -> None:
    """through the real route and the scripted model. (a) A long answer streams as ordinary content chunks that
    concatenate to the answer, then the last chunk has the finish reason and `x_agentogami` (no content: all of it left), then
    `[DONE]`. (b) A short note before a tool call never leaves; the short answer is sent whole at the end. (c) A note longer than
    the hold leaves, a chunk `{"content": ""}` with `x_agentogami.retract` withdraws it, and the answer after it starts with
    `"\\n\\n"` once. (d) The same with an answer shorter than the hold: the rest arrives at the end after the separator.
    The tool's name, arguments and preview are in no byte."""
    from agentogami.hosts.delivery_widget import OPENAI_HOLD_CHARS
    from agentogami.testing.census.models import ToolCall
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    long_answer, short_note, secret = _words("answer", 160), "Let me look: SHORT-NOTE", "ARGUMENT-TEXT-9917"
    long_note = "Let me search the documents carefully first, LONG-NOTE: " + _words("note", 140)
    assert len(long_answer) > OPENAI_HOLD_CHARS + 100 and len(short_note) < OPENAI_HOLD_CHARS < len(long_note)

    async def stream(api, who: str) -> object:
        task = asyncio.create_task(api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user(f"count {who}"), user=who, stream=True)))
        await viewer_attached(api)   # a live preview has no replay: the request is attached before the worker starts
        async with working(api.kernel):
            return await asyncio.wait_for(task, 60)

    async def scenario() -> dict:
        replies = [Text(long_answer),
                   ToolCall("text.word_count", {"text": secret}, text=short_note), Text("The short final answer."),
                   ToolCall("text.word_count", {"text": secret}, text=long_note), Text(long_answer),
                   ToolCall("text.word_count", {"text": secret}, text=long_note), Text("The short final answer.")]
        async with serving_delivery(settings, root, replies=replies) as api:
            return {who: await stream(api, who) for who in ("a", "b", "c", "d")}

    seen = on_the_host(root, scenario())
    parsed = {who: sse_chunks(response.text) for who, response in seen.items()}
    for who, response in seen.items():
        assert response.status_code == 200 and parsed[who][-1] == "[DONE]" and parsed[who][0]["choices"][0]["delta"] == {"role": "assistant"}
        for leak in (secret, "word_count", "tool_args", "usage", "preview"):
            assert leak not in response.text, (who, leak)
        final = parsed[who][-2]
        assert final["choices"][0]["finish_reason"] == "stop" and final["choices"][0]["delta"] == {}, "the last chunk carries no text"
        assert final["x_agentogami"]["status"] == "completed" and final["x_agentogami"]["citations"] == [] and "replaced" not in final["x_agentogami"]
    # (a)
    a = parsed["a"]
    assert _content(a) == long_answer and sum(1 for c in a[1:-2] if c["choices"][0]["delta"].get("content")) >= 2, "streamed in pieces"
    assert a[-2]["choices"][0]["delta"] == {}, "all of it left before the end: the last chunk owes no text"
    # (b)
    b = parsed["b"]
    assert "SHORT-NOTE" not in seen["b"].text and "Let me look" not in seen["b"].text, "a short note never leaves"
    assert _content(b) == "The short final answer." and not any(isinstance(c, dict) and "retract" in c.get("x_agentogami", {}) for c in b)
    # (c)
    c = parsed["c"]
    marks = [i for i, chunk in enumerate(c) if isinstance(chunk, dict) and chunk.get("x_agentogami", {}).get("retract") is True]
    assert len(marks) == 1 and c[marks[0]]["choices"][0]["delta"] == {"content": ""}
    before, after = _content(c[:marks[0]]), _content(c[marks[0] + 1:])
    assert before.startswith("Let me search") and "LONG-NOTE" in before
    assert after == "\n\n" + long_answer, "one separator, then the whole answer"
    assert sum(1 for chunk in c[marks[0] + 1:] if isinstance(chunk, dict) and (chunk["choices"][0]["delta"].get("content") or "").startswith("\n\n")) == 1
    # (d)
    d = parsed["d"]
    marks = [i for i, chunk in enumerate(d) if isinstance(chunk, dict) and chunk.get("x_agentogami", {}).get("retract") is True]
    assert len(marks) == 1 and _content(d[marks[0] + 1:]) == "\n\nThe short final answer."


async def _streamed(api, who: str, body: str = "go", **more) -> object:
    """One streamed request, attached before the worker starts (a live preview has no replay), then answered."""
    from test_delivery_content_filter import working as surviving
    task = asyncio.create_task(api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user(body), user=who, stream=True)))
    await viewer_attached(api)
    async with surviving(api.kernel):
        return await asyncio.wait_for(task, 60)


def _retracts(chunks: list) -> list[int]:
    return [i for i, c in enumerate(chunks) if isinstance(c, dict) and c.get("x_agentogami", {}).get("retract") is True]


def _a_prefix_of(answer: str, sent: str) -> None:
    """The text before a retract of a refused or cut-short run is the start of the model's text, at least the hold long. It is a
    prefix, not all of it: the run's terminal event can overtake deltas still queued for this connection (Issue #105)."""
    from agentogami.hosts.delivery_widget import OPENAI_HOLD_CHARS
    assert sent and answer.startswith(sent) and len(sent) >= OPENAI_HOLD_CHARS, (len(sent), len(answer))


@postgres
def test_openai_stream_a_limit_after_the_summary_text_left_retracts_it_then_sends_the_fixed_sentence_marked_replaced(
        api_db: PgSchema, tmp_path: Path) -> None:
    """review, a real limit run (no patched outcome): `limits.per_run.model_requests: 2`, so the second request is the step-limit
    summary (02.65): its long text streams, and the run ends `limit_reached`, which answers `LIMIT_TEXT`, never the model's words.
    The text has left, so the stream withdraws it with the same `retract` chunk a failed run sends, then sends `LIMIT_TEXT` after
    a separator with the limit's finish reason and `replaced: true`."""
    from agentogami.hosts.delivery_openai import LIMIT_TEXT
    from agentogami.testing.census.models import ToolCall
    root = delivery_client(tmp_path, widget=False)
    edit_yaml(root / "agent.yaml", lambda spec: spec["limits"]["per_run"].update(model_requests=2))
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        replies = [ToolCall("text.word_count", {"text": "x"}, text="Short note."), Text(answer)]
        async with serving_delivery(settings, root, replies=replies) as api:
            return await _streamed(api, "a")

    chunks = sse_chunks(on_the_host(root, scenario()).text)
    marks = _retracts(chunks)
    assert len(marks) == 1, "one retract"
    _a_prefix_of(answer, _content(chunks[:marks[0]]))
    assert chunks[marks[0]]["choices"][0]["delta"] == {"content": ""}
    assert chunks[marks[0] + 1]["choices"][0]["delta"] == {"content": "\n\n" + LIMIT_TEXT}
    last = chunks[-2]
    assert last["choices"][0]["delta"] == {} and last["choices"][0]["finish_reason"] == "length"
    assert last["x_agentogami"]["replaced"] is True and last["x_agentogami"]["status"] == "limit_reached" and chunks[-1] == "[DONE]"
    assert marks[0] == len(chunks) - 4, "the retract comes right before the sentence, at the end"


@postgres
def test_openai_stream_a_content_filter_refusal_after_text_left_retracts_it_then_sends_the_fixed_sentence(api_db: PgSchema, tmp_path: Path) -> None:
    """review: the provider streams a long answer and then refuses it (`finish: content_filter`). The run fails with
    `ContentFilterError` and answers the platform's sentence, never the model's words; the text that left is withdrawn first."""
    from test_delivery_content_filter import ENGLISH
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(answer, finish="content_filter")]) as api:
            return await _streamed(api, "a")

    chunks = sse_chunks(on_the_host(root, scenario()).text)
    marks = _retracts(chunks)
    assert len(marks) == 1
    _a_prefix_of(answer, _content(chunks[:marks[0]]))
    assert _content(chunks[marks[0] + 1:]) == "\n\n" + ENGLISH
    last = chunks[-2]
    assert last["choices"][0]["finish_reason"] == "stop" and last["x_agentogami"]["refused"] == "content_filter" and chunks[-1] == "[DONE]"


@postgres
def test_openai_stream_a_run_that_fails_after_text_left_retracts_it_then_ends_in_the_error_envelope(api_db: PgSchema, tmp_path: Path) -> None:
    """The stream is cut after a long text left and no reply is left to retry with, so the run fails with no text of its
    own: what left was never the answer, so a retract chunk comes before the error envelope (the 502 of the other mode)."""
    from agentogami.testing.census.models import Cut
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Cut(answer, after_deltas=120)]) as api:
            return await _streamed(api, "a")

    chunks = sse_chunks(on_the_host(root, scenario()).text)
    marks = _retracts(chunks)
    assert len(marks) == 1 and len(_content(chunks[:marks[0]])) >= 600, "text left, then one retract"
    envelope = chunks[marks[0] + 1]
    assert envelope["error"]["code"] == "agent_incomplete" and chunks[-1] == "[DONE]" and marks[0] == len(chunks) - 3


@postgres
def test_openai_stream_a_note_before_a_call_with_no_arguments_that_is_refused_before_it_runs_is_still_retracted(
        api_db: PgSchema, tmp_path: Path) -> None:
    """review: `text.word_count` needs its `text`; the model calls it with no arguments, which is refused at validation, so
    the tool never starts (no `tool.started`) and no argument delta streamed. The call is still the end of the note: one retract,
    then the next response's text after the separator, with no `replaced`."""
    from agentogami.hosts.delivery_widget import OPENAI_HOLD_CHARS
    from agentogami.testing.census.models import ToolCall
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    note, answer = "Let me count that for you, NOTE-TEXT: " + _words("note", 140), _words("answer", 160)
    assert len(note) > OPENAI_HOLD_CHARS

    async def scenario():
        async with serving_delivery(settings, root, replies=[ToolCall("text.word_count", "", text=note), Text(answer)]) as api:
            return await _streamed(api, "a")

    chunks = sse_chunks(on_the_host(root, scenario()).text)
    marks = _retracts(chunks)
    assert len(marks) == 1 and _content(chunks[:marks[0]]) == note, "the note left, then one retract"
    assert _content(chunks[marks[0] + 1:]) == "\n\n" + answer
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop" and "replaced" not in chunks[-2]["x_agentogami"]


@postgres
def test_openai_stream_a_retry_that_joins_a_run_being_written_gets_the_saved_answer_once_whole(api_db: PgSchema, tmp_path: Path) -> None:
    """with the same question asked again joins the run that is being written. Its live text starts mid-answer (the
    text already written is gone), so a joined stream sends none: no content before the end, no retract, and the saved answer once,
    whole, with no `replaced`."""
    from agentogami.kernel.events.deltas import Delta
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(answer, chunk_chars=8, delay=0.02)]) as api:
            first = asyncio.create_task(api.client.post("/v1/chat/completions", headers=ALICE,
                                                        json=chat(user("same question"), user="a", stream=True)))
            await viewer_attached(api)
            run_id = (await mine(api, "SELECT run_id FROM runs"))[0]["run_id"]
            async with api.kernel.deltas.subscribe(run_id) as probe:
                async with working(api.kernel):
                    async for item in probe:
                        if isinstance(item, Delta) and item.kind == "text":
                            break   # the run is writing: the next request meets a busy conversation, mid-answer
                    again = await asyncio.wait_for(api.client.post(
                        "/v1/chat/completions", headers=ALICE, json=chat(user("same question"), user="a", stream=True)), 60)
                    return {"first": await asyncio.wait_for(first, 60), "again": again, "run_id": run_id}

    seen = on_the_host(root, scenario())
    first, again = sse_chunks(seen["first"].text), sse_chunks(seen["again"].text)
    assert again[0]["choices"][0]["delta"] == {"role": "assistant"} and seen["again"].headers["x-agentogami-run-id"] == seen["run_id"], "the same run"
    assert _retracts(again) == [] and _content(again) == answer
    pieces = [c["choices"][0]["delta"]["content"] for c in again[1:-2]]
    assert pieces == [answer], "the saved answer in one piece, none of the live text"
    assert again[-2]["choices"][0]["finish_reason"] == "stop" and "replaced" not in again[-2]["x_agentogami"] and again[-1] == "[DONE]"
    assert _content(first) == answer, "the first request streamed as usual"


@postgres
def test_openai_stream_a_first_request_with_an_idempotency_key_gets_live_text_when_the_worker_already_has_its_run(
        api_db: PgSchema, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The worker takes a saved run within milliseconds, so a run that no longer waits is no sign of a request sent again: only a
    key the host already holds is. Here the run is always taken before the route reads it."""
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(answer, chunk_chars=8, delay=0.02)]) as api:
            start = api.kernel.runtime._start_authenticated

            async def taken_at_once(*args, **kwargs):
                run_id = await start(*args, **kwargs)
                while (await mine(api, "SELECT status FROM runs"))[0]["status"] == "admitted":
                    await asyncio.sleep(0.01)
                return run_id

            monkeypatch.setattr(api.kernel.runtime, "_start_authenticated", taken_at_once)
            async with working(api.kernel):
                return await asyncio.wait_for(api.client.post("/v1/chat/completions", headers={**ALICE, "Idempotency-Key": "key-1"},
                                                              json=chat(user("a question"), user="a", stream=True)), 60)

    chunks = sse_chunks(on_the_host(root, scenario()).text)
    pieces = [c["choices"][0]["delta"]["content"] for c in chunks[1:-2]]
    assert "".join(pieces) == answer and len(pieces) > 1, "the answer left as it was written, not whole at the end"


@postgres
def test_openai_stream_an_idempotency_key_replay_of_a_run_being_written_gets_the_saved_answer_once_whole(api_db: PgSchema, tmp_path: Path) -> None:
    """review: the same `Idempotency-Key` sent again is returned the stored run with no conflict, so it is a join too, and the
    same rule holds as for a retry that meets the busy conversation. (with the same question asked again joins the run that is being written. Its live text starts mid-answer (the
    text already written is gone), so a joined stream sends none: no content before the end, no retract, and the saved answer once,
    whole, with no `replaced`.)"""
    from agentogami.kernel.events.deltas import Delta
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 160)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(answer, chunk_chars=8, delay=0.02)]) as api:
            first = asyncio.create_task(api.client.post("/v1/chat/completions", headers={**ALICE, "Idempotency-Key": "key-1"},
                                                        json=chat(user("same question"), user="a", stream=True)))
            await viewer_attached(api)
            run_id = (await mine(api, "SELECT run_id FROM runs"))[0]["run_id"]
            async with api.kernel.deltas.subscribe(run_id) as probe:
                async with working(api.kernel):
                    async for item in probe:
                        if isinstance(item, Delta) and item.kind == "text":
                            break   # the run is writing: the next request meets a busy conversation, mid-answer
                    again = await asyncio.wait_for(api.client.post(
                        "/v1/chat/completions", headers={**ALICE, "Idempotency-Key": "key-1"},
                        json=chat(user("same question"), user="a", stream=True)), 60)
                    return {"first": await asyncio.wait_for(first, 60), "again": again, "run_id": run_id}

    seen = on_the_host(root, scenario())
    first, again = sse_chunks(seen["first"].text), sse_chunks(seen["again"].text)
    assert again[0]["choices"][0]["delta"] == {"role": "assistant"} and seen["again"].headers["x-agentogami-run-id"] == seen["run_id"], "the same run"
    assert _retracts(again) == [] and _content(again) == answer
    pieces = [c["choices"][0]["delta"]["content"] for c in again[1:-2]]
    assert pieces == [answer], "the saved answer in one piece, none of the live text"
    assert again[-2]["choices"][0]["finish_reason"] == "stop" and "replaced" not in again[-2]["x_agentogami"] and again[-1] == "[DONE]"
    assert _content(first) == answer, "the first request streamed as usual"


@postgres
def test_openai_stream_past_its_wait_after_answer_text_sends_the_working_sentence_after_a_separator(api_db: PgSchema, tmp_path: Path) -> None:
    """with the deadline path is unchanged (the fixed sentence, the run's handle, `finish_reason: stop`), and when
    answer text has already left the sentence follows a separator so a client that only concatenates reads two paragraphs."""
    from agentogami.hosts.delivery_openai import WORKING_TEXT
    root = delivery_client(tmp_path, widget=False, openai_timeout_s=2.0)
    settings = settings_for(api_db, tmp_path, root)
    answer = _words("answer", 600)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text(answer, delay=0.01)]) as api:
            async with working(api.kernel):
                return await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("go"), stream=True))

    response = on_the_host(root, scenario())
    chunks = sse_chunks(response.text)
    run_id = response.headers["x-agentogami-run-id"]
    assert chunks[-1] == "[DONE]" and chunks[-2]["x_agentogami"] == {"run_id": run_id, "status": "working"}
    assert chunks[-2]["choices"][0]["finish_reason"] == "stop"
    sentence = chunks[-3]["choices"][0]["delta"]["content"]
    assert sentence == "\n\n" + WORKING_TEXT.format(run_id=run_id), "answer text had left: the sentence is a new paragraph"
    sent = _content(chunks[:-3])
    assert len(sent) >= 600 and answer.startswith(sent), "the text that left is the answer's start, in order"
    assert not any(isinstance(c, dict) and "error" in c for c in chunks)


@postgres
def test_openai_a_run_whose_output_is_a_json_object_answers_its_json_text_not_500(api_db: PgSchema, tmp_path: Path) -> None:
    """G4 run 5, X03 r1: `POST /v1/chat/completions` answered 500 (`TypeError: Object of type mappingproxy is not JSON
    serializable` at delivery_openai.py `final_text`): a run's object output is read-only after validation (contracts.py
    `_JsonValue`), and `json.dumps` cannot read the proxy. The answer is the object's JSON text."""
    root = delivery_client(tmp_path, widget=False)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        import asyncio
        async with serving_delivery(settings, root, replies=[]) as api:
            async def finish_with_an_object() -> None:
                for _ in range(200):
                    rows = await mine(api, "SELECT run_id FROM runs")
                    if rows:
                        async with api.host.engine.begin() as connection:
                            await connection.execute(text(
                                "UPDATE runs SET status = 'completed', result = CAST(:o AS jsonb) WHERE run_id = :r"),
                                {"r": rows[0]["run_id"], "o": json.dumps({"files": {"CLAUDE.md": "# Team rules"}, "count": 1})})
                        return
                    await asyncio.sleep(0.02)
            finisher = asyncio.create_task(finish_with_an_object())
            reply = await api.client.post("/v1/chat/completions", headers=ALICE, json=chat(user("the files as JSON")))
            await finisher
            return reply

    reply = on_the_host(root, scenario())
    assert reply.status_code == 200, reply.text
    content = reply.json()["choices"][0]["message"]["content"]
    assert json.loads(content) == {"files": {"CLAUDE.md": "# Team rules"}, "count": 1}


def test_openai_final_text_answers_a_question_card_with_its_text_and_other_objects_with_their_json() -> None:
    """`/v1` and MCP read the answer through `final_text`, which gave a question card as its JSON (owner, 2026-11-08,
    the chat page of agent-aqt4aa). A card is its questions and numbered choices; other data stays JSON (X03 r1 above)."""
    from types import SimpleNamespace
    from agentogami.hosts.delivery_openai import final_text
    card = {"questions": [{"question": "What would you like me to research?", "choices": ["Iran", "Korea"], "multi_select": False}]}

    def run(output, status="completed", partial=None):
        return SimpleNamespace(model_dump=lambda **_: {"output": output, "partial": partial}, status=SimpleNamespace(value=status))

    assert final_text(run(card)) == "What would you like me to research?\n\n1. Iran\n2. Korea"
    assert json.loads(final_text(run({"count": 1}))) == {"count": 1}
    assert final_text(run("text")) == "text"
    assert final_text(run(None, "limit_reached", "partial text")) == "partial text"
    assert final_text(run(None, "failed", "the model's note")) == ""


def test_joinable_run_joins_only_the_callers_own_question_and_one_that_just_ended() -> None:
    """review: the run that held the session is joined when it is the caller's, in that session, with that exact message,
    and a root run, even if it ended between the conflict and the read (a 409 then would make an SDK retry and pay twice).
    Anything else is not joined: another subject, another session, another message, a child run, a run not found, a conflict
    of another kind."""
    import asyncio
    from types import SimpleNamespace
    from contextlib import asynccontextmanager
    from agentogami.contracts import Conflict, ConflictKind, NotFound, PrincipalKind, RunStatus
    from agentogami.hosts.delivery_openai import joinable_run

    me = SimpleNamespace(client_id="c", tenant_id="t", subject_id="alice", kind=PrincipalKind.USER, scopes=frozenset(), roles=frozenset())
    def run(**more):
        base = dict(run_id="run_1", principal=SimpleNamespace(subject_id="alice"), session_id="oai-s", input="the question",
                    parent_run_id=None, status=RunStatus.COMPLETED)
        return SimpleNamespace(**{**base, **more})

    def kernel(found):
        @asynccontextmanager
        async def units(_scope):
            async def get(_run_id):
                if found is None:
                    raise NotFound("no run")
                return found
            yield SimpleNamespace(runs=SimpleNamespace(get=get))
        return SimpleNamespace(host=SimpleNamespace(units=units))

    busy = Conflict(ConflictKind.SESSION_BUSY, "busy", active_run_id="run_1", status=RunStatus.RUNNING)
    async def joined(found, conflict=busy, text="the question", session="oai-s"):
        return await joinable_run(kernel(found), me, conflict, session, text)
    assert asyncio.run(joined(run())) == "run_1", "one that ended a moment ago is joined: it answers at once"
    assert asyncio.run(joined(run(status=RunStatus.RUNNING))) == "run_1"
    assert asyncio.run(joined(run(principal=SimpleNamespace(subject_id="bob")))) is None
    assert asyncio.run(joined(run(), session="oai-other")) is None
    assert asyncio.run(joined(run(), text="another question")) is None
    assert asyncio.run(joined(run(parent_run_id="run_0"))) is None
    assert asyncio.run(joined(None)) is None
    assert asyncio.run(joined(run(), conflict=Conflict(ConflictKind.REQUEST_KEY_REUSED, "reused"))) is None


def test_run_view_shows_a_cut_short_run_as_the_fixed_sentence_never_its_partial() -> None:
    """review: `GET /v1/runs/<id>` (developer_gateway.run_view) tells a run cut short at a limit as `LIMIT_TEXT`, with no
    partial: the saved partial is the note the model wrote beside a tool call."""
    import asyncio
    from types import SimpleNamespace
    from agentogami.contracts import RunStatus
    from agentogami.hosts.delivery_openai import LIMIT_TEXT
    from agentogami.hosts.developer_gateway import run_view

    note = "Let me search the documents first."
    record = {"run_id": "run_1", "status": "limit_reached", "output": note, "partial": note, "limit_reason": "model_requests",
              "usage": {"settled": 1}}
    current = SimpleNamespace(status=RunStatus.LIMIT_REACHED, run_id="run_1", model_dump=lambda mode: dict(record))
    body = asyncio.run(run_view(None, None, current))
    assert (body["output"], body["partial"], body["limit_reason"]) == (LIMIT_TEXT, None, "model_requests")
    assert note not in repr(body) and "usage" not in body
