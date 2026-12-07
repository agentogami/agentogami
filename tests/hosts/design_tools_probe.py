"""TD-1: the tools of a design conversation's first request, one by one, as the gateway counts them (name + description, the
schema, the total; agentogami/kernel/events/estimate.py), written to a JSON file. Never collected (not test_*.py): run it by path.
The principal holds the staff owner's scopes of clients/brain/deploy/prod.yaml (TD1_SCOPES overrides them), so every tool a design
conversation can offer is there. Packaged brain, real kernel and Postgres, a scripted model (no live call).

    TD1_OUT=<file.json> [AGENTOGAMI_BRAIN_PROMPT=p11] AGENTOGAMI_PG_PORT=55498 ~/agentogami-env/lane-pytest.sh rf-b <log> \\
        tests/hosts/design_tools_probe.py -q
"""
from __future__ import annotations

import json
import os

import pytest
from clients.brain.test_asgi_brain import brain_api_db, brain_client, _headers  # noqa: F401
from test_api import no_network  # noqa: F401
from test_home_conversation import drive, home_api, person

from agentogami.testing.census.models import Text
from agentogami.testing.db import run_async

pytestmark = pytest.mark.postgres
SCOPES = os.environ.get("TD1_SCOPES", "tools.read workspace.propose workspace.build tasks.read tasks.write tools.execute workspace.notes credentials.write workspace.evaluate connectors.write").split()


def test_design_request_tools(brain_api_db, brain_client, tmp_path, monkeypatch):
    if not os.environ.get("TD1_OUT"):
        pytest.skip("a measurement: set TD1_OUT to the JSON file to write")
    # the client copy's agent.yaml is this process's prompt's (the shipped one at the default, a committed rollback file otherwise)
    from clients.brain.host_states import match_process_prompt
    match_process_prompt(brain_client)
    holder = {}

    async def scenario():
        async with home_api(brain_api_db, brain_client, tmp_path, [Text("Noted.")], scopes=SCOPES) as (api, kernel, products, model, s):
            wid = products.create(person(s.client_id))
            started = await api.post(f"/api/sessions/brain:{wid}/runs", headers=_headers(),
                                     json={"input": "I run a bakery. The assistant answers customers.", "request_key": "td1"})
            assert started.status_code == 202, started.text
            await drive(kernel)
            holder["body"] = json.loads(model.requests[0].body)
    run_async(scenario())
    from agentogami.kernel.events.estimate import estimate_tokens_rough as rough, _json
    rows = [{"name": t["name"], "words": len(t.get("description", "").split()),
             "description": rough(t["name"] + t.get("description", "")), "schema": rough(_json(t["input_schema"])),
             "total": rough(t["name"] + t.get("description", "") + _json(t["input_schema"]))} for t in holder["body"]["tools"]]
    out = os.environ["TD1_OUT"]
    system = holder["body"].get("system")
    system = "\n".join(block.get("text", "") for block in system) if isinstance(system, list) else system or ""
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"rows": rows, "tools": holder["body"]["tools"], "system": system,
                   "system_tokens": rough(system), "tools_tokens": sum(row["total"] for row in rows)}, f, indent=1, ensure_ascii=False)
