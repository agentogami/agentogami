"""The host side of the email capability: the client's own mail account, read at each send.

`EmailHost.bind(spec)` gives compose the sender of ONE agent: the person whose mail account card it uses is the owner of
the agent's workspace on our platform (`spec_owner`, the way an MCP server a client connected is owned), or the
self-test world's owner. A host that cannot say who owns the spec binds nothing that can send (fail closed).

At each send, after dispatch admitted the call under the client's approval:

1. the call is this agent's, in a run of the owner's own account (client and tenant);
2. the run has sent fewer than the config's `max_per_run` (counted per run in this process, the web search cap's way);
3. the owner still has access, and the card `account` is theirs and of kind `smtp` (no other kind is released here);
4. the recipient is on the card's own `allowed_recipients` too (the client's list for the account, which no spec widens);
5. one message is sent (adapters/smtp.deliver). The password lives only inside that call.

A self-test (`fake_writes`) never connects and resolves no password: the message is recorded by a stand-in.

`_Bound.prepare` makes checks 1 to 4 (no password) while dispatch prepares a new call, before a card is made or a
staff rule is looked at, so neither can approve an email this module would refuse.

A Go live agent (`relay`, `hosts/email_relay.py`) holds no password and no card: after checks 1 and 2 it hands the
admitted send to the platform, which makes checks 2 to 5 again with its own records (`send_checked`, the same code as here)
and sends once (`hosts/email_platform.py`).
"""
from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Literal

from agentogami.adapters import smtp
from agentogami.contracts import GuardViolation, SecretRef, ToolOutcome

__all__ = ["Delivery", "EmailHost", "RELAY", "SMTP_KIND", "STAND_IN_ANSWER", "account_of", "email_file", "load_email_owner",
           "probe_card"]

SMTP_KIND = "smtp"
RUNS_KEPT = 1024   # = capabilities/web/adapter._RUNS_KEPT: the runs whose count is remembered, newest kept
STAND_IN_ANSWER = "Self-test: the email was recorded by a stand-in; nothing was sent."


_OFF_CARD_LIST = ("That address is not on the list of recipients the client set for this mail account, so nothing was sent. "
                  "Tell the client.")


_UNKNOWN = ("The email may or may not have been sent. It is not sent again: tell the client to check the mailbox.")
RELAY = "platform"   # `deploy/<env>.email.yaml` of a Go live agent: `{relay: platform}`


def _failure(error: str, message: str) -> ToolOutcome:
    return ToolOutcome.no_effect_failure(model_result={"error": error, "message": message})


@dataclass(frozen=True)
class Delivery:
    """What one checked send did. `refused` and `not_sent` sent nothing (`error` and `message` are what the model reads);
    `sent` reached the server once; `unknown` may have."""
    outcome: Literal["sent", "not_sent", "refused", "unknown"]
    error: str | None = None
    message: str | None = None
    message_id: str | None = None
    to: str | None = None

    def tool_outcome(self) -> ToolOutcome:
        if self.outcome == "sent":
            return ToolOutcome.success(receipt={"message_id": self.message_id, "to": self.to},
                                       model_result={"sent": True, "to": self.to})
        if self.outcome in ("refused", "not_sent"):
            return _failure(self.error or "email_not_sent", self.message or "The email was not sent.")
        # I7, design 8.4: the message may have been delivered. Never sent again; the run stops for reconciliation.
        return ToolOutcome.uncertain(model_result={"error": "outcome_unknown", "message": _UNKNOWN})


def account_of(destination: Any) -> tuple[smtp.SmtpAccount, tuple[str, ...]]:
    """The account and the card's allowed recipients from a stored `smtp` destination (credential_routes checked it)."""
    from agentogami.capabilities.email.adapter import address_of, rule_of
    fields = dict(destination)
    sender = address_of(fields["sender"])
    account = smtp.SmtpAccount(host=fields["host"], port=fields["port"], security=fields["security"], sender=sender,
                               username=fields.get("username") or sender)
    return account, tuple(rule_of(item) for item in fields["allowed_recipients"])


