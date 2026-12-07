"""05.56 / plain, click-by-click steps for each kind of credential card.

One catalog serves both the signed-in card in Studio (`GET /api/credential-steps`) and the helper's page (`/c/{token}`),
so a developer who gets a link reads the same words the client did. The text is product content, not client content:
it names no person and no value. The only inputs are the card's kind and service name, the typed database names (a name
that is not a plain SQL identifier is shown as a placeholder, never pasted into a statement) and the deployment's fixed
egress IP (`AGENTOGAMI_EGRESS_IP`, which `agentogami package --egress-ip` writes into the image).

English only so far; a language without a catalog entry gets English (05.57 adds the Persian steps).
"""
from __future__ import annotations

import ipaddress
import os
import re

__all__ = ["EGRESS_VAR", "GUIDES", "egress_ip", "guide_for", "steps_for"]

EGRESS_VAR = "AGENTOGAMI_EGRESS_IP"
GUIDES = ("woocommerce", "postgresql", "mysql", "http", "ssh")
_IDENTIFIER = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]{0,62}$")
READ_ONLY_USER = "agentogami_ro"
PASSWORD_HINT = "replace-with-a-long-random-password"


def egress_ip(environ=None) -> str | None:
    """The deployment's fixed egress IP, or None when it has not been supplied (or is not an IP address)."""
    raw = (os.environ if environ is None else environ).get(EGRESS_VAR, "").strip()
    try:
        return str(ipaddress.ip_address(raw)) if raw else None
    except ValueError:
        return None


def guide_for(kind: str, service: str = "") -> str:
    """The guide a card gets: a WooCommerce key is an HTTP credential whose service says so."""
    if kind == "http" and "woocommerce" in service.lower():
        return "woocommerce"
    return kind if kind in GUIDES else "http"


def _identifier(value: str | None, placeholder: str) -> str:
    return value if isinstance(value, str) and _IDENTIFIER.fullmatch(value) else placeholder


def _postgres(database: str, schema: str) -> str:
    return "\n".join((
        f"CREATE ROLE {READ_ONLY_USER} LOGIN PASSWORD '{PASSWORD_HINT}';",
        f"GRANT CONNECT ON DATABASE {database} TO {READ_ONLY_USER};",
        f"GRANT USAGE ON SCHEMA {schema} TO {READ_ONLY_USER};",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO {READ_ONLY_USER};",
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA {schema} GRANT SELECT ON TABLES TO {READ_ONLY_USER};",
        f"ALTER ROLE {READ_ONLY_USER} SET default_transaction_read_only = on;"))


def _mysql(database: str, address: str) -> str:
    return "\n".join((
        f"CREATE USER '{READ_ONLY_USER}'@'{address}' IDENTIFIED BY '{PASSWORD_HINT}';",
        f"GRANT SELECT ON `{database}`.* TO '{READ_ONLY_USER}'@'{address}';"))


def _allow_address(egress: str | None, port: int | str) -> str:
    if egress:
        return (f"If your database only accepts connections from approved addresses, allow {egress} to reach port {port}. "
                "That is the one fixed address this agent connects from.")
    return ("If your database only accepts connections from approved addresses, you will need this agent's fixed IP "
            "address. Ask the person who set the agent up for it, then allow it to reach your database port.")


_PANELS = (
    "If you use a hosting panel: in cPanel, open Databases, then MySQL Databases to create the user and tick only "
    "SELECT, and open Databases, then Remote MySQL to add the allowed address. In Plesk, open Websites & Domains, then "
    "Databases, create the database user, and use its Access Control tab to allow the address. If your panel looks "
    "different, send your host this request: \"Please create a read-only user for my database and allow connections "
    "from the address above.\"")


def steps_for(guide: str, *, egress: str | None = None, database: str | None = None, schema: str | None = None,
              port: int | str = "the database port", language: str = "en") -> dict:
    """`{guide, title, steps: [{text, statement?}], egress_ip}` for one guide (`GUIDES`)."""
    if guide not in GUIDES:
        raise ValueError(f"no such guide: {guide!r}")
    if guide == "woocommerce":
        title = "Create a WooCommerce API key"
        steps = [
            {"text": "Sign in to your store's admin area with an administrator account."},
            {"text": "Open WooCommerce, then Settings, then the Advanced tab, then REST API."},
            {"text": "Click Add key."},
            {"text": "Description: type Agent. User: pick an administrator or shop manager. Permissions: choose Read if "
                     "the agent only looks things up, or Read/Write if it must also change order statuses."},
            {"text": "Click Generate API key."},
            {"text": "Copy the Consumer key (it starts with ck_) and the Consumer secret (it starts with cs_). WooCommerce "
                     "shows the secret only once, so copy it before you leave the page."},
            {"text": "Your store address must start with https://. If it does not, ask your host to turn on HTTPS first."},
            {"text": "Enter each value in the card that asks for it. Nobody else can read it afterwards, including the agent."},
        ]
    elif guide == "postgresql":
        title = "Create a read-only PostgreSQL user"
        steps = [
            {"text": "Do this in your database tool (psql, pgAdmin or your host's SQL console), or ask the person who looks "
                     "after your database to do it."},
            {"text": "Create a user that can only read. Run this, with a long random password in place of the sample one:",
             "statement": _postgres(_identifier(database, "your_database"), _identifier(schema, "public"))},
            {"text": _allow_address(egress, port)},
            {"text": _PANELS},
            {"text": "Enter the user name and the password in the card. The agent can only read with this user, and the card "
                     "tests that before it is trusted."},
        ]
    elif guide == "mysql":
        title = "Create a read-only MySQL user"
        steps = [
            {"text": "Do this in your database tool (phpMyAdmin, the mysql command line or your host's SQL console), or ask "
                     "the person who looks after your database to do it."},
            {"text": "Create a user that can only read and can only connect from this agent's address. Run this, with a long "
                     "random password in place of the sample one:",
             "statement": _mysql(_identifier(database, "your_database"), egress or "THE_AGENTS_FIXED_IP")},
            {"text": _allow_address(egress, port) + ("" if egress else " Put that address where the statement says "
                     "THE_AGENTS_FIXED_IP.")},
            {"text": _PANELS},
            {"text": "Enter the user name and the password in the card. The agent can only read with this user, and the card "
                     "tests that before it is trusted."},
        ]
    elif guide == "ssh":
        title = "Allow a secure tunnel to your database"
        steps = [
            {"text": "Ask the person who looks after your server to create a user on it that is used only for this agent."},
            {"text": "Give that user access only to the database address and port the card shows, and nothing else."},
            {"text": _allow_address(egress, "22")},
            {"text": "Paste the user's private key in the card. Nobody else can read it afterwards, including the agent."},
        ]
    else:
        title = "Create an API key"
        steps = [
            {"text": "Open the settings page of the service where API keys are created."},
            {"text": "Create a key with the fewest permissions that work. Read-only is best when the agent only looks things up."},
            {"text": "Copy the key. If the service shows it only once, copy it before you leave the page."},
            {"text": "If the key has two parts, enter each part in the card that asks for it."},
            {"text": "Enter the key in the card. Nobody else can read it afterwards, including the agent."},
        ]
    return {"guide": guide, "title": title, "steps": steps, "egress_ip": egress}
