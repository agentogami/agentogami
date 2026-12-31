"""04.88 / D148,D153: durable connection requests, never verification truth.

Reuse note_destination's bounded store/writer/receipt protocol (design 7.3,8.3).
The descriptor requests a write-only card; it grants no destination authority.
"""
from __future__ import annotations

import json
import base64
import ipaddress
import re
import struct
from dataclasses import dataclass
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from brain.build_destination import ToolOutcome
from brain.facts import CONNECTIONS_CLOSED, KIND_CLOSED, connections_closed, kind_closed
from brain.note_destination import BrainNoteDestination, _CHANGED
from brain.ext.workspace import WorkspaceError, _BrainNoteChanged, _BrainNoteRenderRefused


@dataclass(frozen=True)
class _BoundConnections:
    destination: object
    credentials: object
    introspection: object
    principal: object
    run_id: str
    generation: int
    check: object = None
    trials: object = None   # RF-18: the host's dry runs for this person and workspace (hosts/brain_trials.BrainTrials); None: none here


class _Args(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class RefArgs(_Args):
    ref: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]



# agentogami/adapters/sql/__init__.py:SqlDestination.__post_init__ (with changes).
# Draft data cannot import adapters. The authenticated PUT independently applies
# the trusted runtime types; accepting a draft never authorizes network access.
def _host(host):
    if not host or any(c in host for c in "/\\@, %\r\n\t"):
        raise ValueError("destination must be one bare host")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?", host):
            raise ValueError("destination host is invalid") from None


class BastionDestination(_Args):
    credential: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    credential_version: Annotated[str, StringConstraints(pattern=r"^(0|[1-9][0-9]*)$", max_length=20)]
    bastion_host: Annotated[str, StringConstraints(max_length=253)]
    bastion_port: int = Field(ge=1, le=65535)
    host_key: Annotated[str, StringConstraints(max_length=128)]
    target_ip: Annotated[str, StringConstraints(max_length=45)]

    @model_validator(mode="after")
    def fixed(self):
        _host(self.bastion_host)
        
        # agentogami/adapters/sql/__init__.py:SqlSshRoute.__post_init__ (with changes).
        try:
            ip = ipaddress.ip_address(self.target_ip)
            if ip.is_unspecified or ip.is_multicast or ip.is_link_local or ip.is_reserved or "%" in self.target_ip:
                raise ValueError
            kind, encoded = self.host_key.split(" ")
            wire = base64.b64decode(encoded, validate=True)
            size = struct.unpack(">I", wire[:4])[0]
            if wire[4:4 + size] != kind.encode("ascii") or kind != "ssh-ed25519":
                raise ValueError
            if struct.unpack(">I", wire[4 + size:8 + size])[0] != 32 or len(wire) != size + 40:
                raise ValueError
        except (ValueError, TypeError, AttributeError, struct.error):
            raise ValueError("SSH needs a numeric target and one pinned ed25519 host key") from None
        return self


class DatabaseDestination(_Args):
    host: Annotated[str, StringConstraints(max_length=253)]
    port: int = Field(ge=1, le=65535)
    database: Annotated[str, StringConstraints(max_length=128)]
    schema_name: Annotated[str, StringConstraints(max_length=128)] = Field(alias="schema")
    driver: Literal["postgresql", "mysql"]
    ssh: BastionDestination | None = None

    @model_validator(mode="after")
    def fixed(self):
        _host(self.host)
        if not all(re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_]*", name) for name in (self.database, self.schema_name)):
            raise ValueError("database and schema must be fixed identifiers")
        return self


class ConnectionNeed(RefArgs):
    # NET-NEW bounds: small human-readable card fields, below the note byte cap. `smtp` is a mail account card, which the
    # client fills in. Its four characters in the sent schema are won back by checking the fields' non-emptiness here rather
    # than as `minLength` (the same rule, enforced the same way; the brain's tools block is held to its ceiling).
    service: Annotated[str, StringConstraints(max_length=200)]
    kind: Literal["postgresql", "mysql", "http", "ssh", "smtp"]
    scope: Annotated[str, StringConstraints(max_length=512)]
    destination: DatabaseDestination | None = None

    @model_validator(mode="after")
    def fixed(self):
        if not self.service or not self.scope:
            raise ValueError("a card needs its service and scope")
        if self.kind in {"postgresql", "mysql"}:
            # With no destination the client types the database's address on the card, with the login (as 's mail
            # account); the client's own PUT binds it. A destination the brain names is shown on the card as it is.
            if self.destination is None:
                return self
            if self.destination.driver != self.kind:
                raise ValueError("database need requires its fixed destination")
            if self.destination.ssh is not None and self.destination.ssh.credential == self.ref:
                raise ValueError("database and bastion need separate refs")
        elif self.destination is not None:
            raise ValueError("this kind takes no database destination")
        return self