class _Bound:
    def __init__(self, host: "EmailHost", owner):
        self._host, self._owner = host, owner
        self._config = None

    def remember(self, config) -> None:
        """The agent's email config, from the capability's `make_parts` (the one place it is validated)."""
        self._config = config

    async def prepare(self, identity, spec, context, registry, *, args):
        """Dispatch's preparation of a new `send_email` call, before a card is made or a staff rule is looked at. Every
        check `send` makes short of the password and the connection: the owner, the agent's rules of a call, the run's
        `max_per_run` and the mail account card's own list of recipients. A refusal raises `EmailRefused`, so no approval
        row, rule or card is written and the model reads why; `send` checks all of it again."""
        from agentogami.capabilities.email.adapter import EmailRefused, SendEmailArgs, allowed, check_call
        config = self._config
        relayed = self._host.relay is not None
        if config is None or (self._owner is None and not relayed):
            raise EmailRefused("This agent's mail account is not connected on this host, so nothing was sent.")
        principal = identity.principal
        if not relayed and (principal.client_id, principal.tenant_id) != tuple(self._owner[:2]):
            raise EmailRefused("This mail account belongs to another account, so nothing was sent.")
        to = check_call(config, SendEmailArgs.model_validate(dict(args)))
        if self._host.sent_in(identity.run_id) >= config.max_per_run:
            raise EmailRefused(f"This conversation has already sent {config.max_per_run} emails, the most one may send, so "
                               "nothing was sent.")
        # A Go live agent cannot read the card (it is in the platform's vault): the platform checks its list before it sends
        if not self._host.fake_writes and not relayed:
            found = await self._host._card(self._owner, config.account)
            if isinstance(found, ToolOutcome):
                raise EmailRefused(found.model_result["message"])
            if not allowed(found[1], to):
                raise EmailRefused(_OFF_CARD_LIST)
        return context

    def _identity(self, action):
        from agentogami.kernel.dispatch.capability import authorized_action
        from agentogami.kernel.dispatch.namespaces import namespace_context
        authority, call = namespace_context()
        if (authority is None or call is None or not authority.active or not call.active or authority.capability != "email"
                or call.authority is not authority or authorized_action() is not action):
            raise GuardViolation("email requires current dispatch authority")
        identity = authority.deps.identity
        if action.prepared.call_key[0] != identity.run_id or action.generation != identity.generation:
            raise GuardViolation("email requires current dispatch authority")
        return identity

    async def send(self, action, config) -> ToolOutcome:
        from agentogami.capabilities.email.adapter import EmailRefused, SendEmailArgs, check_call
        identity = self._identity(action)
        relay = self._host.relay
        if self._owner is None and relay is None:
            return _failure("email_not_connected", "This agent's mail account is not connected on this host, so nothing "
                            "was sent.")
        principal = identity.principal
        if relay is None and (principal.client_id, principal.tenant_id) != tuple(self._owner[:2]):
            return _failure("email_not_connected", "This mail account belongs to another account, so nothing was sent.")
        if self._host.fake_writes:
            run = identity.run_id
            try:
                args = SendEmailArgs.model_validate(dict(action.prepared.args))
                to = check_call(config, args)    # the same rules dispatch applied before asking
            except (EmailRefused, ValueError) as refused:
                return _failure("email_refused", getattr(refused, "model_reason", "The email was refused; nothing was sent."))
            if self._host.sent_in(run) >= config.max_per_run:
                return _limit(config)
            self._host.count(run)
            self._host.fake_effects.append({"to": to, "subject": args.subject, "body": args.body})
            return ToolOutcome.success(receipt={"stand_in": True}, model_result={"sent": False, "note": STAND_IN_ANSWER})
        if relay is not None:
            return (await self._relayed(relay, action, config, identity.run_id)).tool_outcome()
        return (await self._host.send_checked(self._owner, config, identity.run_id, action.prepared.args)).tool_outcome()

    async def _relayed(self, relay, action, config, run: str) -> Delivery:
        """Checks 1 and 2 here, then the platform (`hosts/email_relay.py`). No answer in time is `unknown`."""
        from agentogami.capabilities.email.adapter import EmailRefused, SendEmailArgs, check_call
        from agentogami.hosts.email_relay import RelaySend, relay_key
        try:
            args = SendEmailArgs.model_validate(dict(action.prepared.args))
            to = check_call(config, args)
        except (EmailRefused, ValueError) as refused:
            return Delivery("refused", "email_refused", getattr(refused, "model_reason", "The email was refused; nothing was "
                                                                "sent."))
        if self._host.sent_in(run) >= config.max_per_run:
            return Delivery("refused", "email_limit", _limit_text(config))
        self._host.count(run)   # handed to the platform: it may be sent, whatever the answer
        answer = await relay.send(RelaySend(key=relay_key(action), run_id=run, to=to, subject=args.subject, body=args.body))
        if answer is None or answer.outcome == "unknown":
            return Delivery("unknown")
        if answer.outcome == "sent":
            return Delivery("sent", message_id=answer.message_id, to=to)
        return Delivery("not_sent", "email_not_sent", answer.message or "The platform did not send the email, so nothing was "
                        "sent. Tell the client.")


