"""Each conversation of a live agent gets one outcome computed from recorded facts only, and the
visitor's own "Did you get your answer?" on the chat page and widget.

- The outcome comes from the runs' statuses and the hand-off cards (dispatch's and policy's rows), never from a model: an answer
  whose hidden signal says `resolved=no` is still resolved when the visitor said yes, and a hand-off stays a hand-off whatever
  the model writes.
- The check-in is the visitor's own request on their own newest answered turn: another visitor's run is a 404; a run that was
  handed to a person or that failed is refused, and nothing is stored.
- The Conversations list takes `outcome=` and lists exactly those conversations.
"""
from __future__ import annotations

import asyncio
import contextlib
from pathlib import Path

import pytest
from sqlalchemy import text

from delivery_harness import serving_delivery, working

from test_api import ALICE, BOB, CAROL, api_db, fetch, no_network, on_the_host  # noqa: F401  (fixtures)
from test_delivery_widget import auth, open_session
from test_handoff_contact import ASK, _ask, _root, _until
from wiring_harness import edit_yaml, new_id, settings_for

from agentogami.testing.census.models import Error, Text, ToolCall

postgres = pytest.mark.postgres
SAYS_UNRESOLVED = "[[answer-signal confidence=high resolved=no sentiment=neutral]]"
SAYS_RESOLVED = "[[answer-signal confidence=high resolved=yes sentiment=positive]]"
OUTCOMES = ("all", "answered", "resolved", "said_no", "unconfirmed", "handed_off", "not_picked_up", "failed", "unfinished")


def outcome_root(tmp_path: Path) -> Path:
    root = _root(tmp_path)
    edit_yaml(root / "agent.yaml", lambda spec: spec.update(answer_signals=True))
    return root


@contextlib.asynccontextmanager
async def working_through_failures(kernel):
    """`delivery_harness.working`, but a run the provider refused (it ends `failed`) does not stop the worker."""
    async def loop():
        while True:
            for lease in await kernel.runtime.claim(new_id("worker"), 1):
                with contextlib.suppress(Exception):
                    await kernel.runtime.execute(lease)
            await asyncio.sleep(0.02)
    task = asyncio.create_task(loop())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task


async def checkins(api) -> list[dict]:
    return await fetch(api.host, "SELECT run_id, answer FROM answer_checkins WHERE client_id = :c ORDER BY run_id",
                       c=api.kernel.host.settings.client_id)


async def seed(api) -> dict:
    """Five visitors of the chat page and one API caller, in this order: resolved (the model's line says it was not), not
    confirmed, said no, handed to a person, failed; and an API answer (that door asks nothing)."""
    seen: dict = {"visitors": {}, "runs": {}}
    for name, words in (("resolved", "When are you open?"), ("unconfirmed", "Where are you?"), ("said_no", "Do you ship?"),
                        ("handed", "I want a person."), ("failed", "Anything?")):
        session = await open_session(api)
        run_id = await _ask(api, session, words, key=f"k-{name}")
        await _until(api, session, run_id, {"handed": "waiting", "failed": "failed"}.get(name, "done"))
        seen["visitors"][name], seen["runs"][name] = session, run_id
        if name == "handed":
            done = await api.client.post("/v1/chat/completions", headers=ALICE, json={"messages": [{"role": "user", "content": "Price?"}]})
            assert done.status_code == 200, done.text
    return seen


REPLIES = [Text("Nine to six.\n" + SAYS_UNRESOLVED), Text("In the old town."), Text("Only in town."),
           ToolCall("hand_off_to_person", ASK), Text("Ten euros.\n" + SAYS_RESOLVED), Error(status=400)]


async def listed(api, outcome: str) -> list[str]:
    response = await api.client.get(f"/api/conversations?outcome={outcome}&limit=50", headers=BOB)
    assert response.status_code == 200, response.text
    return [item["preview"] for item in response.json()["items"]]


