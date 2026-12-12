"""The platform reads its own served agents' replies, and the deployer's answers, tolerantly.

A served agent can run a newer image than the platform (after a platform rollback, and during a staged deploy). Its reply then
carries keys this platform does not know. The rule: unknown keys are ignored at every depth, known keys are validated as strictly
as before (`golive_spool.read_reply`). What a person or a client sends to us stays strict.

- `test_a_newer_agents_reply_with_unknown_keys_is_read_and_the_keys_never_reach_studio`: the review's probes (list, detail, numbers,
  a desk with one card, an empty desk), each with a key this build does not know, at the top and inside; all read, none passed on.
- `test_a_known_key_of_a_served_reply_is_still_validated_strictly`.
- `test_every_reader_of_a_served_reply_or_a_deployer_answer_reads_it_through_read_reply`: the scan, so the next reader inherits it.
"""
from __future__ import annotations

import ast
import pathlib
from datetime import datetime, timezone

import pytest
from pydantic import ValidationError
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_studio_conversations import (REPLIES, SESSION, STAFF, DeployerThread, live_setup, served_pages, studio, studio_client,
                                       workspace)
from wiring_harness import settings_for

from agentogami.hosts.conversations import ConversationList, LiveNumbers
from agentogami.hosts.golive_spool import read_reply
from agentogami.hosts.staff_desk import StaffDesk
from agentogami.hosts.studio_conversations import period_days

postgres = pytest.mark.postgres
ROOT = pathlib.Path(__file__).resolve().parents[2]
NEWER = "from_a_newer_build"        # a key no model of this build has
CARD = {"kind": "write", "approval_id": "0123456789abcdef0123456789abcdef", "run_id": "run-live-9", "conversation": "cv_" + "a" * 32,
        "channel": "widget", "question": "Please cancel order 1007.", "tool": "cancel_order",
        "description": "Cancel one order in the shop.", "args": {"order": 1007}, "resource_key": "custom:cancel_order",
        "digest": "ab" * 32, "revision": 0, "expires_at": "2026-11-20T20:00:00+00:00"}


def newer(page: dict, *nested: str) -> dict:
    """The page as a newer served build answers it: one unknown key at the top and one in each item of the named lists."""
    out = {**page, NEWER: {"any": "thing"}}
    for key in nested:
        out[key] = [{**item, NEWER: 1} for item in page[key]]
    return out


