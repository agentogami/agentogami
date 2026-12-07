"""No hand-off may leave the visitor unreachable.

A live agent hands a visitor to a person (`hand_off_to_person`, a card on the staff desk). The visitor's door (the
public chat page and the widget share `/widget/v1`) says the run handed them to a person and asks how to reach them; what they
type is stored with the card by `hosts/handoff_contacts.py` alone and shown to staff with the request. A signed visitor is not
asked. A hand-off nobody took stays on the desk as "not picked up", and the visitor reads the platform's own line saying so.

The attacks: a contact in the model's text is not stored; another visitor or another tenant's staff never reads or writes it;
an invalid contact is refused with a clear sentence; an end user's erasure removes it; the model never sees it.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from sqlalchemy import text

from delivery_harness import delivery_client, serving_delivery, widget_block, working
from test_api import BOB, CAROL, api_db, fetch, no_network, on_the_host  # noqa: F401  (fixtures)
from test_delivery_widget import auth, open_session, sign
from wiring_harness import edit_yaml, settings_for

from agentogami.hosts.handoff_contacts import CONTACT_REFUSED, contacts_of, forget_subject
from agentogami.hosts.run_refusal import NOT_PICKED_UP_ENGLISH, NOT_PICKED_UP_PERSIAN
from agentogami.testing.census.models import Text, ToolCall

postgres = pytest.mark.postgres
ASK = {"reason": "visitor_asked", "summary": "Wants a person about a refund of order 1137."}


def _root(tmp_path: Path, **widget) -> Path:
    root = delivery_client(tmp_path, widget=widget_block(scopes=["text.read", "handoff.ask"], **widget))

    def spec(raw):
        raw.update(profile="act", capabilities={**raw.get("capabilities", {}), "handoff": {}})
        raw["policy"] = {"approvals": {"hand_off_to_person": {"reviewers": {"role": "supervisor", "not_requester": True}}}}
    edit_yaml(root / "agent.yaml", spec)

    def deploy(raw):
        tokens = raw["identity"]["tokens"]
        tokens[1].update(client_staff=True, roles=["supervisor"])     # bob, staff of t1 (the widget's account)
        tokens[2].update(client_staff=True, roles=["supervisor"])     # carol, staff of another tenant t2
    edit_yaml(root / "deploy" / "dev.yaml", deploy)
    return root


async def _until(api, session, run_id, state, tries=400):
    for _ in range(tries):
        view = (await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json()
        if view["state"] == state:
            return view
        await asyncio.sleep(0.02)
    raise AssertionError(f"run {run_id} never reached {state}: {view}")


async def _ask(api, session, words="I want to talk to a person.", key="k1"):
    sent = await api.client.post("/widget/v1/messages", headers=auth(session), json={"input": words, "request_key": key})
    assert sent.status_code == 202, sent.text
    return sent.json()["run_id"]


async def _contacts(api):
    return await fetch(api.host, "SELECT approval_id, subject_id, kind, contact, name FROM handoff_contacts WHERE client_id = :c",
                       c=api.kernel.host.settings.client_id)


@postgres
def test_a_visitor_handed_to_a_person_leaves_a_contact_staff_see_it_and_the_model_never_does(api_db, tmp_path, caplog):
    caplog.set_level("INFO", logger="agentogami.hosts.handoff_contacts")
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    replies = [Text("Sure. You can also write to me at model.said@evil.test."), ToolCall("hand_off_to_person", ASK),
               Text("The team has your request and will follow up.")]

    async def scenario():
        async with serving_delivery(settings, root, replies=replies) as api, working(api.kernel):
            seen = {}
            session = await open_session(api)
            first = await _ask(api, session, "Hello, my email is typed.by.visitor@example.com", "k0")
            await _until(api, session, first, "done")
            run_id = await _ask(api, session)
            seen["waiting"] = await _until(api, session, run_id, "waiting")
            seen["before"] = await _contacts(api)
            seen["desk_before"] = (await api.client.get("/api/staff-desk", headers=BOB)).json()["approvals"]
            other = await open_session(api)
            seen["other_visitor"] = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(other),
                                                          json={"email": "intruder@example.com"})
            seen["left"] = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session),
                                                 json={"email": " Sara.K@Example.com ", "name": "Sara"})
            seen["after"] = (await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json()
            seen["desk"] = (await api.client.get("/api/staff-desk", headers=BOB)).json()["approvals"]
            seen["other_tenant_desk"] = (await api.client.get("/api/staff-desk", headers=CAROL)).json()
            [card] = [item for item in seen["desk"] if item["run_id"] == run_id]
            decided = await api.client.post(f"/api/approvals/{card['approval_id']}", headers=BOB, json={
                "decision": "approve", "revision": card["revision"], "digest": card["digest"]})
            assert decided.status_code == 200, decided.text
            await _until(api, session, run_id, "done")
            seen["prompts"] = [request.body.decode() for request in api.transport.requests]
            seen["rows"] = await _contacts(api)
            return seen

    seen = on_the_host(root, scenario())
    assert seen["waiting"]["handoff"] == {"state": "waiting", "contact": "none"}, seen["waiting"]
    assert seen["before"] == [], "nothing the model or the visitor wrote in the chat is stored as a contact"
    [before] = [item for item in seen["desk_before"] if item["kind"] == "handoff"]
    assert before["reach"] == {"kind": "none", "value": None, "name": None}, "staff see there is no way to reach the visitor"
    assert seen["other_visitor"].status_code == 404, "another visitor's run is the same 404 as a missing one"
    assert seen["left"].status_code == 201, seen["left"].text
    assert seen["left"].json() == {"stored": True, "kind": "email", "shown": "s***@example.com"}
    assert seen["after"]["handoff"] == {"state": "waiting", "contact": "given"}
    [card] = [item for item in seen["desk"] if item["kind"] == "handoff"]
    assert card["reach"] == {"kind": "email", "value": "sara.k@example.com", "name": "Sara"}
    assert seen["other_tenant_desk"]["approvals"] == [] and seen["other_tenant_desk"]["missed"] == [], \
        "another tenant's staff read no card and no contact"
    assert [(row["kind"], row["contact"]) for row in seen["rows"]] == [("email", "sara.k@example.com")]
    assert not any("sara.k@example.com" in body.lower() for body in seen["prompts"]), "the contact is never put into a prompt"
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert "s***@example.com" in logged and "sara.k" not in logged.lower(), "the log carries the contact masked, never in full"


@postgres
def test_an_invalid_contact_is_refused_with_a_clear_sentence_and_nothing_is_stored(api_db, tmp_path):
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[ToolCall("hand_off_to_person", ASK)]) as api, working(api.kernel):
            session = await open_session(api)
            run_id = await _ask(api, session)
            await _until(api, session, run_id, "waiting")
            answers = [await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session), json=body) for body in (
                {"email": "not an address"}, {"phone": "12"}, {"email": "a@example.com", "phone": "+491701234567"}, {},
                {"email": "a@example.com", "role": "admin"}, {"email": "a@example.com\nBcc: b@example.com"})]
            phone = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session),
                                          json={"phone": "۰۹۱۲ ۳۴۵ ۶۷۸۹"})
            return answers, phone, await _contacts(api)

    answers, phone, rows = on_the_host(root, scenario())
    for answer in answers:
        assert answer.status_code == 422 and answer.json() == {"detail": CONTACT_REFUSED, "code": "invalid_contact"}, answer.text
    assert phone.status_code == 201, "a Persian-digit phone number is read as the digits a person dials"
    assert [(row["kind"], row["contact"]) for row in rows] == [("phone", "09123456789")]


@postgres
def test_a_signed_visitor_is_not_asked_and_staff_see_the_signed_id(api_db, tmp_path):
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[ToolCall("hand_off_to_person", ASK)]) as api, working(api.kernel):
            session = await open_session(api, sign("customer-42"))
            run_id = await _ask(api, session)
            view = await _until(api, session, run_id, "waiting")
            refused = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session),
                                            json={"email": "someone.else@example.com"})
            desk = (await api.client.get("/api/staff-desk", headers=BOB)).json()["approvals"]
            return view, refused, desk, await _contacts(api)

    view, refused, desk, rows = on_the_host(root, scenario())
    assert view["handoff"] == {"state": "waiting", "contact": "signed"}
    assert refused.status_code == 409 and refused.json()["code"] == "identified"
    assert rows == []
    [card] = [item for item in desk if item["kind"] == "handoff"]
    assert card["reach"] == {"kind": "signed", "value": "customer-42", "name": None}


@postgres
@pytest.mark.parametrize("language", ["en", "fa"])
def test_a_hand_off_nobody_took_stays_listed_and_the_visitor_is_told_the_truth(api_db, tmp_path, language):
    root = _root(tmp_path, language=language)
    settings = settings_for(api_db, tmp_path, root)
    words = NOT_PICKED_UP_ENGLISH if language == "en" else NOT_PICKED_UP_PERSIAN

    async def scenario():
        async with serving_delivery(settings, root, replies=[ToolCall("hand_off_to_person", ASK)]) as api, working(api.kernel):
            session = await open_session(api)
            run_id = await _ask(api, session)
            await _until(api, session, run_id, "waiting")
            async with api.host.engine.begin() as connection:     # the card's hour passed (the test moves this row's clock only)
                await connection.execute(text("UPDATE approvals SET expires_at = now() - interval '1 second' WHERE run_id = :r"),
                                         {"r": run_id})
            silent = (await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json()
            left = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session), json={"phone": "+49 170 1234567"})
            told = (await api.client.get(f"/widget/v1/runs/{run_id}", headers=auth(session))).json()
            desk = (await api.client.get("/api/staff-desk", headers=BOB)).json()
            return silent, left, told, desk

    silent, left, told, desk = on_the_host(root, scenario())
    assert silent["handoff"] == {"state": "not_picked_up", "contact": "none", "notice": f"{words[0]} {words[2]}"}, silent
    assert left.status_code == 201, "the visitor may still leave a contact after nobody took it"
    assert told["handoff"] == {"state": "not_picked_up", "contact": "given", "notice": f"{words[0]} {words[1]}"}, told
    assert [item for item in desk["approvals"] if item["kind"] == "handoff"] == [], "nothing waits for a decision any more"
    [missed] = desk["missed"]
    assert missed["kind"] == "handoff" and missed["args"] == ASK
    assert missed["reach"] == {"kind": "phone", "value": "+491701234567", "name": None}


@postgres
def test_an_end_users_erasure_removes_their_contacts_and_no_one_elses(api_db, tmp_path):
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    replies = [ToolCall("hand_off_to_person", ASK), ToolCall("hand_off_to_person", ASK)]

    async def scenario():
        async with serving_delivery(settings, root, replies=replies) as api, working(api.kernel):
            people = []
            for index, contact in enumerate(({"email": "gone@example.com"}, {"email": "kept@example.com"})):
                session = await open_session(api)
                run_id = await _ask(api, session, key=f"k{index}")
                await _until(api, session, run_id, "waiting")
                assert (await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session),
                                              json=contact)).status_code == 201
                people.append(session)
            client_id = api.kernel.host.settings.client_id
            from agentogami.contracts import Scope
            async with api.host.units(Scope(client_id=client_id, tenant_id="t1")) as uow:
                by_address = await forget_subject(uow.session, client_id, "t1", "Gone@Example.com")
            async with api.host.units(Scope(client_id=client_id, tenant_id="t2")) as uow:
                other_tenant = await forget_subject(uow.session, client_id, "t2", "kept@example.com")
                ids = [row["approval_id"] for row in await _contacts(api)]
                read_elsewhere = await contacts_of(uow.session, client_id, "t2", ids)   # review C1-5: the tenant filter
            return by_address, other_tenant, await _contacts(api), read_elsewhere

    by_address, other_tenant, rows, read_elsewhere = on_the_host(root, scenario())
    assert read_elsewhere == {}, "another tenant reads no contact, even naming the card"
    assert by_address == 1 and other_tenant == 0
    assert [row["contact"] for row in rows] == ["kept@example.com"], "another person's contact and another tenant stay"


@postgres
def test_a_contact_is_refused_once_the_team_took_the_hand_off(api_db, tmp_path):
    """A contact is taken while the hand-off waits or after nobody took it, never after the team answered it."""
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    replies = [ToolCall("hand_off_to_person", ASK), Text("The team has your request.")]

    async def scenario():
        async with serving_delivery(settings, root, replies=replies) as api, working(api.kernel):
            session = await open_session(api)
            run_id = await _ask(api, session)
            await _until(api, session, run_id, "waiting")
            [card] = [item for item in (await api.client.get("/api/staff-desk", headers=BOB)).json()["approvals"]
                      if item["run_id"] == run_id]
            assert (await api.client.post(f"/api/approvals/{card['approval_id']}", headers=BOB, json={
                "decision": "approve", "revision": card["revision"], "digest": card["digest"]})).status_code == 200
            await _until(api, session, run_id, "done")
            late = await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session), json={"email": "late@example.com"})
            return late, await _contacts(api)

    late, rows = on_the_host(root, scenario())
    assert late.status_code == 409 and late.json()["code"] == "decided", late.text
    assert rows == []


@postgres
def test_a_missed_hand_off_leaves_the_desk_after_seven_days_and_one_nobody_can_reach_carries_no_visitor_text(api_db, tmp_path):
    """The "not picked up" list holds a week (the rows' own clock is moved). An entry with no
    way to reach the visitor (none left, or the contact was erased) shows no question, summary or conversation: after an end
    user's erasure the list keeps nothing of them."""
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    replies = [ToolCall("hand_off_to_person", ASK) for _ in range(3)]

    async def scenario():
        async with serving_delivery(settings, root, replies=replies) as api, working(api.kernel):
            runs = []
            for index, (age, contact) in enumerate(((6, {"email": "six.days@example.com"}), (8, {"email": "eight.days@example.com"}),
                                                    (1, {"email": "erased@example.com"}))):
                session = await open_session(api)
                run_id = await _ask(api, session, words=f"Visitor question {index}", key=f"k{index}")
                await _until(api, session, run_id, "waiting")
                assert (await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session), json=contact)).status_code == 201
                async with api.host.engine.begin() as connection:
                    await connection.execute(text(f"UPDATE approvals SET expires_at = now() - interval '{age} days' WHERE run_id = :r"),
                                             {"r": run_id})
                runs.append(run_id)
            from agentogami.contracts import Scope
            client_id = api.kernel.host.settings.client_id
            async with api.host.units(Scope(client_id=client_id, tenant_id="t1")) as uow:
                await forget_subject(uow.session, client_id, "t1", "erased@example.com")
            return runs, (await api.client.get("/api/staff-desk", headers=BOB)).json()["missed"]

    (six, eight, erased), missed = on_the_host(root, scenario())
    by_run = {item["run_id"]: item for item in missed}
    assert set(by_run) == {six, erased}, "eight days old is off the list; six days and one day are on it"
    assert by_run[six]["question"] == "Visitor question 0" and by_run[six]["args"] == ASK
    gone = by_run[erased]
    assert gone["reach"]["kind"] == "none" and gone["question"] == "" and gone["conversation"] is None
    assert "summary" not in gone["args"], "nothing of the erased visitor's request stays on the list"