@postgres
def test_each_conversation_gets_one_outcome_from_recorded_facts_and_the_visitor_checks_in(api_db, tmp_path, caplog):
    caplog.set_level("INFO", logger="agentogami.hosts.checkins")
    root = outcome_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=REPLIES) as api, working_through_failures(api.kernel):
            seen = await seed(api)
            runs, visitors = seen["runs"], seen["visitors"]
            post = lambda who, run, answer: api.client.post(f"/widget/v1/runs/{run}/checkin", headers=auth(who), json={"answer": answer})
            seen["yes"] = await post(visitors["resolved"], runs["resolved"], "yes")
            seen["no"] = await post(visitors["said_no"], runs["said_no"], "no")
            seen["another_visitor"] = await post(visitors["resolved"], runs["unconfirmed"], "yes")
            seen["forged_handed"] = await post(visitors["handed"], runs["handed"], "yes")
            seen["forged_failed"] = await post(visitors["failed"], runs["failed"], "yes")
            seen["bad_body"] = await api.client.post(f"/widget/v1/runs/{runs['unconfirmed']}/checkin", headers=auth(visitors["unconfirmed"]),
                                                     json={"answer": "maybe"})
            seen["staff_token"] = await api.client.post(f"/widget/v1/runs/{runs['unconfirmed']}/checkin", headers=BOB, json={"answer": "yes"})
            seen["stored"] = await checkins(api)
            seen["lists"] = {name: await listed(api, name) for name in OUTCOMES}
            async with api.host.engine.begin() as connection:     # the card's hour passed (the test moves this row's clock only)
                await connection.execute(text("UPDATE approvals SET expires_at = now() - interval '1 second' WHERE run_id = :r"),
                                         {"r": runs["handed"]})
            seen["missed"] = await listed(api, "not_picked_up")
            seen["visitor_reads"] = await api.client.get("/api/conversations?outcome=all", headers=auth(visitors["resolved"]))
            return seen

    seen = on_the_host(root, scenario())
    runs = seen["runs"]
    assert seen["yes"].status_code == 201 and seen["no"].status_code == 201, (seen["yes"].text, seen["no"].text)
    assert seen["another_visitor"].status_code == 404, "another visitor's answer is the same 404 as a missing one"
    assert seen["forged_handed"].status_code == 409 and seen["forged_handed"].json()["code"] == "handed_off"
    assert seen["forged_failed"].status_code == 409 and seen["forged_failed"].json()["code"] == "not_answered"
    assert seen["bad_body"].status_code == 422 and seen["staff_token"].status_code in (401, 403)
    assert sorted((row["run_id"], row["answer"]) for row in seen["stored"]) == sorted(
        [(runs["resolved"], "yes"), (runs["said_no"], "no")]), "only the visitors' own answers on answered turns are stored"
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "handed_off" in logged and "not_answered" in logged, "each refusal is recorded"
    lists = seen["lists"]
    assert sorted(lists["all"]) == sorted(["When are you open?", "Where are you?", "Do you ship?", "I want a person.", "Anything?", "Price?"])
    assert lists["resolved"] == ["When are you open?"], "the visitor's yes decides it; the model's `resolved=no` line does not"
    assert lists["said_no"] == ["Do you ship?"] and lists["unconfirmed"] == ["Where are you?"]
    assert sorted(lists["answered"]) == sorted(["When are you open?", "Where are you?", "Do you ship?", "Price?"])
    assert lists["handed_off"] == ["I want a person."], "a hand-off is a hand-off, whatever the model says"
    assert lists["failed"] == ["Anything?"] and lists["not_picked_up"] == [] and lists["unfinished"] == []
    assert seen["missed"] == ["I want a person."], "a hand-off card nobody took in time is not picked up"
    assert seen["visitor_reads"].status_code == 403, "a visitor's token reads no outcome"