@postgres
def test_a_newer_agents_reply_with_unknown_keys_is_read_and_the_keys_never_reach_studio(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    from tests.hosts.test_golive_reads import Served
    served = Served()

    async def scenario() -> dict:
        async with studio(settings_for(api_db, tmp_path, root), root, REPLIES, extra) as s:
            a = await workspace(s)
            listing_page, detail_page = served_pages(datetime.now(timezone.utc))
            detail_page = newer({**detail_page, "turns": [{**turn, "ratings": [{**r, NEWER: 2} for r in turn["ratings"]]}
                                                          for turn in detail_page["turns"]]}, "turns")
            first, last = period_days("this_week", s.kernel.clock().date())
            numbers = LiveNumbers(first_day=first.isoformat(), last_day=last.isoformat(), feedback=True, signals=False, conversations=1, answered=1,
                                  handed_off=0, not_picked_up=0, failed=0, unfinished=0, asked=0, resolved=0, said_no=0,
                                  unconfirmed=0, thumbs_up=0, thumbs_down=0).model_dump(mode="json")
            desk = {"now": newer({"approvals": [CARD], "missed": []}, "approvals")}

            def reply(url: str):
                if url.endswith("/api/staff-desk"):
                    return 200, desk["now"]
                if "/api/conversations/numbers" in url:
                    return 200, newer(numbers)
                if url.split("?")[0].endswith("/api/conversations"):
                    return 200, newer(listing_page, "items")
                return 200, detail_page

            served.reply = reply
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                get = lambda path: s.client.get(path, headers=STAFF)
                seen = {"list": await get(f"/api/workspaces/{a}/conversations?source=live"),
                        "detail": await get(f"/api/workspaces/{a}/conversations/live/{SESSION}"),
                        "numbers": await get(f"/api/workspaces/{a}/conversations/numbers?period=this_week"),
                        "desk": await get("/api/live-inbox")}
                desk["now"] = newer({"approvals": [], "missed": []})
                seen["desk_empty"] = await get("/api/live-inbox")
            finally:
                worker.stop.set()
                worker.join()
            return seen

    seen = on_the_host(root, scenario())
    for name, response in seen.items():
        assert response.status_code == 200, (name, response.text)
        assert NEWER not in response.text, f"{name}: a key this build does not know is dropped, never passed on to Studio"
    assert seen["list"].json()["live"]["state"] == "ok" and [row["session_id"] for row in seen["list"].json()["items"]] == [SESSION]
    assert seen["detail"].json()["state"]["state"] == "ok" and len(seen["detail"].json()["conversation"]["turns"]) == 4
    assert seen["numbers"].json()["live"]["state"] == "ok" and seen["numbers"].json()["numbers"]["conversations"] == 1
    [agent] = seen["desk"].json()["agents"]
    assert agent["state"]["state"] == "ok" and [card["approval_id"] for card in agent["approvals"]] == [CARD["approval_id"]]
    [agent] = seen["desk_empty"].json()["agents"]
    assert agent["state"]["state"] == "ok" and agent["approvals"] == []


def test_a_known_key_of_a_served_reply_is_still_validated_strictly():
    read = read_reply(StaffDesk, newer({"approvals": [CARD]}, "approvals"))
    assert read.approvals[0].approval_id == CARD["approval_id"] and NEWER not in read.model_dump_json()
    with pytest.raises(ValidationError):
        read_reply(StaffDesk, {"approvals": [{**CARD, "revision": "not a number"}]})
    with pytest.raises(ValidationError):
        read_reply(ConversationList, {"items": "not a list"})
    with pytest.raises(ValidationError):    # the model itself stays strict for everything else that validates it
        StaffDesk.model_validate(newer({"approvals": []}))


# --- the scan -------------------------------------------------------------------------------------------------------------------
# The deployer's answers and state files the platform reads back (the deployer may run another release while it is restarted).
DEPLOYER_ANSWERS = {"ReadResult", "EraseAnswer", "ServeState", "RouteRecord"}
# Readers that stay strict on purpose, each with its reason.
STRICT_ON_PURPOSE = {
    # the outbox is the agent asking the platform to ACT (send mail on the client's account), not a reply to show: a send with any
    # other field is refused whole, like any request (test_email_live.py)
    ("agentogami/hosts/email_platform.py", "RelayOutbox"),
    # the same for a sign-in token: an ask that names a workspace, an owner or an address is refused whole and gets no token
    # (test_mcp_token_relay.py)
    ("agentogami/hosts/mcp_token_platform.py", "TokenAsks"),
}
# The deployer's own process: it writes these documents and checks what it writes; it is not the platform reading them back.
WRITER = "agentogami/hosts/golive_deployer.py"


def _reads_a_reply_body(node: ast.AST) -> bool:
    """The argument holds `<x>.body` as a value (a served reply's body), not a call such as `request.body()`."""
    called = {id(call.func) for call in ast.walk(node) if isinstance(call, ast.Call)}
    return any(isinstance(n, ast.Attribute) and n.attr == "body" and id(n) not in called for n in ast.walk(node))


def test_every_reader_of_a_served_reply_or_a_deployer_answer_reads_it_through_read_reply():
    strict = []
    for path in sorted([*(ROOT / "agentogami").rglob("*.py"), *(ROOT / "clients" / "brain" / "src").rglob("*.py")]):
        name = path.relative_to(ROOT).as_posix()
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in ("model_validate", "model_validate_json")):
                continue
            target = node.func.value
            model = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "?")
            if (name, model) in STRICT_ON_PURPOSE:
                continue
            if any(_reads_a_reply_body(arg) for arg in node.args) or (model in DEPLOYER_ANSWERS and name != WRITER):
                strict.append(f"{name}:{node.lineno} {model}.{node.func.attr}")
    assert strict == [], ("read a served agent's reply or a deployer's answer with golive_spool.read_reply (unknown keys ignored, "
                          f"known keys strict): {strict}")
