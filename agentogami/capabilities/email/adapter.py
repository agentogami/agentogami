"""The `send_email` tool: one plain-text email to one allowed address, asked of the client on every call.

The rules of a call are checked before anything is asked or sent, in the tool's resource resolver, which dispatch runs while
it prepares the write (design section 7.3 step 2): a refused call gets no approval card, no operation and no connection,
and the model reads why. The checks:

- one recipient, a plain address (no display name, no list, no line break: header injection is refused, never cleaned);
- the recipient is on the agent's `allowed_recipients` (exact addresses, or `@domain` for every address of exactly that
  domain): the client's configuration, which the model cannot change (the host checks the mail account's own list again);
- the subject is one line of at most `max_subject_chars`, the body at most `max_body_chars`; no attachments, no HTML.

The write is `WRITE_UNSAFE` (design section 8.3: email): one send per call, a lost answer is `unknown` and never sent again.
Its approval is the connector writes' one rule (`connector.write`, WR1): every call is the client's own card, which shows
the recipient, the subject and the whole body; the approval binds to those exact arguments (dispatch's action digest), so a
changed body is a new card. The per-run count is the host's (hosts/email.py), checked again where the message is sent.
"""
from __future__ import annotations

import re

from pydantic import BaseModel, ConfigDict, Field

from agentogami.connector_recipes import ASKS_FIRST, CONNECTOR_WRITE_SCOPE, EMAIL_TOOL, every_call
from agentogami.contracts import ApprovalWhen, CapabilityParts, EffectClass, ToolBinding, ToolSpec

__all__ = ["EmailRefused", "SendEmailArgs", "TOOL", "address_of", "allowed", "check_call", "make_parts", "rule_of"]

TOOL = EMAIL_TOOL
TOOL_TIMEOUT_S = 35.0   # NET-NEW: the SMTP adapter's 30 s socket bound (OBSERVED, Hermes) plus the kept query's 5 s margin

# NET-NEW: a plain address only. A local part of the common unquoted characters and a domain of letters, digits and hyphens
# with a dot; no quotes, comments, display names, spaces, commas or line breaks, so one field is one recipient.
_LOCAL = r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*"
_DOMAIN = r"(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}"
_ADDRESS = re.compile(f"({_LOCAL})@({_DOMAIN})")
_DOMAIN_RULE = re.compile(f"@({_DOMAIN})")
MAX_ADDRESS_CHARS = 254   # RFC 5321 section 4.5.3.1.3 (a path of 256 with its brackets)
MAX_LOCAL_CHARS = 64      # RFC 5321 section 4.5.3.1.1


class EmailRefused(ValueError):
    """A call the rules refuse. `model_reason` is what the model reads (dispatch shows only this: `_named_reason`)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.model_reason = reason


class SendEmailArgs(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    # Bounds of the wire only; the agent's own limits are checked in `check_call` with a reason the model can act on.
    to: str = Field(min_length=3, max_length=MAX_ADDRESS_CHARS, description="One email address.")
    subject: str = Field(min_length=1, max_length=998, description="One line.")   # RFC 5322 section 2.1.1 line limit
    body: str = Field(min_length=1, max_length=50_000, description="Plain text.")  # OBSERVED: Hermes MAX_MESSAGE_LENGTH


def address_of(text: str) -> str:
    """The address in lower case; EmailRefused for anything that is not exactly one plain address."""
    if not isinstance(text, str) or any(ord(char) < 32 or ord(char) == 127 or char in "  \u0085" for char in text):
        raise EmailRefused("The recipient holds a line break or a control character, so nothing was sent. Give one plain "
                           "address, like name@example.com.")
    found = _ADDRESS.fullmatch(text)
    if found is None or len(text) > MAX_ADDRESS_CHARS or len(found.group(1)) > MAX_LOCAL_CHARS:
        raise EmailRefused("The recipient is not one plain email address (no name, list, comma or angle brackets), so "
                           "nothing was sent. Give one address, like name@example.com.")
    return text.lower()


def rule_of(text: str) -> str:
    """One allowed-recipients entry: an address, or `@domain` for every address of exactly that domain. ValueError otherwise."""
    if isinstance(text, str) and _DOMAIN_RULE.fullmatch(text) and len(text) <= MAX_ADDRESS_CHARS:
        return text.lower()
    try:
        return address_of(text)
    except EmailRefused:
        raise ValueError("an allowed recipient is one address or @domain") from None


def allowed(rules, address: str) -> bool:
    """Whether `address` (from `address_of`) matches one of `rules` (from `rule_of`): the same address, or exactly its
    domain. A subdomain is another domain."""
    domain = "@" + address.rpartition("@")[2]
    return any(rule == address or rule == domain for rule in rules)


def check_call(config, args: SendEmailArgs) -> str:
    """The checked recipient of one call under the agent's config; EmailRefused naming what to change."""
    to = address_of(args.to)
    if not allowed(config.allowed_recipients, to):
        raise EmailRefused("This agent may not email that address: it is not on the list of recipients the client set, so "
                           "nothing was sent and you cannot add it. Tell the client, who can change the list.")
    subject = args.subject
    if any(ord(char) < 32 or ord(char) == 127 or char in "  \u0085" for char in subject):
        raise EmailRefused("The subject must be one line with no line breaks or control characters, so nothing was sent.")
    if len(subject) > config.max_subject_chars:
        raise EmailRefused(f"The subject is longer than {config.max_subject_chars} characters, so nothing was sent. "
                           "Shorten it.")
    if len(args.body) > config.max_body_chars:
        raise EmailRefused(f"The message is longer than {config.max_body_chars} characters, so nothing was sent. "
                           "Shorten it.")
    if "\x00" in args.body:
        raise EmailRefused("The message holds a null character, so nothing was sent.")
    return to


def _describe(args: SendEmailArgs) -> str:
    """The client's card: the exact recipient, subject and whole body this approval sends (and nothing else)."""
    return (f"Send an email to {args.to.lower()} from your mail account.\nSubject: {args.subject}\n\n{args.body}\n\n"
            "Once sent, an email cannot be taken back.")


def make_parts(host, config) -> CapabilityParts:
    remember = getattr(host, "remember", None)
    if callable(remember):
        remember(config)    # the host's `prepare` checks this agent's limits before any card or staff rule
    def resolve(args: SendEmailArgs, context) -> str:
        # design section 8.3: `system:kind:id`. A lost answer blocks this recipient until an operator resolves it.
        return "email:recipient:" + check_call(config, args)

    spec = ToolSpec(name=TOOL, version="1", input_model=SendEmailArgs, effect=EffectClass.WRITE_UNSAFE,
                    scopes=(CONNECTOR_WRITE_SCOPE,), approval=ApprovalWhen(predicate=every_call),
                    resolve_resource=resolve, describe=_describe, untrusted=False, timeout_s=TOOL_TIMEOUT_S)

    async def send_email(action, context):
        """Send one plain-text email from the client's own mail account to one address on the client's list of
        recipients."""
        return await host.send(action, config)
    send_email.__doc__ = ("Send one plain-text email from the client's own mail account to one address on the client's list of recipients. "
                          f"{ASKS_FIRST}. If the answer is lost, the outcome is unknown: never send it again, tell the client to check.")
    send_email._agentogami_email = True   # connector_recipes.connector_writes: the `connector.write` rule decides it
    from agentogami.capabilities.email.fixture import EmailLostResponseFixture
    return CapabilityParts(tools=(ToolBinding(spec=spec, fn=send_email,
                                              fixtures=(EmailLostResponseFixture(spec, send_email, host),)),))