class CatalogNeed(ConnectionNeed):
    """`ConnectionNeed` with `catalog`, the slug of a ready connection (find_connection). With it the platform fills the card and
    stages the server from the reviewed entry: its address, sign-in and scopes never come from the model's arguments."""
    catalog: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,31}$")] | None = Field(default=None, description=(
        "A ready connection's slug from find_connection: the platform fills the address, sign-in, scopes and card from it."))
    address: Annotated[str, StringConstraints(max_length=63)] | None = Field(default=None, description=(
        "With catalog, when find_connection asks for it: only the client's own part of the address."))

    @model_validator(mode="after")
    def _catalog_alone(self):
        if self.catalog is not None and self.destination is not None:
            raise ValueError("a ready connection takes no destination")
        if self.address is not None and self.catalog is None:
            raise ValueError("address goes with catalog")
        return self


CARD_KEYS = frozenset({"status", "untrusted", "credential_card"})


def asked_need(args, shown):
    """The card a record_connection_need call asked for, as its result shows it: the arguments themselves for a request of the
    designer's own, or for a ready connection (`catalog`) the card the platform filled from the entry, when `shown` is that
    entry's card. None when the arguments do not parse or `shown` is not their card."""
    try:
        asked = CatalogNeed.model_validate(args)
    except (ValueError, TypeError):
        return None
    if asked.catalog is None:
        return asked.model_dump(exclude_none=True, by_alias=True)
    try:
        card = CatalogNeed.model_validate(shown)
    except (ValueError, TypeError):
        return None
    need = card.model_dump(exclude_none=True, by_alias=True)
    return need if card.catalog == asked.catalog and need == shown else None


# P66 (golden e2e G6 run 1): the brain opened ONE generic http card, `demo_shop_key`, for a WooCommerce shop. The platform
# can test and use only the key pair of the deployment's own shop connector (the capability woocommerce), so that card was
# `probe_unsupported` for ever and its source never resolved. The kinds and the shop's own connector are named in the tool's
# description; a call that still asks for a shop key of the brain's own naming is refused here with the refs to use.
#
# Ported from hermes-agent@0a374d167 tools/terminal_tool.py:TERMINAL_TOOL_DESCRIPTION (L158-162: the description of a tool
# names the right tool for each use) and tools/file_tools.py (L104, L477: a result carries a `hint` that points at the
# better call), with changes: the pointer is a refusal that names the deployment's own credential refs, because a wrong
# credential card cannot be undone by the model and leaves a source waiting for the client.
# The shop's own words: WooCommerce (spaced, hyphenated or run together), a wc_ / wc- ref, and the Persian ووکامرس. A service that names
# a third party's product FOR WooCommerce ("Klaviyo for WooCommerce") is that vendor's key, not the shop's: the word before "for"
# is not one of the generic words of a shop's own key ("REST API key for WooCommerce").
_SHOP_WORDS = re.compile(r"woo[\s_-]*commerce|(?<![A-Za-z0-9])wc[_-]|ووکامرس", re.IGNORECASE)
_OTHER_VENDOR = re.compile(r"\b(?!(?:api|rest|key|keys|access|credential|credentials|token|secret|consumer|login|shop|store)\b)"
                           r"[\w.-]+\s+for\s+woo[\s_-]*commerce", re.IGNORECASE)
# P109 (S1 run 2, e2e golden): the brain kept the woocommerce capability in the draft AND opened one generic http card, `shop_key`,
# "Shop at shop.acme-demo.test (live orders, payments and stock)": no WooCommerce word, so P66's check let it through, it
# answered probe_unsupported, stayed pending (Learn open for the whole run) and the connector never got its own pair. When the
# draft holds the woocommerce capability, an http card that names the shop's own address (the deployment's shop file), or calls
# itself the shop's (shop, store) and names its data (orders, stock, payments), is the same card and gets the same refusal. A key
# that names neither (a CRM, a newsletter, a payment provider that is not "the shop") is accepted as before.
_SHOP_NAME = re.compile(r"(?<![A-Za-z0-9])(?:shops?|stores?)(?![A-Za-z0-9])|فروشگاه", re.IGNORECASE)
_SHOP_DATA = re.compile(r"(?<![A-Za-z0-9])(?:orders?|stock|payments?|inventory)(?![A-Za-z0-9])|سفارش|موجودی|پرداخت", re.IGNORECASE)


