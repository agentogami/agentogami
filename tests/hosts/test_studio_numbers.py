"""The Studio's numbers page of a live agent, read through the deployer (`GET /api/workspaces/{ws}/conversations/numbers`).

- The period becomes its first and last UTC day; the deployer calls the served route with exactly those two, the staff token only
  in the header; the served agent's counts come back as they are, with the Studio's own count of raised answers waiting.
- Another person's staff read nothing (the same 404 as an unknown workspace); the owner reads them, staff or not.
- A workspace that is not live, an agent served before the route (its 404) and an answer for other days say why, never a 500.
"""
from __future__ import annotations

from datetime import date

import pytest
from test_api import ALICE, api_db, no_network, on_the_host  # noqa: F401
from test_studio_conversations import OTHER, REPLIES, STAFF, DeployerThread, live_setup, studio, studio_client, workspace
from wiring_harness import settings_for

from agentogami.hosts.conversations import LiveNumbers
from agentogami.hosts.studio_conversations import period_days

postgres = pytest.mark.postgres


def test_a_period_is_its_utc_days() -> None:
    wednesday = date(2026, 11, 25)
    assert period_days("this_week", wednesday) == (date(2026, 11, 23), wednesday)
    assert period_days("last_week", wednesday) == (date(2026, 11, 16), date(2026, 11, 22))
    assert period_days("last_30_days", wednesday) == (date(2026, 10, 27), wednesday)
    monday = date(2026, 11, 23)
    assert period_days("this_week", monday) == (monday, monday)


@postgres
def test_the_numbers_come_through_the_deployer_for_the_owner_only(api_db, tmp_path, monkeypatch):
    root, extra = studio_client(tmp_path)
    monkeypatch.setenv("AGENTOGAMI_GOLIVE_DIR", str(tmp_path / "spool"))
    from tests.hosts.test_golive_reads import Served
    served = Served()

    async def scenario() -> dict:
        async with studio(settings_for(api_db, tmp_path, root), root, REPLIES, extra) as s:
            a, never_live = await workspace(s), await workspace(s)
            mine = await workspace(s, ALICE)                         # ALICE owns this one, and is not staff
            today = s.kernel.clock().date()
            first, last = period_days("last_week", today)
            counted = LiveNumbers(first_day=first.isoformat(), last_day=last.isoformat(), feedback=True, signals=False,
                                  conversations=4, answered=3, handed_off=1, not_picked_up=0, failed=0, unfinished=0, asked=2,
                                  resolved=1, said_no=0, unconfirmed=1, thumbs_up=1, thumbs_down=0).model_dump(mode="json")
            mode = {"now": "ok"}
            served.reply = lambda url: {"ok": (200, counted), "old": (404, {"detail": "no conversation"}),
                                        "other_days": (200, {**counted, "first_day": "2001-01-01"})}[mode["now"]]
            deployer, _ = live_setup(tmp_path, s, a, served)
            worker = DeployerThread(deployer)
            worker.start()
            try:
                get = lambda wid, who=STAFF, period="last_week": s.client.get(
                    f"/api/workspaces/{wid}/conversations/numbers?period={period}", headers=who)
                seen = {"ok": await get(a), "other_staff": await get(a, OTHER), "unknown": await get("ws_000000000000"),
                        "not_staff": await get(mine, ALICE), "not_live": (await get(never_live)).json(),
                        "bad_period": await get(a, period="forever")}
                mode["now"] = "old"
                seen["old"] = (await get(a)).json()
                mode["now"] = "other_days"
                seen["other_days"] = (await get(a)).json()
                seen["calls"] = [(call[1], call[2]) for call in served.calls]
                seen["days"] = (first, last)
            finally:
                worker.stop.set()
                worker.join()
            return seen

    seen = on_the_host(root, scenario())
    first, last = seen["days"]
    assert seen["ok"].status_code == 200, seen["ok"].text
    body = seen["ok"].json()
    assert body["live"] == {"state": "ok", "reason": None, "message": None}
    assert (body["first_day"], body["last_day"], body["numbers"]["conversations"], body["numbers"]["unsure"]) == (
        first.isoformat(), last.isoformat(), 4, None)
    assert body["raised_waiting"] == 0
    url, headers = seen["calls"][0]
    assert url.endswith(f"/api/conversations/numbers?from={first}&to={last}"), url
    assert headers["Authorization"].startswith("Bearer ") and "akt-live-" not in url
    assert seen["other_staff"].status_code == 404 and seen["other_staff"].content == seen["unknown"].content, \
        "another person's staff read nothing: the same 404 as an unknown workspace"
    # The owner reads their own agent's numbers, staff or not; ALICE's agent is not live, so it says so
    assert seen["not_staff"].status_code == 200 and seen["not_staff"].json()["live"]["reason"] == "not_live"
    assert seen["bad_period"].status_code == 422
    assert seen["not_live"]["live"]["reason"] == "not_live" and seen["not_live"]["numbers"] is None
    assert seen["old"]["live"]["reason"] == "not_supported" and seen["old"]["numbers"] is None
    assert seen["other_days"]["live"]["reason"] == "unavailable" and seen["other_days"]["numbers"] is None, \
        "counts for other days than asked are never shown as these days'"
