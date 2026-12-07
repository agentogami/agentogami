"""The connection keys an exported agent needs entered where it runs (`hosts/connection_keys.py`), which the runbook and
the console's Tools screen both list. Container proof 2026-11-29: the runbook said nothing of them, so a client had no way to
know a shop agent needed its key pair entered, nor where."""
import json

import yaml

from agentogami.hosts.connection_keys import connection_keys


def test_every_key_the_export_names_by_reference_is_listed_and_the_deploy_files_own_are_not(tmp_path) -> None:
    (tmp_path / "deploy").mkdir()
    (tmp_path / "deploy" / "prod.yaml").write_text(yaml.safe_dump({
        "providers": {"main": {"api_key": {"secret": "main_api_key"}}}, "state": {"postgres_dsn": {"secret": "postgres_dsn"}}}))
    (tmp_path / "agent.yaml").write_text(json.dumps({"capabilities": {"email": {"account": "shop_mail"}}}))
    (tmp_path / "export-report.json").write_text(json.dumps({"inventory": {
        "woocommerce": {"shop": "https://shop.example", "credential_refs": ["woo-key", "woo-secret"]},
        "http_connectors": [{"name": "crm", "refs": ["crm_key"]}],
        "custom_tools": [{"name": "book_slot", "effect": "write", "refs": ["calendar_key"]}, {"name": "plan", "effect": "read"}],
        "client_mcp": [{"name": "notes", "ref": "mcp_notes_key"}, {"name": "drive", "ref": "mcp_drive_oauth", "auth": "oauth"}],
        "credential_refs": ["calendar_key", "crm_key", "main_api_key", "mcp_notes_key", "orders_db", "postgres_dsn", "woo-key",
                            "woo-secret"]}}))
    assert connection_keys(tmp_path, "prod") == [
        {"ref": "calendar_key", "kind": "http", "purpose": "tool", "name": "book_slot"},
        {"ref": "crm_key", "kind": "http", "purpose": "connector", "name": "crm"},
        {"ref": "mcp_notes_key", "kind": "http", "purpose": "mcp", "name": "notes"},
        {"ref": "orders_db", "kind": "database", "purpose": "database", "name": None},
        {"ref": "shop_mail", "kind": "smtp", "purpose": "mail", "name": None},
        {"ref": "woo-key", "kind": "http", "purpose": "shop", "name": None},
        {"ref": "woo-secret", "kind": "http", "purpose": "shop", "name": None},
    ]


def test_an_agent_with_no_connection_and_a_folder_with_no_report_list_nothing(tmp_path) -> None:
    assert connection_keys(tmp_path, "prod") == []
    (tmp_path / "export-report.json").write_text("{not json")
    (tmp_path / "agent.yaml").write_text(": not yaml :")
    assert connection_keys(tmp_path, "prod") == []