# Round-14 review (11): "Stripe key for the store's payments" names a shop and its payments, and is Stripe's key: the service names
# the vendor first ("<Name> key"), so it is not the shop's own key and gets no refusal that tells the brain to use the shop connector.
# The first word is a vendor only when it is not one of the shop's own generic words and not part of the shop's own address.
_VENDOR_KEY = re.compile(r"^\s*([A-Z][A-Za-z0-9.-]{2,})\s+(?:API\s+|REST\s+)?(?:key|token|secret|credentials?)\b")
_GENERIC_FIRST = frozenset({"shop", "shops", "store", "stores", "our", "the", "this", "online", "live", "main", "key", "keys", "api",
                            "rest", "orders", "order", "stock", "payments", "payment", "inventory", "wordpress", "woocommerce",
                            "customer", "customers", "website", "site", "access", "read", "consumer"})


def names_another_vendor(parsed, host) -> bool:
    """Whether the service of the http card `parsed` opens with another company's name ("Stripe key ...", "DHL API key ..."), a
    name that is not one of a shop's generic words and not in the shop's own address `host`."""
    found = _VENDOR_KEY.match(parsed.service or "")
    return bool(found) and found.group(1).casefold() not in _GENERIC_FIRST and found.group(1).casefold() not in (host or "").casefold()


def names_the_shop(parsed, host) -> bool:
    """Whether the http card `parsed` is, by its service, ref or scope, a key for the deployment's own shop: it names the shop's
    host (`host`, from deploy/<env>.woocommerce.yaml), or it names a shop or store together with its orders, stock or payments
    (unless the service is another vendor's key, `names_another_vendor`)."""
    text = f"{parsed.service} {parsed.ref} {parsed.scope}"
    address = (host or "").casefold().removeprefix("www.")
    if address and address in text.casefold():
        return True
    return bool(_SHOP_NAME.search(text) and _SHOP_DATA.search(text)) and not names_another_vendor(parsed, address)


CONNECTOR_KINDS = ("The kinds: postgresql or mysql (a database; read its rows with propose_named_query), ssh (a bastion for a "
                   "database, tested through that database), http (a key of a web API: propose_connector first, then a card "
                   "for exactly each ref it names, which its probe read tests). An http key no connector names has no test, "
                   "so its source can only be skipped by the client. For a WooCommerce shop use its own connector, "
                   "propose_agent_ops add_capability woocommerce.")


def shop_refusal(shop) -> str:
    """Why a card for a WooCommerce shop key of the brain's own naming is not opened, and what to do instead. `shop` is the
    deployment's (key ref, secret ref) of its shop connector, or None when the deployment has none."""
    if shop is None:
        return ("This deployment has no WooCommerce shop connector for this account, so a shop key could not be tested or used here. If the "
                "client has a read-only login for the shop's database, open a mysql card for it and read orders with "
                "propose_named_query; otherwise tell the client plainly that orders cannot be looked up. " + CONNECTOR_KINDS)
    return ("A WooCommerce shop is not connected by a key of your own naming: the platform could not test or use it. The shop "
            "has its own connector, the capability woocommerce (propose_agent_ops add_capability woocommerce), which reads "
            f"the shop with this deployment's consumer key and consumer secret. Open two http cards with exactly these refs: "
            f"{shop[0]} (the shop's consumer key) and {shop[1]} (its consumer secret). " + CONNECTOR_KINDS)


# P83: how many times one connection write is applied to a note that moved since it was prepared (NET-NEW: the brain opens at most
# a key, a secret and a database card in one step, so each finds at most two earlier cards landed first; three tries cover that).
_CHANGED_NOTE_TRIES = 3


