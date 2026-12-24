"""RF-53: the Studio's live Inbox (hosts/live_inbox.py): the writes the workspace's live agents wait on, and the
staff member's decision, both through the Go live deployer (a real `Deployer.serve_reads` on the spool; the served agent is
a stub of its staff desk and decision route, `test_staff_desk_served.py` runs the real ones).

- `test_staff_read_the_live_cards_and_a_decision_reaches_the_served_route_once_with_what_was_shown`
- `test_another_owners_staff_a_non_staff_owner_and_a_bad_decision_are_refused_and_nothing_reaches_the_agent`
- `test_a_served_conflict_a_gone_card_and_a_deployer_that_cannot_answer_are_said_plainly`
"""
from __future__ import annotations

import pytest

from test_api import ALICE, api_db, on_the_host  # noqa: F401
from test_studio_conversations import (OTHER, STAFF, DeployerThread, live_setup, staff_principal, studio, studio_client,
                                       workspace)
from tests.hosts.test_golive_reads import Served
from wiring_harness import settings_for
from agentogami.hosts import golive_reads

postgres = pytest.mark.postgres
DIGEST = "ab" * 32
CARD = {"kind": "write", "approval_id": "0123456789abcdef0123456789abcdef", "run_id": "run-live-9", "conversation": "cv_" + "a" * 32,
        "channel": "widget", "question": "Please cancel order 1007.", "asked": ["I ordered the wrong cake.", "Please cancel order 1007."], "tool": "cancel_order",
        "description": "Cancel one order in the shop, with order = 1007. This changes data in your system.",
        "args": {"order": 1007}, "resource_key": "custom:cancel_order", "digest": DIGEST, "revision": 0,
        "expires_at": "2026-11-20T20:00:00+00:00"}
DECIDED = {"approval_id": CARD["approval_id"], "status": "approved", "revision": 1}


class Desk(Served):
    """The served agent: its staff desk answers one card; its decision route answers `decision` and keeps each body."""

    def __init__(self):
        super().__init__()
        self.bodies, self.decision = [], (200, DECIDED)

    def __call__(self, method, url, headers=None, body=None, timeout=10):
        self.calls.append((method, url, dict(headers or {}), timeout))
        if method == "POST":
            self.bodies.append(body)
            return self.decision
        return (200, {"approvals": [CARD]}) if url.endswith("/api/staff-desk") else (404, None)


def decide(s, wid, body, who=STAFF, approval=CARD["approval_id"]):
    return s.client.post(f"/api/workspaces/{wid}/live-approvals/{approval}", json=body, headers=who)


GOOD = {"decision": "approve", "revision": 0, "digest": DIGEST}