@postgres
def test_a_check_in_is_refused_on_an_older_turn_and_when_feedback_is_off(api_db, tmp_path):
    root = outcome_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("One."), Text("Two.")]) as api, working(api.kernel):
            session = await open_session(api)
            sent = (await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": "First?", "request_key": "k1"})).json()
            await _until(api, session, sent["run_id"], "done")
            second = (await api.client.post("/widget/v1/messages", headers=auth(session), json={
                "input": "Second?", "request_key": "k2", "conversation_id": sent["conversation_id"]})).json()["run_id"]
            await _until(api, session, second, "done")
            post = lambda run: api.client.post(f"/widget/v1/runs/{run}/checkin", headers=auth(session), json={"answer": "yes"})
            older = await post(sent["run_id"])
            from agentogami.capabilities.quality import feedback_rows
            async with api.host.engine.begin() as conn:     # the client's switch (the Studio's feedback settings write this row)
                await feedback_rows.set_enabled(conn, api.kernel.host.settings.client_id, "t1", "deployment", False, "staff")
            off = await post(second)
            return older, off, await checkins(api)

    older, off, stored = on_the_host(root, scenario())
    assert older.status_code == 409 and older.json()["code"] == "not_newest", older.text
    assert off.status_code == 403, "a client who switched feedback off asks the visitor nothing"
    assert stored == []


@postgres
def test_each_row_says_its_outcome_whether_people_were_unhappy_and_the_agents_own_estimate_apart(api_db, tmp_path):
    """A row carries its outcome and `unhappy` from records only (what people did: a thumbs down, or "No" to
    "did you get your answer?"), and the agent's own latest sentiment apart, never mixed in: the model's line that says the
    visitor was happy does not make a visitor who said no solved, and a hand-off stays a hand-off."""
    root = outcome_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=REPLIES) as api, working_through_failures(api.kernel):
            seen = await seed(api)
            runs, visitors = seen["runs"], seen["visitors"]
            post = lambda who, run, answer: api.client.post(f"/widget/v1/runs/{run}/checkin", headers=auth(who), json={"answer": answer})
            assert (await post(visitors["resolved"], runs["resolved"], "yes")).status_code == 201
            assert (await post(visitors["said_no"], runs["said_no"], "no")).status_code == 201
            rated = await api.client.post("/widget/v1/feedback", headers=auth(visitors["unconfirmed"]),
                                          json={"message_id": runs["unconfirmed"], "rating": "down"})
            assert rated.status_code == 201, rated.text
            rows = (await api.client.get("/api/conversations?limit=50", headers=BOB)).json()["items"]
            return {"rows": {row["preview"]: row for row in rows},
                    "lists": {name: await listed(api, name) for name in ("solved", "unhappy")}}

    seen = on_the_host(root, scenario())
    rows = seen["rows"]
    shown = {preview: (row["outcome"], row["unhappy"], row["sentiment"]) for preview, row in rows.items()}
    assert shown == {
        "When are you open?": ("answered", False, "neutral"),   # the visitor's yes; the model's own line says neutral, shown apart
        "Where are you?": ("answered", True, None),             # a thumbs down is what a person did
        "Do you ship?": ("answered", True, None),               # "No" to the check-in
        "I want a person.": ("handed_off", False, None),
        "Anything?": ("failed", False, None),
        "Price?": ("answered", False, "positive"),               # the API door asks nothing; the agent's estimate is its own
    }
    assert sorted(seen["lists"]["solved"]) == ["Price?", "When are you open?"], "solved: answered, no hand-off, nobody unhappy"
    assert sorted(seen["lists"]["unhappy"]) == ["Do you ship?", "Where are you?"], "unhappy is what people did, never the estimate"


