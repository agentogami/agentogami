"""The email capability's catalog declaration, inert until a trusted host binds the client's mail account.

The spec's config holds what the client decides for this agent: which mail account card it sends from (`account`, the
credential ref of a card of kind `smtp`, never a value), whom it may write to (`allowed_recipients`) and the limits. The mail
server, the sender address, the login and the password are on that card (the client's own entry, sealed), never in a spec.
"""
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from agentogami.contracts import GuardViolation

# P-EMAIL rows of docs/REFERENCE-PARAMETERS.md section 16 (NET-NEW): a reply or a notice per conversation, not a mailing.
DEFAULT_MAX_PER_RUN = 5
DEFAULT_MAX_SUBJECT_CHARS = 200
DEFAULT_MAX_BODY_CHARS = 10_000
MAX_RECIPIENT_RULES = 100


class EmailConfig(BaseModel):
    model_config = ConfigDict(strict=True, frozen=True, extra="forbid")
    account: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]
    allowed_recipients: Annotated[tuple[str, ...], Field(min_length=1, max_length=MAX_RECIPIENT_RULES, strict=False)]
    max_per_run: int = Field(default=DEFAULT_MAX_PER_RUN, ge=1, le=50)
    max_subject_chars: int = Field(default=DEFAULT_MAX_SUBJECT_CHARS, ge=1, le=998)
    max_body_chars: int = Field(default=DEFAULT_MAX_BODY_CHARS, ge=1, le=50_000)

    @field_validator("allowed_recipients")
    @classmethod
    def _rules(cls, value):
        from .adapter import rule_of
        rules = tuple(rule_of(item) for item in value)
        if len(set(rules)) != len(rules):
            raise ValueError("allowed recipients are listed once each")
        return rules


class EmailDescriptor:
    id = "email"
    version = "1.0.0"
    provides = frozenset({"email"})
    requires = frozenset()
    config_model = EmailConfig
    kernel_compat = ">=0.1.0,<2.0.0"

    def __init__(self, *, host=None):
        self._host = host

    def build(self, ctx):
        config = ctx.config if isinstance(ctx.config, EmailConfig) else EmailConfig.model_validate(ctx.config)
        host = self._host or getattr(ctx, "_email", None)
        if host is None:
            raise GuardViolation("email requires a trusted mail account binding")
        from .adapter import make_parts
        return make_parts(host, config)


descriptor = EmailDescriptor()
_SHIPPED_DESCRIPTOR = descriptor