@postgres
def test_staff_read_the_live_cards_and_a_decision_reaches_the_served_route_once_with_what_was_shown(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    served = Desk()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a, idle = await workspace(s), await workspace(s)
            deployer, lines = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                seen = {"inbox": await s.client.get("/api/live-inbox", headers=STAFF)}
                seen["decided"] = await decide(s, a, GOOD)
            finally:
                worker.stop.set()
                worker.join()
            seen |= {"a": a, "idle": idle, "calls": list(served.calls), "bodies": list(served.bodies), "lines": lines}
            return seen

    seen = on_the_host(root, scenario())
    assert seen["inbox"].status_code == 200, seen["inbox"].text
    body = seen["inbox"].json()
    [agent] = body["agents"]
    assert agent["workspace_id"] == seen["a"] and agent["state"]["state"] == "ok", "only the live workspace is asked"
    assert agent["approvals"] == [{**CARD, "reach": None}] and body["count"] == 1   # A write has no reach
    assert agent["missed"] == [], "an agent of an older build sends no missed hand-offs: none are shown"
    assert agent["day_limit"] is None, "nor a stop at its day limit"
    assert seen["decided"].status_code == 200, seen["decided"].text
    assert seen["decided"].json()["outcome"] == "decided"
    posts = [call for call in seen["calls"] if call[0] == "POST"]
    assert [call[1] for call in posts] == [f"http://127.0.0.1:18470/api/approvals/{CARD['approval_id']}"], "one decision, once"
    [sent] = seen["bodies"]
    assert {key: sent[key] for key in ("decision", "revision", "digest")} == GOOD, "the decision binds to the revision and digest shown"
    assert sent["note"] == "Approved in the Studio by staff1", "the served card records which staff member approved"
    assert not any("cancel" in line.lower() for line in seen["lines"]), "the deployer logs no card text"


@postgres
def test_another_owners_staff_a_non_staff_owner_and_a_bad_decision_are_refused_and_nothing_reaches_the_agent(
        api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    served = Desk()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a = await workspace(s)
            mine = await workspace(s, ALICE)                       # ALICE owns this one, and is not staff
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                seen = {
                    "other_staff": await decide(s, a, GOOD, OTHER),
                    "unknown": await decide(s, "ws_000000000000", GOOD),
                    "owner_not_staff": await decide(s, mine, GOOD, ALICE),
                    "anonymous": await decide(s, a, GOOD, {}),
                    "other_staff_inbox": await s.client.get("/api/live-inbox", headers=OTHER),
                    "not_staff_inbox": await s.client.get("/api/live-inbox", headers=ALICE),
                    "for_session": await decide(s, a, {**GOOD, "decision": "approve_for_session"}),
                    "bad_digest": await decide(s, a, {**GOOD, "digest": "not-a-digest"}),
                    "no_digest": await decide(s, a, {"decision": "approve", "revision": 0}),
                    "args_sent": await decide(s, a, {**GOOD, "args": {"order": 1}}),
                }
            finally:
                worker.stop.set()
                worker.join()
            seen["posts"] = [call for call in served.calls if call[0] == "POST"]
            return seen

    seen = on_the_host(root, scenario())
    assert seen["other_staff"].status_code == 404 and seen["other_staff"].content == seen["unknown"].content, \
        "another owner's staff meet the same 404 as a workspace that does not exist"
    # An owner who is not staff decides their own agent's cards (tests/hosts/test_conversations_workspace_owner.py); this
    # one is not live, so the decision is "not live" and reaches nothing
    assert seen["owner_not_staff"].status_code == 503 and seen["owner_not_staff"].json()["state"]["reason"] == "not_live"
    assert seen["anonymous"].status_code == 401
    assert seen["other_staff_inbox"].json()["agents"] == [], "another owner's live agents are never listed"
    assert seen["not_staff_inbox"].json() == {"agents": [], "count": 0, "staff": True, "left_out": 0}, "only their own agents, none live"
    for name in ("for_session", "bad_digest", "no_digest", "args_sent"):
        assert seen[name].status_code == 422, (name, seen[name].text)
    assert seen["posts"] == [], "no refused decision reached the served agent"


@postgres
def test_a_served_conflict_a_gone_card_and_a_deployer_that_cannot_answer_are_said_plainly(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    monkeypatch.setattr(golive_reads, "READ_WAIT_S", 0.4)
    served = Desk()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a, idle = await workspace(s), await workspace(s)
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            seen = {}
            try:
                seen["denied"] = await decide(s, a, {**GOOD, "decision": "deny"})
                seen["deny_body"] = served.bodies[-1]
                served.decision = (409, None)
                seen["conflict"] = await decide(s, a, GOOD)
                served.decision = (404, None)
                seen["gone"] = await decide(s, a, GOOD)
                seen["not_live"] = await decide(s, idle, GOOD)
            finally:
                worker.stop.set()
                worker.join()
            seen["deployer_slow"] = await decide(s, a, GOOD)      # nobody answers the spool now
            return seen

    seen = on_the_host(root, scenario())
    assert seen["denied"].status_code == 200 and seen["deny_body"]["decision"] == "deny"
    assert seen["deny_body"]["note"] == "The client's staff declined this.", \
        "a denial's note is the model's tool result: it names nobody"
    assert seen["conflict"].status_code == 409 and seen["conflict"].json()["outcome"] == "conflict", \
        "decided already, a stale view, another digest or an expired card: the person is told to refresh"
    assert seen["gone"].status_code == 404 and seen["gone"].json()["outcome"] == "gone"
    assert seen["not_live"].status_code == 503 and seen["not_live"].json()["state"]["reason"] == "not_live"
    assert seen["deployer_slow"].status_code == 503 and seen["deployer_slow"].json()["state"]["reason"] == "timeout"


@postgres
def test_an_agent_with_a_waiting_card_is_shown_past_the_cap_and_the_inbox_says_how_many_were_left_out(api_db, tmp_path, monkeypatch):
    """Live bc1 (Stack 1, more than 40 live agents): the Inbox kept the first `MAX_LIVE_AGENTS` live agents in list order, so a new
    agent's hand-off cards (and the visitor's contact on them) were invisible to staff, and nothing said agents were left out. Now
    every live agent is asked; the ones with a card waiting come first, then the ones with a hand-off nobody took, and the reply
    says how many were left out. 25 live agents: the one with a card is the 23rd by the old order, one with a missed hand-off the
    24th."""
    import asyncio
    from agentogami.hosts.live_inbox import MAX_LIVE_AGENTS
    from tests.hosts.test_golive_reads import go_live
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    missed = {**CARD, "approval_id": "f" * 32, "kind": "handoff", "tool": "hand_off_to_person"}
    ports = {}

    class Desks(Desk):
        def __call__(self, method, url, headers=None, body=None, timeout=10):
            self.calls.append((method, url, dict(headers or {}), timeout))
            port = int(url.split(":")[2].split("/")[0])
            return (200, {"approvals": [CARD] if port == ports.get("card") else [],
                          "missed": [missed] if port == ports.get("missed") else []})
    served = Desks()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            for _ in range(25):
                await workspace(s)
            principal = staff_principal(s)
            order = [row["workspace_id"] for row in await asyncio.to_thread(s.products.list, principal)]
            deployer, _ = live_setup(tmp_path, s, order[0], served)
            for index, wid in enumerate(order):
                go_live(deployer, wid, client=s.host.settings.client_id, port=18500 + index)
            ports.update(card=18500 + 22, missed=18500 + 23)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                inbox = await s.client.get("/api/live-inbox", headers=STAFF)
            finally:
                worker.stop.set()
                worker.join()
            return order, inbox

    order, inbox = on_the_host(root, scenario())
    assert inbox.status_code == 200, inbox.text
    body = inbox.json()
    assert len(order) == 25 and MAX_LIVE_AGENTS < 23
    assert [agent["workspace_id"] for agent in body["agents"][:2]] == [order[22], order[23]], "waiting first, then missed"
    assert body["agents"][0]["approvals"][0]["approval_id"] == CARD["approval_id"] and body["count"] == 1
    assert len(body["agents"]) == MAX_LIVE_AGENTS and body["left_out"] == 25 - MAX_LIVE_AGENTS


DAY_LIMIT = {"amount": "5.00", "currency": "USD", "display": "USD 5.00", "stopped_at": "2026-11-20T14:05:09+00:00",
             "until": "2026-11-21T00:00:00+00:00"}


@postgres
def test_a_live_agent_stopped_at_its_day_limit_is_told_to_its_owner_as_the_agent_sent_it(api_db, tmp_path, monkeypatch):
    """The served desk's `day_limit` (hosts/day_limit.py, the engine's records) reaches the owner's Inbox and the agent's page as
    it was sent, and such an agent comes before the ones that need nothing; a desk whose field is not the notice's shape is
    unavailable, never a notice made up from it."""
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    sent = {"body": {"approvals": [], "day_limit": DAY_LIMIT}}

    class Stopped(Desk):
        def __call__(self, method, url, headers=None, body=None, timeout=10):
            self.calls.append((method, url, dict(headers or {}), timeout))
            return (200, sent["body"]) if url.endswith("/api/staff-desk") else (404, None)

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a = await workspace(s)
            deployer, _ = live_setup(tmp_path, s, a, Stopped())
            worker = DeployerThread(deployer)
            worker.start()
            try:
                told = await s.client.get("/api/live-inbox", headers=STAFF)
                sent["body"] = {"approvals": [], "day_limit": {**DAY_LIMIT, "amount": 5}}
                odd = await s.client.get("/api/live-inbox", headers=STAFF)
            finally:
                worker.stop.set()
                worker.join()
            return told, odd

    told, odd = on_the_host(root, scenario())
    assert told.status_code == 200, told.text
    [agent] = told.json()["agents"]
    assert agent["day_limit"] == DAY_LIMIT and agent["state"]["state"] == "ok"
    [agent] = odd.json()["agents"]
    assert agent["day_limit"] is None and agent["state"]["state"] != "ok", "a malformed notice is no notice"


UNKNOWN = {"op_id": "0361646e-1df9-522d-9cf2-9820c27c4efc", "run_id": "run-live-10", "conversation": "cv_" + "b" * 32, "channel": "widget",
           "question": "Ship order 7.", "asked": ["Ship my order, please.", "Ship order 7."], "tool": "mcp__crm__change", "description": "Use change on the server crm.",
           "args": {"thing": "order 7"}, "digest": DIGEST, "since": "2026-11-20T19:00:00+00:00"}


@postgres
def test_a_write_nobody_could_confirm_is_listed_and_only_its_owner_says_what_happened(api_db, tmp_path, monkeypatch):
    """The served desk's `unknown` reaches the owner's Inbox, counts as something that needs a person and comes first; the owner's
    answer reaches the served route once, with the digest shown and who answered; another owner's is the same 404 as a missing
    workspace, a body with anything else is refused, and an agent served before the route is said plainly."""
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    answers = {"resolve": (200, {"op_id": UNKNOWN["op_id"], "resolution": "applied"})}
    posts = []

    class Stopped(Desk):
        def __call__(self, method, url, headers=None, body=None, timeout=10, error_body=False):
            if method == "POST":
                posts.append((url, body))
                return answers["resolve"]
            return (200, {"approvals": [], "unknown": [UNKNOWN]}) if url.endswith("/api/staff-desk") else (404, None)

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a, idle = await workspace(s), await workspace(s)
            deployer, _ = live_setup(tmp_path, s, a, Stopped())
            worker = DeployerThread(deployer)
            worker.start()
            good = {"resolution": "applied", "digest": DIGEST}

            async def say(wid, body, who=STAFF):
                return await s.client.post(f"/api/workspaces/{wid}/live-unknown/{UNKNOWN['op_id']}", json=body, headers=who)
            try:
                seen = {"inbox": await s.client.get("/api/live-inbox", headers=STAFF),
                        "refused": [await say(a, good, OTHER), await say("ws_000000000000", good), await say(a, good, {}),
                                    await say(a, {**good, "digest": "x"}), await say(a, {**good, "resolution": "compensated"}),
                                    await say(a, {**good, "note": "words"}), await say(a, {"resolution": "applied"}), await say(idle, good)]}
                seen["posts_after_refused"] = list(posts)
                seen["said"] = await say(a, good)
                seen["posts"] = list(posts)
                for name, answer in {"conflict": (409, None), "gone": (404, {"detail": "no such write"}),
                                     "older": (404, {"detail": "Not Found"})}.items():
                    answers["resolve"] = answer
                    seen[name] = await say(a, good)
            finally:
                worker.stop.set()
                worker.join()
            return seen

    seen = on_the_host(root, scenario())
    body = seen["inbox"].json()
    assert body["agents"][0]["unknown"] == [UNKNOWN] and body["count"] == 1, body
    assert [reply.status_code for reply in seen["refused"]] == [404, 404, 401, 422, 422, 422, 422, 503]
    assert seen["refused"][0].content == seen["refused"][1].content and seen["posts_after_refused"] == [], "nothing reached the agent"
    assert seen["said"].status_code == 200 and seen["said"].json()["outcome"] == "decided" and seen["said"].json()["status"] == "applied"
    [(url, sent)] = seen["posts"]
    assert url == f"http://127.0.0.1:18470/api/staff-desk/unknown/{UNKNOWN['op_id']}"
    assert sent == {"resolution": "applied", "digest": DIGEST, "note": "Recorded in the Studio by staff1"}
    assert (seen["conflict"].status_code, seen["conflict"].json()["outcome"]) == (409, "conflict")
    assert (seen["gone"].status_code, seen["gone"].json()["outcome"]) == (404, "gone")
    assert seen["older"].status_code == 503 and seen["older"].json()["outcome"] == "unavailable"