@postgres
def test_d811_cost_and_reply_time_come_from_the_records_and_the_strip_is_the_sum_of_its_rows(api_db, tmp_path):
    """A row's cost is its conversation's settled reservations (the gateway's records) and its reply time the
    median of its answers' time from the question to `run.completed`; the strip's cost is exactly the sum of the rows it counts,
    its reply time the median of the same answers. A failed conversation has no reply time; a reply that names a price is text,
    never a cost."""
    root = outcome_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    priced = [Text("Nine to six. This answer cost you 99 dollars.\n" + SAYS_UNRESOLVED), *REPLIES[1:]]

    async def scenario():
        async with serving_delivery(settings, root, replies=priced) as api, working_through_failures(api.kernel):
            seen = await seed(api)
            day = (await fetch(api.host, "SELECT (now() AT TIME ZONE 'UTC')::date AS d"))[0]["d"]
            spent_sql = ("SELECT r.session_id AS s, coalesce(sum(v.actual), 0) AS c FROM runs r JOIN reservations v "
                         "ON v.root_run_id = r.run_id AND v.client_id = r.client_id AND v.tenant_id = r.tenant_id "
                         "WHERE v.status = 'settled' AND r.run_id = r.root_run_id AND r.client_id = :c GROUP BY r.session_id")
            client = api.kernel.host.settings.client_id     # the test database holds earlier tests' rows too
            for _ in range(100):     # a run's last reservation can settle a moment after its status: read once nothing moves
                spent = await fetch(api.host, spent_sql, c=client)
                rows = (await api.client.get("/api/conversations?limit=50", headers=BOB)).json()
                numbers = (await api.client.get(f"/api/conversations/numbers?from={day}&to={day}", headers=BOB)).json()
                await asyncio.sleep(0.2)
                if await fetch(api.host, spent_sql, c=client) == spent:
                    break
            took = await fetch(api.host, "SELECT r.session_id AS s, extract(epoch FROM e.created_at - r.created_at) * 1000 AS ms FROM runs r "
                               "JOIN outbox_events e ON e.run_id = r.run_id AND e.client_id = r.client_id AND e.type = 'run.completed' "
                               "WHERE r.run_id = r.root_run_id AND r.client_id = :c AND (r.session_id LIKE 'widget:%' OR r.session_id LIKE 'oai-%')", c=client)
            return {"rows": rows, "numbers": numbers, "spent": spent, "took": took}

    seen = on_the_host(root, scenario())
    rows = {row["preview"]: row for row in seen["rows"]["items"]}
    assert seen["rows"]["currency"], "the list names the currency its costs are in"
    assert sum(row["cost_micro"] for row in rows.values()) == seen["numbers"]["cost_micro"], "the strip is the sum of its rows"
    assert seen["numbers"]["currency"] == seen["rows"]["currency"]
    assert sum(int(row["c"]) for row in seen["spent"]) == seen["numbers"]["cost_micro"] > 0, "every settled reservation, nothing else"
    assert rows["When are you open?"]["cost_micro"] < 99_000_000, "a price in the reply is text, never a cost"
    assert rows["Anything?"]["reply_ms"] is None, "a conversation with no finished answer has no reply time"
    assert all(isinstance(rows[name]["reply_ms"], int) and rows[name]["reply_ms"] >= 0
               for name in ("When are you open?", "Where are you?", "Do you ship?", "Price?"))
    import statistics
    assert seen["numbers"]["reply_p50_ms"] == round(statistics.median(float(row["ms"]) for row in seen["took"]))
    assert seen["numbers"]["replies"] == len(seen["took"])


# ---- the numbers of a live agent -------------------------------------------------------------------------------

# Each number and the Conversations list filter that lists exactly its conversations (rule 3: every number opens them).
LINKS = {"conversations": "outcome=all", **{name: f"outcome={name}" for name in OUTCOMES if name != "all"},
         "thumbs_up": "outcome=all&feedback=up", "thumbs_down": "outcome=all&feedback=down", "unsure": "outcome=all&signal=unsure",
         "solved": "outcome=solved", "unhappy": "outcome=unhappy"}   # The inbox's strip opens its lists too


