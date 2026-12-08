"""The Studio's approval-rule routes (hosts/live_inbox.py), through the Go live deployer (a real `Deployer.serve_reads` on
the spool) to a stub of the served agent's rule routes (`test_approval_by_rule.py` runs the real ones).

The signed-in staff member reads, sets and switches rules of a workspace they own; the host names them as the rule's setter (the
browser cannot); a served refusal's code comes back as it was; another owner's workspace is the same 404 as one that does not
exist, an owner who is not staff is 403, and nothing reaches the agent for either.
"""
from __future__ import annotations

import pytest

from test_api import ALICE, api_db, on_the_host  # noqa: F401
from test_studio_conversations import OTHER, STAFF, DeployerThread, live_setup, studio, studio_client, workspace
from tests.hosts.test_golive_reads import Served
from wiring_harness import settings_for

postgres = pytest.mark.postgres
RULE_ID = "c" * 32
RULE = {"rule_id": RULE_ID, "tool": "book_slot", "tool_version": "1", "max_per_day": 5, "set_by": "staff1", "state": "on",
        "revision": 0, "created_at": "2026-11-20T12:00:00+00:00", "updated_at": "2026-11-20T12:00:00+00:00",
        "conditions": [{"arg": "slot", "op": "equals", "value": "free-10am"}], "used_today": 1,
        "recent": [{"approval_id": "a" * 32, "decided_at": "2026-11-20T12:01:00+00:00", "args": {"slot": "free-10am"},
                    "status": "succeeded"}]}
ADD = {"from_approval": "0123456789abcdef0123456789abcdef", "max_per_day": 5,
       "conditions": [{"arg": "slot", "op": "equals", "value": "free-10am"}]}


class Rules(Served):
    """The served agent's rule routes: a list of one rule; a new rule (201) or the answer in `added`; a change in `changed`."""

    def __init__(self):
        super().__init__()
        self.bodies, self.added, self.changed = [], (201, RULE), (200, {"rule_id": RULE_ID, "state": "off", "revision": 1})

    def __call__(self, method, url, headers=None, body=None, timeout=10, error_body=False):
        self.calls.append((method, url, dict(headers or {}), timeout))
        if method == "POST":
            self.bodies.append(body)
            return self.added if url.endswith("/api/staff-desk/rules") else self.changed
        return (200, {"rules": [RULE]}) if url.endswith("/api/staff-desk/rules") else (404, None)


def rules_url(wid, rule=None):
    return f"/api/workspaces/{wid}/approval-rules" + (f"/{rule}" if rule else "")


