"""The connection keys an exported agent needs entered on the host that runs it, read from its own files.

An export names every key by reference only (05.44): a shop's REST key pair, a connector's key, a custom tool's key, a connected
MCP server's key, a kept query's database login and the mail account of an agent that emails. On the appliance the owner enters
each one on the agent itself (`PUT /api/credentials/<ref>`, the credential store `hosts/appliance.py` gives the host), and the
runbook (`hosts/appliance_build.py`) and the console's Tools screen (`hosts/console.py`) list them from here, so the two always
name the same keys. The provider keys and the database the deploy file names are not connection keys: the Models screen and the
appliance itself hold those.

`connection_keys(root, env)` -> `[{"ref", "kind", "purpose", "name"}]`, sorted by ref: `kind` is what the card stores (`http`, a
key; `database`, a login; `smtp`, a mail account), `purpose` one word (`shop`, `connector`, `tool`, `mcp`, `database`, `mail`)
and `name` the connector's, tool's or server's own name, or None. A file that does not read gives what the rest name.
"""
from __future__ import annotations

import json
from pathlib import Path

import yaml

__all__ = ["connection_keys"]

REPORT_LIMIT = 1 << 20   # golive_deployer reads export-report.json with read_json(limit=1 << 20)


def _read(path: Path, *, json_only: bool = False) -> dict:
    try:
        if path.stat().st_size > REPORT_LIMIT:
            return {}
        text = path.read_text(encoding="utf-8")
        found = json.loads(text) if json_only else yaml.safe_load(text)
    except (OSError, ValueError, yaml.YAMLError):
        return {}
    return found if isinstance(found, dict) else {}


def _deploy_secrets(value) -> set[str]:
    """Every `{secret: name}` a deploy file names: the provider keys, the database, the sealing keys."""
    if isinstance(value, dict):
        own = {value["secret"]} if set(value) == {"secret"} and isinstance(value["secret"], str) else set()
        return own.union(*(_deploy_secrets(item) for item in value.values()))
    if isinstance(value, list):
        return set().union(*(_deploy_secrets(item) for item in value))
    return set()


def connection_keys(root: Path, env: str) -> list[dict]:
    root = Path(root)
    inventory = _read(root / "export-report.json", json_only=True).get("inventory")
    inventory = inventory if isinstance(inventory, dict) else {}
    spec = _read(root / "agent.yaml")
    found: dict[str, dict] = {}

    def add(ref, kind: str, purpose: str, name=None) -> None:
        if isinstance(ref, str) and ref and ref not in found:
            found[ref] = {"ref": ref, "kind": kind, "purpose": purpose, "name": name if isinstance(name, str) else None}

    shop = inventory.get("woocommerce")
    for ref in (shop.get("credential_refs") or ()) if isinstance(shop, dict) else ():
        add(ref, "http", "shop")
    for item in inventory.get("http_connectors") or ():
        for ref in (item.get("refs") or ()) if isinstance(item, dict) else ():
            add(ref, "http", "connector", item.get("name"))
    for item in inventory.get("custom_tools") or ():
        for ref in (item.get("refs") or ()) if isinstance(item, dict) else ():
            add(ref, "http", "tool", item.get("name"))
    for item in inventory.get("client_mcp") or ():
        if isinstance(item, dict) and item.get("auth") != "oauth":   # a sign-in is made on the host, never entered as a key
            add(item.get("ref"), "http", "mcp", item.get("name"))
    email = (spec.get("capabilities") or {}).get("email") if isinstance(spec.get("capabilities"), dict) else None
    if isinstance(email, dict):
        add(email.get("account"), "smtp", "mail")
    # What is left of the export's references, past the deploy file's own: a kept query's database login (`_kept_refs`)
    deploy = _deploy_secrets(_read(root / "deploy" / f"{env}.yaml"))
    for ref in inventory.get("credential_refs") or ():
        if ref not in deploy:
            add(ref, "database", "database")
    return [found[ref] for ref in sorted(found)]