def _limit_text(config) -> str:
    return (f"This conversation has already sent {config.max_per_run} emails, the most one may send, so nothing was sent.")


def _limit(config) -> ToolOutcome:
    return _failure("email_limit", _limit_text(config))


class EmailHost:
    """One per host. `owner` (a self-test world's, or a fixed deployment's) is (client, tenant, subject); `spec_owner` (our
    platform) maps a spec name to the (tenant, subject) who owns that workspace. `open_session` is the SMTP adapter's seam
    (tests give a fake; nothing else does)."""

    def __init__(self, credentials, *, authority, client_id: str, owner=None, spec_owner=None, fake_writes: bool = False,
                 open_session=None, relay=None):
        self._credentials, self._authority, self._client_id = credentials, authority, client_id
        self.relay = relay    # A Go live agent's outbox to the platform (hosts/email_relay.EmailRelay), else None
        self._owner = None if owner is None else tuple(owner)
        self._spec_owner = spec_owner
        self.fake_writes = fake_writes is True
        self.fake_effects: list[dict] = []
        self.open_session = open_session or smtp.public_session
        self._sent: OrderedDict[str, int] = OrderedDict()

    def bind(self, spec) -> _Bound:
        owner = self._owner
        if owner is None and self._spec_owner is not None:
            who = self._spec_owner(spec.name)
            owner = None if who is None else (self._client_id, *tuple(who))
        return _Bound(self, owner)

    def sent_in(self, run: str) -> int:
        return self._sent.get(run, 0)

    def count(self, run: str) -> None:
        self._sent[run] = self._sent.get(run, 0) + 1
        self._sent.move_to_end(run)
        while len(self._sent) > RUNS_KEPT:
            self._sent.popitem(last=False)

    async def send_checked(self, owner, config, run: str, raw_args, *, claim=None) -> Delivery:
        """Checks 2 to 5 of an admitted send and the one connection, from `owner`'s card `config.account` (checks 1 and 3 read
        the owner's current access). `run` is the key the per-run count is kept under. `claim` (the platform's ledger)
        is awaited after every check and before the connection: False means this send was already claimed, so nothing is sent
        and the outcome is `unknown` (the caller reads its ledger)."""
        from agentogami.capabilities.email.adapter import EmailRefused, SendEmailArgs, allowed, check_call
        try:
            args = SendEmailArgs.model_validate(dict(raw_args))
            to = check_call(config, args)    # the same rules dispatch applied before asking
        except (EmailRefused, ValueError) as refused:
            return Delivery("refused", "email_refused", getattr(refused, "model_reason", "The email was refused; nothing was "
                                                                "sent."))
        if self.sent_in(run) >= config.max_per_run:
            return Delivery("refused", "email_limit", _limit_text(config))
        found = await self._account(owner, config.account)
        if isinstance(found, ToolOutcome):
            return Delivery("refused", found.model_result["error"], found.model_result["message"])
        account, card_rules, password = found
        if not allowed(card_rules, to):
            return Delivery("refused", "email_refused", _OFF_CARD_LIST)
        try:
            message = smtp.build_message(account, to=to, subject=args.subject, body=args.body)
        except Exception:  # noqa: BLE001 - the values were checked; a refusal here sends nothing
            return Delivery("refused", "email_refused", "The email could not be written as a message, so nothing was sent.")
        if claim is not None and not await claim():
            return Delivery("unknown")
        self.count(run)   # an attempt that may reach the server counts, whatever its answer
        result = await smtp.deliver(account, password, message, open_session=self.open_session)
        del password
        if isinstance(result, smtp.Sent):
            return Delivery("sent", message_id=result.message_id, to=to)
        if isinstance(result, smtp.NotSent):
            return Delivery("not_sent", "email_not_sent", f"The mail server did not take the email ({result.reason}), so "
                            "nothing was sent. Tell the client.")
        return Delivery("unknown")

    async def _card(self, owner, ref: str):
        """((the owner's current identity, the card's row), the card's allowed recipients, the account) of the owner's `smtp`
        card `ref`, or a failure outcome. Reads no password."""
        current = await self._authority.current(*owner)
        if current is None:
            return _failure("email_not_connected", "The person whose mail account this is has no access here any more, so "
                            "nothing was sent.")
        resolver = self._credentials._resolver(current.principal, ref)
        try:
            prepared = await resolver._prepare(SecretRef(secret=ref))
        except Exception:  # noqa: BLE001
            prepared = None
        if not isinstance(prepared, tuple) or prepared[0]["kind"] != SMTP_KIND or prepared[0]["destination"] is None:
            return _failure("email_not_connected", "The client has not entered this agent's mail account yet, so nothing was "
                            "sent. Ask them to fill in its card.")
        row = prepared[0]
        try:
            account, rules = account_of(row["destination"])
        except Exception:  # noqa: BLE001 - a changed or unreadable card sends nothing; its detail is not passed on
            return _failure("email_not_connected", "The mail account card could not be read, so nothing was sent.")
        return (current, row), rules, account

    async def _account(self, owner, ref: str):
        """(account, the card's allowed recipients, password) of the owner's `smtp` card `ref`, or a failure outcome."""
        found = await self._card(owner, ref)
        if isinstance(found, ToolOutcome):
            return found
        (current, row), rules, account = found
        try:
            pinned = self._credentials._resolver(current.principal, ref, revision=row["revision"])
            password = (await pinned.resolve(SecretRef(secret=ref))).reveal()
        except Exception:  # noqa: BLE001 - a changed or unreadable card sends nothing; its detail is not passed on
            return _failure("email_not_connected", "The mail account card could not be read, so nothing was sent.")
        return account, rules, password