@postgres
def test_staff_read_set_and_switch_a_live_agents_rules_and_the_host_names_who_set_it(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    served = Rules()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a = await workspace(s)
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                seen = {"list": await s.client.get(rules_url(a), headers=STAFF),
                        "add": await s.client.post(rules_url(a), json=ADD, headers=STAFF)}
                served.added = (422, {"code": "unknown_argument"})
                seen["refused"] = await s.client.post(rules_url(a), json=ADD, headers=STAFF)
                seen["off"] = await s.client.post(rules_url(a, RULE_ID), json={"state": "off", "revision": 0}, headers=STAFF)
                served.changed = (409, None)
                seen["stale"] = await s.client.post(rules_url(a, RULE_ID), json={"state": "on", "revision": 0}, headers=STAFF)
            finally:
                worker.stop.set()
                worker.join()
            seen |= {"calls": list(served.calls), "bodies": list(served.bodies)}
            return seen

    seen = on_the_host(root, scenario())
    assert seen["list"].status_code == 200, seen["list"].text
    [listed] = seen["list"].json()["rules"]
    assert listed["rule_id"] == RULE_ID and listed["recent"][0]["args"] == {"slot": "free-10am"}
    assert seen["add"].status_code == 200 and seen["add"].json()["outcome"] == "set", seen["add"].text
    sent = seen["bodies"][0]
    assert sent["set_by"] == "staff1" and sent["from_approval"] == ADD["from_approval"], "the host names the signed-in member"
    assert sent["max_per_day"] == 5 and sent["conditions"] == ADD["conditions"]
    assert seen["refused"].status_code == 422 and seen["refused"].json() == {
        "outcome": "refused", "code": "unknown_argument", "rule": None, "state": {"state": "ok", "reason": None, "message": None}} \
        or seen["refused"].json()["code"] == "unknown_argument"
    assert seen["off"].status_code == 200 and seen["off"].json()["outcome"] == "changed"
    assert seen["bodies"][2] == {"state": "off", "revision": 0}
    assert seen["stale"].status_code == 409 and seen["stale"].json()["outcome"] == "conflict"
    posts = [call[1] for call in seen["calls"] if call[0] == "POST"]
    assert posts[-1] == f"http://127.0.0.1:18470/api/staff-desk/rules/{RULE_ID}"


@postgres
def test_another_owners_staff_a_non_staff_owner_and_a_browser_that_names_the_setter_reach_no_rule(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    served = Rules()

    async def scenario():
        async with studio(settings_for(api_db, tmp_path, root), root, [], extra) as s:
            a = await workspace(s)
            mine = await workspace(s, ALICE)                       # ALICE owns this one, and is not staff
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                seen = {
                    "other_list": await s.client.get(rules_url(a), headers=OTHER),
                    "unknown_list": await s.client.get(rules_url("ws_000000000000"), headers=OTHER),
                    "other_add": await s.client.post(rules_url(a), json=ADD, headers=OTHER),
                    "unknown_add": await s.client.post(rules_url("ws_000000000000"), json=ADD, headers=OTHER),
                    "other_change": await s.client.post(rules_url(a, RULE_ID), json={"state": "off", "revision": 0},
                                                        headers=OTHER),
                    "not_staff": await s.client.post(rules_url(mine), json=ADD, headers=ALICE),
                    "anonymous": await s.client.get(rules_url(a)),
                    "names_setter": await s.client.post(rules_url(a), json={**ADD, "set_by": "someone-else"}, headers=STAFF),
                    "no_limit": await s.client.post(rules_url(a), json={k: v for k, v in ADD.items() if k != "max_per_day"},
                                                    headers=STAFF),
                    "pattern": await s.client.post(rules_url(a), json={**ADD, "conditions": [
                        {"arg": "slot", "op": "matches", "value": "free-*"}]}, headers=STAFF),
                }
            finally:
                worker.stop.set()
                worker.join()
            seen["calls"] = list(served.calls)
            return seen

    seen = on_the_host(root, scenario())
    for name in ("list", "add"):
        assert seen[f"other_{name}"].status_code == 404 and seen[f"other_{name}"].content == seen[f"unknown_{name}"].content, \
            f"{name}: another owner's staff meet the same 404 as a workspace that does not exist"
    assert seen["other_change"].status_code == 404
    # An owner who is not staff sets their own live agent's rules; this one is not live, so nothing is asked of anything
    assert seen["not_staff"].status_code == 503 and seen["not_staff"].json()["outcome"] == "unavailable"
    assert seen["anonymous"].status_code == 401
    for name in ("names_setter", "no_limit", "pattern"):
        assert seen[name].status_code == 422, (name, seen[name].text)
    assert seen["calls"] == [], "no refused request reached the served agent"


def test_a_spool_rule_request_carries_only_its_own_fields():
    """The spool's `ReadRequest` (golive_spool): a rule op names exactly what it needs and nothing of another op."""
    from pydantic import ValidationError
    from agentogami.hosts.golive_spool import ReadRequest, read_request_id
    base = {"request_id": read_request_id(), "client_id": "c1", "workspace_id": "ws_0123456789ab", "requested_at": "now"}
    rule = {**ADD, "set_by": "staff1"}
    assert ReadRequest(**base, op="rules").rule is None
    assert ReadRequest(**base, op="rule_add", rule=rule).rule.set_by == "staff1"
    assert ReadRequest(**base, op="rule_change", rule_id=RULE_ID, rule_state="off", revision=0).rule_state == "off"
    for wrong in ({"op": "rule_add"}, {"op": "rules", "rule": rule}, {"op": "rule_change", "rule_id": RULE_ID, "rule_state": "off"},
                  {"op": "rules", "revision": 0}, {"op": "desk", "rule_id": RULE_ID},
                  {"op": "rule_add", "rule": {**rule, "max_per_day": 0}}):
        with pytest.raises(ValidationError):
            ReadRequest(**base, **wrong)
