"""A designer turn the platform starts by itself (the autopilot's wake, the turn after a build, a live agent's raised answers:
`Runtime._start_host_continuation`, origin `unclassified`) is offered the staff-only tools (`hosts/wiring.STAFF_ONLY_TOOLS`) exactly
as a turn the person sends is: never for an account that is not client staff, so the model never tries one only to be refused and
tell a customer about a staff rule. Keyed on the account the turn runs for, read from the deployment's current record at admission;
the run's stored scope leaves them out, so a resumed turn has them out too. Through the packaged brain, the real kernel and
Postgres, with a scripted model (no live call)."""
from __future__ import annotations

import json

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_draft_trial_journey import _draft, _staff
from test_home_conversation import drive, home_api, person, runs_of

from agentogami.hosts.wiring import STAFF_ONLY_TOOLS
from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres


def test_a_platform_started_designer_turn_offers_the_staff_only_tools_to_staff_only(brain_api_db, brain_client, tmp_path):
    _staff(brain_client, "alice")      # bob is not staff
    seen = {}

    async def scenario():
        from agentogami.hosts.workspace_sessions import owned_workspace
        async with home_api(brain_api_db, brain_client, tmp_path, [Text("Hello.")] * 4) as (api, kernel, products, model, s):
            for name in ("bob", "alice"):
                who = person(s.client_id, name) if name == "bob" else person(s.client_id)
                wid = products.create(who)
                _draft(products, wid)
                started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(name),
                                         json={"input": "Hello.", "request_key": "said-" + name})
                assert started.status_code == 202, started.text
                await drive(kernel)
                workspace = await owned_workspace(products, kernel.host.units, who, f"brain:{wid}")
                current = await kernel.composer._authority.current(who.client_id, who.tenant_id, who.subject_id)
                asked = len(model.requests)
                woken = await kernel.runtime._start_host_continuation(current.principal, f"brain:{wid}", "[Platform event] woke",
                                                                      "woken-" + name, workspace=workspace)
                await drive(kernel)
                seen[name] = {tool["name"] for tool in json.loads(model.requests[asked].body).get("tools", [])}
                [row] = [run for run in await runs_of(kernel, f"brain:{wid}") if run["run_id"] == woken]
                seen[name + "_scope"] = set(row["scope"]["allowed_tools"])
    run_async(scenario())

    assert not seen["bob"] & STAFF_ONLY_TOOLS, sorted(seen["bob"] & STAFF_ONLY_TOOLS)
    assert not seen["bob_scope"] & STAFF_ONLY_TOOLS, "left out of the stored scope, so a resumed turn has them out too"
    assert "try_draft" not in seen["bob"] | seen["bob_scope"], "bob may not build either, so he is offered no try of a draft"
    assert "try_draft" in seen["alice"] and "try_draft" in seen["alice_scope"], "a staff account's platform turn keeps it"