async def probe_card(credentials, actor, ref: str, row, *, open_session=None) -> dict:
    """The card's Test (CredentialService.probe, kind `smtp`): log in to the account's server and quit, sending no message.
    `row` is the card as the probe began; the password is read at that revision. {'ok', 'error'}: a word, never the server's
    text."""
    try:
        account, _ = account_of(row["destination"])
        pinned = credentials._resolver(actor, ref, revision=row["revision"])
        password = (await pinned.resolve(SecretRef(secret=ref))).reveal()
    except Exception:  # noqa: BLE001
        return {"ok": False, "error": "smtp_probe_failed"}
    return await smtp.probe(account, password, open_session=open_session or smtp.public_session)


def email_file(root, env: str):
    return root / "deploy" / f"{env}.email.yaml"


def load_email_owner(client) -> tuple[str, str] | str | None:
    """(account, user) whose mail account cards this deployment's agents send from, from `deploy/<env>.email.yaml` (the
    operator's file, the shape of `deploy/<env>.woocommerce.yaml`: names only, never a value), or None when there is none.
    Our platform never reads it: there the owner is the workspace's (EmailHost `spec_owner`). a Go live agent's file
    is exactly `{relay: platform}` (the export writes it), and this returns `RELAY`: the platform sends for it. A file that
    is neither refuses the start, naming the file."""
    import yaml
    from agentogami.hosts.settings import SettingsError
    if getattr(client, "root", None) is None:
        return None
    path = email_file(client.root, client.env)
    if not path.is_file():
        return None
    where = f"deploy/{client.env}.email.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise SettingsError(where, "is not readable YAML") from None
    if raw == {"relay": RELAY}:
        return RELAY
    if (not isinstance(raw, dict) or set(raw) != {"account", "user"}
            or not all(isinstance(raw[key], str) and raw[key].strip() and len(raw[key]) <= 128 for key in raw)
            or raw["account"] == "*"):
        raise SettingsError(where, "must name exactly the account and the user who own the mail account cards")
    return raw["account"], raw["user"]