class BrainConnectionDestination(BrainNoteDestination):
    def __init__(self, bound, shop=None, shop_host=None, catalog=None, mcp_stager=None, connectors=None):
        super().__init__(bound)
        self.shop = shop   # the host's (key ref, secret ref) of this deployment's WooCommerce connector, or None
        self.shop_host = shop_host   # P109: the shop's own host from the same file (shop.example.com), or None
        self.catalog = catalog   # the host's ready connections (agentogami/connections.py: find, staging), or None: none here
        self.mcp_stager = mcp_stager   # the host's MCP server stager (hosts/client_mcp.stage), or None: none here
        self.connectors = connectors   # this workspace's connector drafts (BrainConnectorDestination), or None: none here

    def _draft_holds_woocommerce(self):
        """Whether this workspace's designer draft selects the woocommerce capability (the connector that owns the shop's pair)."""
        from brain.designer_destination import read_draft
        with self.store.writer(self.workspace_id):
            self.bound._status(self.workspace_id)
            try:
                draft = read_draft(self.store, self.workspace_id)
            except WorkspaceError:
                return False   # an unreadable draft fails its own writes; it adds no refusal here
        return draft is not None and "woocommerce" in (draft.spec.get("capabilities") or {})

    def resource(self, name="record_connection_need"):
        if name != "record_connection_need":
            raise WorkspaceError("unknown connection action")
        self.bound._status(self.workspace_id)
        return f"brain:workspace:{self.workspace_id}:connections.md"

    def preconditions(self):
        with self.store.writer(self.workspace_id):
            self.resource()
            return {"note_hash": self._hash(self._read("connections.md"))}

    def execute(self, action, *, check=None, principal=None):
        """`principal` is the run's own (`_BoundConnections.principal`). Issue #112: without the credentials scope the card could never
        be saved (`hosts/credentials.py` answers 404 and the card says "could not be loaded"), so nothing is written and the
        brain is told why."""
        prepared = action.prepared
        if (prepared.tool, prepared.tool_version, prepared.resource_key) != (
                "record_connection_need", "1", self.resource()):
            raise WorkspaceError("connection destination binding changed")
        if principal is not None and connections_closed(principal):
            return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "error": CONNECTIONS_CLOSED}))
        args = prepared.model_dump(mode="json")["args"]
        parsed = CatalogNeed.model_validate(args)
        if parsed.catalog is not None:
            return self._from_catalog(action, args, parsed.catalog, check, parsed.address)
        if principal is not None and kind_closed(principal, parsed.kind, parsed.destination):
            return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "error": KIND_CLOSED}))
        if (parsed.kind == "http" and _SHOP_WORDS.search(f"{parsed.service} {parsed.ref} {parsed.scope}")
                and not _OTHER_VENDOR.search(parsed.service) and (self.shop is None or parsed.ref not in self.shop)):
            return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "error": shop_refusal(self.shop)}))
        if (parsed.kind == "http" and self.shop is not None and parsed.ref not in self.shop and self.shop_host
                and names_the_shop(parsed, self.shop_host) and self._draft_holds_woocommerce()):
            return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "error": shop_refusal(self.shop)}))
        return self._record(action, args, parsed.model_dump(exclude_none=True, by_alias=True), check)

    def _from_catalog(self, action, args, slug, check, address=None):
        """A ready connection: the server is staged and the card filled from the reviewed entry `slug`, whatever else the
        arguments say. An MCP server with a sign-in or a key and a web API whose entry holds its requests are opened this way."""
        def refused(error):
            return ToolOutcome.no_effect_failure(model_result=json.dumps({"ok": False, "error": error}))
        held = None if self.connectors is None else self.connectors.held_url(slug)
        try:
            plan = None if self.catalog is None else self.catalog.staging(slug, address=address, held=held)
        except ValueError as error:
            return refused(str(error)[:1000])
        if plan is None:
            return refused(f"there is no ready connection named {slug!r}; find_connection lists the ready connections")
        if plan["connector"] is not None:
            return self._web_api_from_catalog(action, args, plan, check, refused)
        if plan["kind"] != "mcp" or plan["auth_kind"] == "oauth_registered":
            return refused(f"{plan['label']} is not opened from the catalog yet: connect it as you would without "
                           "the catalog (the connections playbook)")
        if self.mcp_stager is None:
            return refused("ready connections are unavailable on this host")
        try:
            staged = self.mcp_stager(self.bound, plan["name"], plan["url"], auth_kind=plan["auth_kind"], header=plan["header"],
                                     scope=plan["scope"])
        except ValueError as error:
            return refused(str(error)[:1000])
        need = CatalogNeed.model_validate({"ref": staged["ref"], "service": plan["service"], "kind": "http",
                                           "scope": plan["card_scope"], "catalog": slug}).model_dump(exclude_none=True)
        how = ("signs in on it (a Sign in button)" if plan["auth_kind"] == "oauth" else "pastes the key on it")
        follow = (f"The card for {plan['label']} is open; the client {how}, never in the chat. When they say "
                  f"they have, call propose_connector with source mcp_discover and name {plan['name']} (text: its name), then "
                  "switch it on with propose_agent_ops add_mcp_server.")
        return self._record(action, args, need, check, follow=follow)

    def _web_api_from_catalog(self, action, args, plan, check, refused):
        """The card of a ready web API: its connector is staged as propose_connector stages one, and the card names its key's ref. A
        connection with two values has a card for each: the call opens the one whose ref it names, and the first otherwise."""
        if self.connectors is None:
            return refused("ready connections are unavailable on this host")
        staged, error = self.connectors.open_catalog(plan, action.idempotency_key, check)
        if error is not None:
            return refused(error[:1000])
        module, name = staged["module"], plan["name"]
        ref = args["ref"] if args["ref"] in staged["refs"] else staged["refs"][0]
        value = next((words for end, words in plan["values"].items() if ref.endswith("_" + end)), None)
        service = plan["service"] if value is None else f"{plan['label']}, {value}: {plan['gives']}"[:200]
        need = CatalogNeed.model_validate({"ref": ref, "service": service, "kind": "http", "scope": plan["card_scope"],
                                           "catalog": plan["slug"]}).model_dump(exclude_none=True)
        others = [other for other in staged["refs"] if other != ref]
        opened = (f"The card for {plan['label']} is open; the client pastes the key on it, never in the chat. When they say they have, "
                  if value is None else
                  f"The card for the {value} of {plan['label']} is open; the client pastes it there, never in the chat. This connection takes "
                  f"{len(staged['refs'])} values, each on its own card: open the other the same way, with ref {', '.join(others)}, if it is not "
                  "open yet. When the client says that all are in, ")
        follow = (f"{opened}call test_connection on {ref}, then switch the connector on with propose_agent_ops set_tool on its module {module}. "
                  f"Its tools: {', '.join(staged['tools'])}. To choose others (a change joins only when you name it) or to let website "
                  f"visitors use a read, call propose_connector with source catalog and name {name} (text: its name), with operations, "
                  "public or lookup, and switch on the module it returns.")
        return self._record(action, args, need, check, follow=follow)

    def _record(self, action, args, need, check, follow=None):
        # Adapt the committed legacy connection-need shape; only a request is
        # brain-authored. Canonical JSON keeps injected Markdown inert data.
        card = json.dumps({"status": "credential_required", "untrusted": True, "credential_card": need,
                           **({} if follow is None else {"next": follow})}, sort_keys=True)
        block = "## Connection request (untrusted)\n```json\n" + json.dumps(need, sort_keys=True) + "\n```\n"
        def prepare(old):
            old = old or ""
            return (old if block in old else old + ("\n" if old and not old.endswith("\n") else "") + block), card
        with self.store.writer(self.workspace_id):
            self.bound._status(self.workspace_id)
            try:
                receipt = self._write_in_place(action, args, prepare, check)
            except _BrainNoteRenderRefused:
                return ToolOutcome.no_effect_failure(model_result="connection draft exceeds its bounded record limit")
            except _BrainNoteChanged:
                # Raised only before an intent exists (nothing written or journaled): a known refusal, never an unknown outcome
                # (the same answer as the other note writes give), reached only when the note kept moving through every try.
                return ToolOutcome.no_effect_failure(model_result=_CHANGED)
        return ToolOutcome.success(receipt=receipt, model_result=receipt["model_result"])

    def _write_in_place(self, action, args, prepare, check):
        """P83 (golden shop G6 run 2): the cards of one step are prepared together, so the later ones find connections.md changed
        by the earlier ones. That check runs before any intent, snapshot or note byte exists for the key, so the write is applied
        again to the note as it is now (read here under the same writer), up to `_CHANGED_NOTE_TRIES` times, instead of ending as
        an unknown outcome that only an operator's reconcile clears. A note that did not move (the refusal is about something
        else) is not retried, and nothing after the intent is: a changed note then stays an unknown outcome (I7)."""
        prepared, current, tried = action.prepared, None, dict(action.prepared.preconditions)
        for attempt in range(_CHANGED_NOTE_TRIES):
            try:
                return self.store.write_brain_note(self.workspace_id, "connections.md", action.idempotency_key,
                    binding=[prepared.tool, "1", prepared.resource_key], args=args,
                    preconditions=dict(prepared.preconditions), prepare=prepare, check=check, current_preconditions=current)
            except _BrainNoteChanged:
                now = {"note_hash": self._hash(self._read("connections.md"))}
                if now == (current or tried) or attempt == _CHANGED_NOTE_TRIES - 1:
                    raise
                current = now