@postgres
def test_an_erased_visitors_hand_off_keeps_nothing_of_them_on_the_desk_signed_or_by_address_missed_or_waiting(api_db, tmp_path):
    """An end user's erasure leaves nothing of them on the staff desk.
    A signed visitor has no contact row, so their missed hand-off kept their signed id, question and summary for its 7 days; and
    an anonymous visitor erased by address while the card still waited kept their question and summary on the waiting list.
    Erased by subject (signed) or by address, the card stays listed with only its reason; another visitor's card is untouched."""
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)
    replies = [ToolCall("hand_off_to_person", ASK) for _ in range(3)]

    async def scenario():
        async with serving_delivery(settings, root, replies=replies) as api, working(api.kernel):
            signed = await open_session(api, sign("customer-42"))
            signed_run = await _ask(api, signed, words="Signed visitor question", key="k0")
            await _until(api, signed, signed_run, "waiting")
            async with api.host.engine.begin() as connection:     # nobody took it (the test moves this row's clock only)
                await connection.execute(text("UPDATE approvals SET expires_at = now() - interval '1 day' WHERE run_id = :r"),
                                         {"r": signed_run})
            waiting = []
            for index, address in enumerate(("gone.waiting@example.com", "kept@example.com"), start=1):
                session = await open_session(api)
                run_id = await _ask(api, session, words=f"Visitor question {index}", key=f"k{index}")
                await _until(api, session, run_id, "waiting")
                assert (await api.client.post(f"/widget/v1/runs/{run_id}/contact", headers=auth(session),
                                              json={"email": address})).status_code == 201
                waiting.append(run_id)
            before = (await api.client.get("/api/staff-desk", headers=BOB)).json()
            from agentogami.contracts import Scope
            client_id = api.kernel.host.settings.client_id
            async with api.host.units(Scope(client_id=client_id, tenant_id="t1")) as uow:
                await forget_subject(uow.session, client_id, "t1", "widget-user:customer-42")
                await forget_subject(uow.session, client_id, "t1", "Gone.Waiting@example.com")
            return signed_run, waiting, before, (await api.client.get("/api/staff-desk", headers=BOB)).json()

    signed_run, (gone_run, kept_run), before, after = on_the_host(root, scenario())
    [was] = [item for item in before["missed"] if item["run_id"] == signed_run]
    assert was["reach"]["value"] == "customer-42" and was["question"] == "Signed visitor question", "the case before erasure"
    [missed] = [item for item in after["missed"] if item["run_id"] == signed_run]
    assert missed["reach"] == {"kind": "none", "value": None, "name": None}
    assert missed["question"] == "" and missed["conversation"] is None and missed["args"] == {"reason": "visitor_asked"}
    cards = {item["run_id"]: item for item in after["approvals"] if item["kind"] == "handoff"}
    gone, kept = cards[gone_run], cards[kept_run]
    assert gone["reach"]["kind"] == "none" and gone["question"] == "" and gone["conversation"] is None
    assert gone["args"] == {"reason": "visitor_asked"}, "a card still waiting keeps only its reason once its visitor is erased"
    assert kept["question"] == "Visitor question 2" and kept["args"] == ASK and kept["reach"]["value"] == "kept@example.com"
    told = json.dumps(after)
    assert "customer-42" not in told and "Signed visitor question" not in told and "gone.waiting" not in told
    assert "Visitor question 1" not in told