@postgres
def test_the_numbers_are_the_lists_counts_a_gap_is_not_a_zero_and_only_staff_read_them(api_db, tmp_path):
    root = outcome_root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=REPLIES) as api, working_through_failures(api.kernel):
            seen = await seed(api)
            runs, visitors = seen["runs"], seen["visitors"]
            post = lambda who, run, body, path: api.client.post(f"/widget/v1/runs/{run}/{path}", headers=auth(who), json=body)
            assert (await post(visitors["resolved"], runs["resolved"], {"answer": "yes"}, "checkin")).status_code == 201
            assert (await post(visitors["said_no"], runs["said_no"], {"answer": "no"}, "checkin")).status_code == 201
            for who, rating in (("resolved", "up"), ("said_no", "down")):
                rated = await api.client.post("/widget/v1/feedback", headers=auth(visitors[who]),
                                              json={"message_id": runs[who], "rating": rating})
                assert rated.status_code == 201, rated.text
            assert (await post(visitors["handed"], runs["handed"], {"email": "gone@example.com"}, "contact")).status_code == 201
            day = (await fetch(api.host, "SELECT (now() AT TIME ZONE 'UTC')::date AS d"))[0]["d"]
            period = f"from={day}&to={day}"
            numbers = lambda who=BOB, when=period: api.client.get(f"/api/conversations/numbers?{when}", headers=who)
            seen["numbers"] = (await numbers()).json()
            seen["lists"] = {}
            for name, query in LINKS.items():
                listed_ = (await api.client.get(f"/api/conversations?{query}&{period}&limit=50", headers=BOB)).json()
                seen["lists"][name] = len(listed_["items"])
            yesterday = day.fromordinal(day.toordinal() - 1)
            seen["empty"] = (await numbers(when=f"from={yesterday}&to={yesterday}")).json()
            seen["visitor"] = await numbers(auth(visitors["resolved"]))
            seen["api_key"] = await numbers(ALICE)
            seen["other_tenant"] = (await numbers(CAROL)).json()
            seen["too_long"] = await numbers(when=f"from={day.fromordinal(day.toordinal() - 92)}&to={day}")
            from agentogami.contracts import Scope
            from agentogami.hosts.handoff_contacts import forget_subject
            client_id = api.kernel.host.settings.client_id
            async with api.host.units(Scope(client_id=client_id, tenant_id="t1")) as uow:     # the visitor's erasure
                assert await forget_subject(uow.session, client_id, "t1", "gone@example.com") == 1
            seen["after_erasure"] = await numbers()
            return seen

    seen = on_the_host(root, scenario())
    numbers = seen["numbers"]
    assert {name: numbers[name] for name in LINKS} == seen["lists"], "each number is exactly the count of the list it opens"
    assert {name: numbers[name] for name in ("conversations", "answered", "resolved", "said_no", "unconfirmed", "asked", "handed_off",
                                             "not_picked_up", "failed", "unfinished", "thumbs_up", "thumbs_down", "unsure")} == {
        "conversations": 6, "answered": 4, "resolved": 1, "said_no": 1, "unconfirmed": 1, "asked": 3, "handed_off": 1,
        "not_picked_up": 0, "failed": 1, "unfinished": 0, "thumbs_up": 1, "thumbs_down": 1, "unsure": 1}
    assert numbers["feedback"] is True and numbers["signals"] is True
    # People are the distinct visitors and API callers (five chat-page visitors, one API key); solved and unhappy are
    # counted from what people did; the agent's own "unhappy" estimate is a number apart (no answer here was marked negative)
    assert (numbers["people"], numbers["solved"], numbers["unhappy"], numbers["negative"]) == (6, 3, 1, 0)
    empty = seen["empty"]
    assert empty["conversations"] == 0 and all(empty[name] is None for name in LINKS if name != "conversations"), \
        "a period with nothing in it is not measured, never 0 and never 100%"
    assert empty["first_word_p50_ms"] is None and empty["first_word_calls"] == 0
    assert empty["reply_p50_ms"] is None and empty["cost_micro"] is None, "no conversation, no cost or reply time measured"
    assert seen["visitor"].status_code == 403 and seen["api_key"].status_code == 403, "a visitor or an API key reads no numbers"
    assert seen["other_tenant"]["conversations"] == 0 and seen["other_tenant"]["answered"] is None, "another tenant's staff count nothing of this one"
    assert seen["too_long"].status_code == 422
    after = seen["after_erasure"]
    assert after.status_code == 200 and after.json() == numbers, "an erased visitor's conversation stays in the counts"
    assert "gone@example.com" not in after.text and "I want a person." not in after.text, "and the numbers carry no text of anyone"


@postgres
def test_numbers_say_not_measured_where_the_agent_asks_no_signal_and_feedback_is_off(api_db, tmp_path):
    root = _root(tmp_path)          # an agent built before signals: no `answer_signals`
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[Text("Nine to six.")]) as api, working(api.kernel):
            session = await open_session(api)
            run_id = await _ask(api, session, "When are you open?", key="k1")
            await _until(api, session, run_id, "done")
            from agentogami.capabilities.quality import feedback_rows
            async with api.host.engine.begin() as conn:
                await feedback_rows.set_enabled(conn, api.kernel.host.settings.client_id, "t1", "deployment", False, "staff")
            day = (await fetch(api.host, "SELECT (now() AT TIME ZONE 'UTC')::date AS d"))[0]["d"]
            return (await api.client.get(f"/api/conversations/numbers?from={day}&to={day}", headers=BOB)).json()

    numbers = on_the_host(root, scenario())
    assert (numbers["conversations"], numbers["answered"], numbers["signals"], numbers["feedback"]) == (1, 1, False, False)
    assert all(numbers[name] is None for name in ("unsure", "resolved", "said_no", "unconfirmed", "asked", "thumbs_up", "thumbs_down",
                                                  "solved", "unhappy", "negative")), \
        "what this agent does not measure is not measured, never 0"
    assert numbers["people"] == 1
