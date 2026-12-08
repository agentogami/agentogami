"""04.88 explicit one-case native MySQL/card metadata composition acceptance.

Reuse the owned D190 resource fixture; no server or container lifecycle change.
"""
from dataclasses import asdict
import json

from test_api import ALICE, api_db, no_network, on_the_host
from test_brain_connection_services import composed, connection_root
from mysql_server_acceptance import mysql_server

from agentogami.hosts.credential_action_routes import credential_action_router
from agentogami.kernel.events.registry import WorkspaceAttribution
from agentogami.testing.census import Text, ToolCall


def test_connection_native_mysql_and_card_route_keep_fixed_metadata_and_refuse_writable_role(api_db, mysql_server, tmp_path):
    case = mysql_server
    root = connection_root(tmp_path)
    async def scenario():
        async with composed(api_db, tmp_path, root,
                (ToolCall("introspect_database", {"ref": "mysql-orders"}), Text("Metadata read"))) as (client, app, kernel, actor, wid, model, metadata):
            driver = case.helper().driver
            app.state.credentials._probe_driver = driver
            metadata._driver = driver
            app.include_router(credential_action_router(app.state.credentials._authority, metadata))
            assert (await client.put("/api/credentials/mysql-orders", headers=ALICE, json={
                "kind": "mysql", "value": case.credential.reveal(), "expected_revision": None,
                "destination": asdict(case.destination)})).status_code == 204
            attribution = WorkspaceAttribution(workspace_id=wid, client_id=actor.client_id, tenant_id=actor.tenant_id,
                subject_id=actor.subject_id, kind="user")
            await kernel.runtime._start_authenticated(actor, f"brain:{wid}", "Inspect MySQL metadata", "mysql-native", _workspace=attribution)
            [lease] = await kernel.runtime.claim("mysql-connection-card", 1)
            await kernel.runtime.execute(lease)
            request = json.loads(model.requests[-1].body)
            returns = [block for message in request["messages"] for block in message.get("content", [])
                if isinstance(block, dict) and block.get("type") == "tool_result"]
            returned = json.loads(returns[-1]["content"][0]["text"])
            response = await client.post("/api/credentials/mysql-orders/metadata", headers=ALICE)
            for result in (returned, response.json()):
                assert result["ok"] and result["untrusted"] is True
                assert result["metadata"]["engine"] == "mysql"
                tables = result["metadata"]["schemas"][0]["tables"]
                assert next(t for t in tables if t["name"] == "orders")["row_count"] == 4
                encoded = json.dumps(result)
                assert '"rows"' not in encoded and '"victim"' not in encoded
                assert case.credential.reveal() not in encoded
            # A previous successful metadata result confers no writable authority.
            case.admin(f"GRANT UPDATE ON {case.database}.* TO '{case.user}'@'%'")
            refused = (await client.post("/api/credentials/mysql-orders/metadata", headers=ALICE)).json()
            assert refused["ok"] is False and refused["metadata"] is None
            assert refused["error"] == "credential_not_readonly"
            probe = (await client.post("/api/credentials/mysql-orders/test", headers=ALICE)).json()
            assert not probe["ok"] and probe["error"] == "credential_not_readonly"
            [stored] = (await client.get("/api/credentials", headers=ALICE)).json()["credentials"]
            assert stored["verified_read_only_at"] is None
    on_the_host(root, scenario())