@postgres
def test_the_visitors_stream_tells_the_page_to_read_again_when_the_run_starts_waiting_for_a_person(api_db, tmp_path):
    """An open chat page kept saying "Working on it" while the run waited on its
    hand-off, until a reload. Cause: the page reads the run again only on a `refresh` frame, and the hand-off's last refresh was
    `approval.requested`, which dispatch writes while the run is still running; the run becomes `waiting_approval` later, in the
    segment's end, whose only event `segment.ended` the visitor's stream dropped. The real events of a real hand-off, in their
    order, through the visitor's stream filter: a refresh must come at or after the status change."""
    import json as _json
    from agentogami.hosts.delivery_widget import ANSWER_HOLD_CHARS, AnswerFilter
    root = _root(tmp_path)
    settings = settings_for(api_db, tmp_path, root)

    async def scenario():
        async with serving_delivery(settings, root, replies=[ToolCall("hand_off_to_person", ASK)]) as api, working(api.kernel):
            session = await open_session(api)
            run_id = await _ask(api, session)
            await _until(api, session, run_id, "waiting")
            return await fetch(api.host, "SELECT type, payload FROM outbox_events WHERE run_id = :r ORDER BY seq", r=run_id)

    events = on_the_host(root, scenario())
    shown = AnswerFilter(ANSWER_HOLD_CHARS)
    frames = [(row["type"], [kind for kind, _ in shown.feed(
        f"event: {row['type']}\ndata: {_json.dumps({'payload': row['payload']})}\n\n".encode())]) for row in events]
    types = [kind for kind, _ in frames]
    ended = next(index for index, row in enumerate(events)
                 if row["type"] == "segment.ended" and row["payload"].get("end_reason") == "waiting_approval")
    assert types.index("approval.requested") < ended, "the card is asked for before the run stops to wait (the race)"
    assert any("refresh" in kinds for _, kinds in frames[ended:]), \
        f"no refresh frame at or after the run started waiting: the open page never learns it waits ({frames})"
