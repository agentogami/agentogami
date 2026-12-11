"""`deploy/<env>.yaml`: where an agent runs (design section 12.2 L1212-1225; gateway-budget.md section 4,
provider config Q1; work item 02.90). `agent.yaml` says what the agent is, and holds no secret, URL or
environment detail; this file holds them, every secret as a `SecretRef` (a name, never a value).

Stage 2 reads:

- `environment`: `dev`, `test` or `prod`;
- `state.postgres_dsn`: the database's `SecretRef` (bootstrap's; compose does not use it);
- `providers.<name>`: the `wire` (`anthropic` or `openai`), `base_url`, `api_key` (a `SecretRef`),
  an optional `unbilled_errors_source`, its `server` (`gateway`, the default, `ollama` or `vllm`: 02.57,
  ), and `models.<model>`, each with its `window`, `max_output`, `prices` (integer micro-units of
  `currency` per million tokens: `input`, `output`, `cache_read`, `cache_write`), `price_source` and
  `price_date`, its prompt-cache setting `cache`, `auto` (the default), `on` or `off`, and
  `cache_checked`, the date of the admin's check that `on` needs (02.57), and `reasoning_echo`, the opt-in
  that sends the model's reasoning back (02.57b). A role in `agent.yaml` names `provider:model`
 ;
- `cache_ttl`: the deployment's one cache-marker TTL, `5m` (the default) or `1h`;
- `budget.principal_day`: the principal's day allowance (a host and deploy setting), and with it the cap of
  the `trial` plan, the default (the `paid` plan's cap and its accounts are `deploy/<env>.plans.yaml`,
  `hosts/plans.py`);
- `identity.tokens`: the v1 token table of the host's authenticator (02.42 part 2; the manager's ruling ):
  each entry's `token` is a `SecretRef`, never a value; `account` and `user` become the principal's `tenant_id`
  and `subject_id` (`policy.tenancy.principal_for`, P-DP1); `scopes` is the host's grant and `roles` the roles
  the spec's `policy.roles` intersect it with; `kind` is `user` unless given. `validate` refuses two
  entries for one account and user and the account `*` (rules `token-duplicate` and `token-account`).

- `identity.google` (additive, absent = off): Studio's "Continue with Google", invite-only. `client_id` and
  `client_secret` are `SecretRef`s, `public_origin` is the address people reach the host at (`https://host[:port]`;
  `http://` only for `127.0.0.1` or `localhost`; the redirect URI is that plus `/api/auth/google/callback`, never
  derived from a request's `Host`), and `allow` lists who may sign in: each entry is a token entry's identity fields
  (`account`, `user`, `scopes`, `roles`, `kind`, `client_staff`) with a lowercase ASCII `email` in place of the `token`; `kind` is `user`
  A start is refused (this schema, one line naming the entry) for an email not shaped `a@b`, one email twice, the
  account `*`, and an entry naming the same account and user as a token entry (or another email's) with another
  grant (scopes, roles, kind, client_staff): one person has one grant, whichever way they sign in.

04.10 also reads `mcp.<server>` bindings: Streamable HTTP `url` with `auth: {secret}`, or a reviewed
`stdio` package/version and sha256 pin with arguments and environment names. Loading a binding never
constructs a transport; MCP runtime assembly remains refused until 04.11-13.

The design's other sections (`artifacts`, `hosting`, `secrets`, and `identity.oidc_issuer` and
`identity.audience`: the identity provider is open, design section 16) are refused with "not in stage 2", and any
other unknown key at every level. 02.55 ships `deploy/dev.yaml` on this schema (the anthropic gateway on both
wires, the owner's priced `code/` models), with no new field.

A refusal never echoes a value (`hide_input_in_errors`): a key pasted where its reference belongs
stays out of the error.
"""

from __future__ import annotations

import re
from datetime import date
from collections.abc import Mapping
from types import MappingProxyType
from typing import Annotated, Any, Literal

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    WrapSerializer,
    field_validator,
    model_validator,
)

from agentogami.contracts import AgentSpec, Cost, PrincipalKind, SecretRef, SpecRejected
from agentogami.contracts import _SpecName, _key_leaks
from agentogami.kernel.budget import PeriodAllowances
from agentogami.kernel.compose.mcp import McpBindingSpec, _has_credential_binding_key
from agentogami.kernel.gateway.cache import CacheMode, CacheTtl
from agentogami.kernel.gateway.provider_types import Server

__all__ = [
    "LATER_IDENTITY_KEYS",
    "LATER_SECTIONS",
    "DeployBudgetSpec",
    "DeployModelSpec",
    "DeploySpec",
    "GoogleAllowSpec",
    "GoogleSpec",
    "QA_DOMAINS",
    "QaPersonSpec",
    "IdentitySpec",
    "PricesSpec",
    "ProviderSpec",
    "StateSpec",
    "TokenSpec",
    "period_allowances",
]

LATER_SECTIONS = ("artifacts", "hosting", "secrets")
"""The design's `deploy/<env>.yaml` sections no stage-2 item reads (design L1212-1225)."""

LATER_IDENTITY_KEYS = ("oidc_issuer", "audience")
"""The design's `identity:` keys (L1222) no stage-2 item reads: the identity provider is open (design section 16).
Stage 2 reads `identity.tokens` only."""

# A provider or model name: the part of a role's `provider:model` before or after the colon.
_Name = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]*$")]
_ProviderName = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
_Count = Annotated[int, Field(strict=True, gt=0)]
_MicroUnits = Annotated[int, Field(strict=True, ge=0)]
_READ_ONLY = AfterValidator(MappingProxyType)
_AS_DICT = WrapSerializer(lambda value, serialize: serialize(dict(value)))


# Ported from hermes-agent@0a374d167 hermes_cli/cli_init_mixin.py (L34-36: `"off" if _raw_tp is False else
# str(_raw_tp)`, "YAML 1.1 parses bare `off` as False"), with changes: the bare `on` too, read as True;
# anything else is checked as given.
def _yaml_word(value: Any) -> Any:
    """`on` and `off` as written: `yaml.safe_load` reads the bare words as the booleans."""
    return "on" if value is True else "off" if value is False else value


_Cache = Annotated[CacheMode, BeforeValidator(_yaml_word)]


class _DeployRecord(BaseModel):
    """Every record of the deploy file: frozen, an unknown key refused, and no input in an error."""

    model_config = ConfigDict(frozen=True, extra="forbid", hide_input_in_errors=True)


class PricesSpec(_DeployRecord):
    """A model's prices, in integer micro-units of `currency` per million tokens (design section 9.1
    L919)."""

    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]
    input: _MicroUnits
    output: _MicroUnits
    cache_read: _MicroUnits
    cache_write: _MicroUnits


class DeployModelSpec(_DeployRecord):
    """One model a provider serves: its context window, its output limit and its prices, with where
    and when the prices were read, and its prompt-cache setting.

    `cache`: whether its requests carry Hermes's cache
    markers, with the deployment's `cache_ttl`. `off` sends none; `on` sends them on the Anthropic wire, and the
    conversation's `prompt_cache_key` on the OpenAI wire; `auto` does the same only on the vendor's own API
    (`api.anthropic.com`, `api.openai.com`), never through a gateway, which every anthropic wire is
    (`gateway/cache.py:marker_ttl`, `sends_cache_key`).

    `cache_checked` (02.57): the date of the admin's one-conversation check that showed cache reads
    coming back on this model's route, in `price_date`'s form. `compose.validate` refuses `on` without it
    (rule `cache-unchecked`, `validation.py`), not this schema, so the refusal comes with its fix hint.

    `reasoning_echo` (02.57b, Hermes's `model.reasoning_echo`, `agent/reasoning_params.py:
    _reasoning_echo_opt_in` L175-178, "covers gateways the host rules miss"): sends the model's own
    reasoning back in `reasoning_content`, with the pad on a turn that kept none, for a model on the openai
    wire's gateway that Hermes's echo table does not name (`gateway/provider_types.py`). It only turns the
    echo on, as Hermes's `or self._reasoning_echo_opt_in()` (L170-171) does, and it is a strict bool.
    `compose.validate` refuses it where it would be ignored (rule `echo-unsupported`, `validation.py`): on the
    anthropic wire, on a local server, and on a Claude or Gemini model."""

    window: _Count
    max_output: _Count
    prices: PricesSpec
    price_source: Annotated[str, StringConstraints(min_length=1)]
    price_date: date
    cache: _Cache = "auto"
    cache_checked: date | None = None
    reasoning_echo: bool = Field(default=False, strict=True)
    # Explicit operator declaration for this exact model/provider route.
    # True requests 1536; False omits the optional embeddings API parameter.
    embedding_dimensions_supported: bool = Field(default=False, strict=True,
        description="This model route supports embedding dimension selection; request and validate 1536 when true.")


class ProviderSpec(_DeployRecord):
    """One provider: a anthropic wire, its base URL, its API key's reference and its models.

    `server` (02.57): what serves the wire, `gateway` (anthropic, the default) or a local server, `ollama`
    or `vllm`. A local server's models are the `local` provider type (`gateway/provider_types.py`).
    On `ollama` the model's `window` is not sent: Ollama's OpenAI-compatible endpoint takes no context setting from a
    request, so the window is what Ollama must be set up to give the model (`gateway/ollama_context.py`; `validate`'s
    `ollama-window` warning says so)."""

    wire: Literal["anthropic", "openai", "gemini"]
    # No `user:password@` and no query string: a credential in the URL is a secret held outside a
    # `SecretRef` (a `?key=` and a `@` are the two ways one gets there).
    base_url: Annotated[str, StringConstraints(pattern=r"^https?://[^\s/@?#]+(/[^\s?#]*)?$")]
    api_key: SecretRef
    models: Annotated[dict[_Name, DeployModelSpec], Field(min_length=1), _READ_ONLY, _AS_DICT]
    unbilled_errors_source: Annotated[str, StringConstraints(min_length=1)] | None = None
    server: Server = "gateway"


class StateSpec(_DeployRecord):
    """The database: bootstrap's (02.40), read here only so the file validates as a whole."""

    postgres_dsn: SecretRef


class DeployBudgetSpec(_DeployRecord):
    """The deployment's budget settings: the principal's day allowance, off when unset, and the cap of one
    self-test of a built agent (it goes on the client's build card; unset means the host default, USD 1.00).

    `principal_day` is also the cap of the `trial` plan, the default plan: every account the plans file
    (`deploy/<env>.plans.yaml`) does not put on `paid` has it."""

    principal_day: Cost | None = None
    self_test_cap: Cost | None = None


def _refuse_later(keys: tuple[str, ...], prefix: str = "") -> Any:
    """A before-validator that refuses each of `keys` present with "<prefix><key>: not in stage 2"."""

    def refuse(cls: type[BaseModel], data: Any) -> Any:
        if isinstance(data, dict):
            later = [key for key in keys if key in data]
            if later:
                raise ValueError("; ".join(f"{prefix}{key}: not in stage 2" for key in later))
        return data

    return model_validator(mode="before")(classmethod(refuse))  # type: ignore[arg-type]


# An id a token names (an account or a user): a string with a character that is not a space, as contracts'
# `_Name`; `principal_for` refuses a blank one too, and `validate` refuses the account `*` (rule `token-account`).
_Id = Annotated[str, StringConstraints(pattern=r"\S")]


class TokenSpec(_DeployRecord):
    """One bearer token of the host's v1 token table (runtime-hosts.md section 5 row 02.42): the token's
    reference, and the principal it maps to (`policy.tenancy.principal_for`: `account` is the `tenant_id`, `user`
    the `subject_id`, P-DP1; `scopes` the host's grant, narrowed by the spec's roles named in `roles`)."""

    token: SecretRef
    account: _Id
    user: _Id
    scopes: tuple[_Id, ...] = ()
    roles: tuple[_Id, ...] = ()
    kind: PrincipalKind = PrincipalKind.USER
    client_staff: bool = False


# `public_origin` of the Google sign-in: the origin alone. https, or http only for a loopback host
# (a developer's machine); no userinfo, path, query or fragment, so `public_origin + CALLBACK_PATH` is the one address
# Google was told.
_HTTPS_ORIGIN = re.compile(r"https://[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?(?::([0-9]{1,5}))?")
_LOOPBACK_ORIGIN = re.compile(r"http://(?:127\.0\.0\.1|localhost)(?::([0-9]{1,5}))?")


def _plain_origin(value: str) -> str:
    for pattern in (_HTTPS_ORIGIN, _LOOPBACK_ORIGIN):
        found = pattern.fullmatch(value)
        if found is not None:
            if found.group(1) is not None and not 0 < int(found.group(1)) < 65536:
                break
            return value
    raise ValueError(
        "must be https://host[:port] (http:// only for 127.0.0.1 or localhost), with no path, query or fragment")


def _plain_email(value: str) -> str:
    # ASCII only, checked BEFORE the lowercasing: `str.lower` maps non-ASCII letters to ASCII ones (the Kelvin sign U+212A
    # becomes `k`), so a lookalike would match an invited address (review of the merged batch, finding 6).
    if not value.isascii():
        raise ValueError("must be an ASCII email address")
    cleaned = value.strip().lower()
    local, at, domain = cleaned.partition("@")
    if not at or "@" in domain or not local or not domain or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in cleaned):
        raise ValueError("must be an email address with exactly one @")
    return cleaned


def plain_email(value: str) -> str:
    """An email address as `identity.google.allow` keeps it: ASCII only, stripped and lowercase, exactly one `@`. The admin
    panel's invite uses the same rule (`hosts/admin_people.py`), so a panel person and a file person are compared alike.
    `ValueError` for anything else."""
    return _plain_email(value)


class GoogleAllowSpec(_DeployRecord):
    """One person who may sign in with Google: a token entry's identity fields, and the verified Google
    `email` (kept in lowercase) that stands for the token. `principal_for` builds the `Principal` from them as it does
    from a token's."""

    email: Annotated[str, AfterValidator(_plain_email)]
    account: _Id
    user: _Id
    scopes: tuple[_Id, ...] = ()
    roles: tuple[_Id, ...] = ()
    kind: PrincipalKind = PrincipalKind.USER
    client_staff: bool = False
    # This person, on `/api/admin/*` only, acts as the deployment's operator principal (`hosts/auth.py`
    # `operator_identity_of`); everywhere else they keep the principal above.
    admin: bool = Field(default=False, strict=True)

    @field_validator("kind")
    @classmethod
    def _a_person_is_a_user(cls, kind: PrincipalKind) -> PrincipalKind:
        # A person who signs in with Google is a `user`. A `service` or `trigger` principal is a machine's, and the token
        # table is the way to give one (review of the merged batch, finding 3).
        if kind is not PrincipalKind.USER:
            raise ValueError("a person who signs in with Google is a user: give a machine's principal a token")
        return kind


# The top-level domains no one can register (RFC 2606 and RFC 6761): no Google account can have a verified address at one, so a QA
# address there can never stand for a real person who signs in with Google.
QA_DOMAINS = ("test", "example", "invalid", "localhost")


def _qa_email(value: str) -> str:
    cleaned = _plain_email(value)
    if cleaned.rpartition("@")[2].rpartition(".")[2] not in QA_DOMAINS:
        raise ValueError("must be an address at a reserved top-level domain (.test, .example, .invalid or .localhost), "
                         "which no Google account can have")
    return cleaned


class QaPersonSpec(_DeployRecord):
    """`identity.google.qa_people`: one address the operator's automated checks sign in as, with `token` (a vault reference) in
    place of Google's answer (`hosts/google_signin.py`, `POST /api/auth/qa`). It names no account, user, role or scope: the
    person is admitted, and gets a role, exactly as a person who signs in with Google (the allow list, a team invitation, open
    sign-up). The address is at a reserved top-level domain, so it can never be a real Google person's."""

    email: Annotated[str, AfterValidator(_qa_email)]
    token: SecretRef


class InviteGrantSpec(_DeployRecord):
    """`identity.google.invite_grant`: the grant every person the admin invites from the panel gets. Each such
    person has an account of their own (`hosts/identity_registry.py` `invite_account`), so the grant is the same but the
    tenancy is not shared. The `operator` scope and role are refused here: the panel's `admin` flag is the only way to
    act as the operator, and only on `/api/admin/*`."""

    scopes: tuple[_Id, ...] = ()
    roles: tuple[_Id, ...] = ()
    client_staff: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def _no_operator(self):
        if "operator" in self.scopes or "operator" in self.roles:
            raise ValueError("an invited person is never granted `operator`: the panel's admin flag is the way to that")
        return self


class GoogleSpec(_DeployRecord):
    """`identity.google`: "Continue with Google", invite-only (the module docstring). `invite_grant`
    switches on inviting people from the admin panel; absent, the panel cannot invite."""

    client_id: SecretRef
    client_secret: SecretRef
    public_origin: Annotated[str, AfterValidator(_plain_origin)]
    allow: tuple[GoogleAllowSpec, ...] = ()
    invite_grant: InviteGrantSpec | None = None
    # Automated checks of team roles by the operator; leave it out of a deployment that does not need it
    qa_people: tuple[QaPersonSpec, ...] = ()

    @model_validator(mode="after")
    def _one_entry_per_qa_address(self):
        seen: dict[str, int] = {}
        for index, entry in enumerate(self.qa_people):
            if entry.email in seen:
                raise ValueError(f"qa_people[{index}]: names the same email as qa_people[{seen[entry.email]}]")
            seen[entry.email] = index
        return self


def _grant(entry: TokenSpec | GoogleAllowSpec) -> tuple[Any, ...]:
    return (frozenset(entry.scopes), frozenset(entry.roles), entry.kind, entry.client_staff)


class IdentitySpec(_DeployRecord):
    """Who may call the host: `tokens`, the v1 token table, and `google`, Studio's invite-only Google sign-in
   . The design's `oidc_issuer` and `audience` are refused with "not in stage 2" (the identity provider is
    open, design section 16)."""

    tokens: tuple[TokenSpec, ...] = ()
    google: GoogleSpec | None = None

    _no_later_keys = _refuse_later(LATER_IDENTITY_KEYS, "identity.")

    @model_validator(mode="after")
    def _google_allow_is_consistent(self):
        if self.google is None:
            return self
        seen: dict[str, int] = {}
        grants: dict[tuple[str, str], tuple[tuple[Any, ...], str]] = {
            (token.account, token.user): (_grant(token), f"identity.tokens[{token.account}/{token.user}]")
            for token in self.tokens}
        for index, entry in enumerate(self.google.allow):
            where = f"identity.google.allow[{index}] ({entry.account}/{entry.user})"
            if entry.account == "*":
                raise ValueError(f"{where}: the account '*' is reserved for the client-wide rows")
            if entry.email in seen:
                raise ValueError(f"{where}: names the same email as identity.google.allow[{seen[entry.email]}]")
            seen[entry.email] = index
            earlier = grants.setdefault((entry.account, entry.user), (_grant(entry), where))
            if earlier[0] != _grant(entry):
                raise ValueError(
                    f"{where}: names the same account and user as {earlier[1]} with another grant (scopes, roles, "
                    "kind or client_staff): give one person one grant, or another user id")
        return self


class HttpRetrievalIndexSpec(_DeployRecord):
    """04.33: one logical index's declared destination; never a raw credential."""

    scheme: Literal["https", "http"]
    host: Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?(?::[0-9]{1,5})?$")]
    credential: SecretRef
    # Existing Hosted timeout (agentogami/config.py:RAG_REQUEST_TIMEOUT_S).
    timeout_s: float = Field(default=30.0, gt=0, allow_inf_nan=False)


class RetrievalDeploySpec(_DeployRecord):
    """The existing BuildContext.binding slice for retrieval (spec 04.33)."""

    indexes: Annotated[dict[_ProviderName, HttpRetrievalIndexSpec], _READ_ONLY, _AS_DICT]


class WebDeploySpec(_DeployRecord):
    """04.49 trusted web limits and secret references; never model-selected origins."""

    api_key: SecretRef = Field(default_factory=lambda: SecretRef(secret="WATERCRAWL_API_KEY"))
    base_url: SecretRef = Field(default_factory=lambda: SecretRef(secret="WATERCRAWL_BASE_URL"))
    timeout_s: float = Field(default=30.0, gt=0, allow_inf_nan=False)  # existing ToolSpec default
    max_response_bytes: int = Field(default=1_048_576, gt=0, strict=True)  # NET-NEW: bound raw page/SSE memory
    max_redirects: int = Field(default=5, ge=0, strict=True)  # NET-NEW: bounded public redirect chain


class CredentialKeysSpec(_DeployRecord):
    """04.86: optional external sealing key references, never credential values."""
    active_key_id: _ProviderName
    keys: Annotated[dict[_ProviderName, SecretRef], _READ_ONLY, _AS_DICT]

    @model_validator(mode="after")
    def active_declared(self):
        if self.active_key_id not in self.keys:
            raise ValueError("active sealing key must be declared")
        return self


class DelegationDeploySpec(_DeployRecord):
    """04.63 trusted deployment ceiling, design10.4; v1 disabled default0."""
    max_depth: int = Field(default=0, ge=0, strict=True)


class DeploySpec(_DeployRecord):
    """`deploy/<env>.yaml` (see the module docstring)."""

    environment: Literal["dev", "test", "prod"]
    credentials: CredentialKeysSpec | None = None
    # Operator-owned transport classification. Empty means only the
    # existing authenticated API/CLI, never an undeclared external transport.
    channels: tuple[Literal["authenticated_api", "cli", "public_widget", "anonymous_api", "customer"], ...] = ()
    state: StateSpec
    providers: Annotated[dict[_ProviderName, ProviderSpec], Field(min_length=1), _READ_ONLY, _AS_DICT]
    budget: DeployBudgetSpec = Field(default_factory=DeployBudgetSpec)
    # One TTL for every marker of the deployment; `5m` by default, as reference's `prompt_cache_ttl`
    # and Hermes's `cache_ttl`
    # (hermes-agent@0a374d167 agent/prompt_caching.py:apply_anthropic_cache_control L296-297).
    cache_ttl: CacheTtl = "5m"
    identity: IdentitySpec = Field(default_factory=IdentitySpec)
    mcp: Annotated[dict[_SpecName, McpBindingSpec], _READ_ONLY, _AS_DICT] = Field(
        default_factory=dict, validate_default=True,
    )
    capabilities: Annotated[dict[Literal["retrieval", "web", "delegation"], RetrievalDeploySpec | WebDeploySpec | DelegationDeploySpec], _READ_ONLY, _AS_DICT] = Field(default_factory=dict)
    # The deployment's own roles. `judge` (provider:model, one of `providers`) is the evaluation judge the host
    # pins on a self-test set the designer leaves without one; absent, the agent's `main` role. Never a target's role
    #: it is read from this file and the deployment's own spec only.
    roles: Annotated[dict[Literal["judge"], str], _READ_ONLY, _AS_DICT] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _no_qa_admin_on_production(self):
        # A QA address signs in with the operator's secret, not Google's: on production it never acts as the operator
        google = self.identity.google
        if self.environment == "prod" and google is not None:
            qa = {entry.email for entry in google.qa_people}
            for index, entry in enumerate(google.allow):
                if entry.email not in qa:
                    continue
                if entry.admin:
                    raise ValueError(f"identity.google.allow[{index}]: a qa_people address is never an admin on a production "
                                     "deployment: take admin off, or sign the operator in with Google")
                # Several routes decide by the operator scope or by client staff, not by the admin flag
                power = [name for name, held in (("the operator scope", "operator" in entry.scopes),
                                                 ("the operator role", "operator" in entry.roles),
                                                 ("client_staff", entry.client_staff)) if held]
                if power:
                    raise ValueError(f"identity.google.allow[{index}]: a qa_people address never holds {' or '.join(power)} on a "
                                     "production deployment: take it off, or sign the operator in with Google")
        return self

    @model_validator(mode="after")
    def _roles_name_served_models(self):
        for role, ref in self.roles.items():
            provider, colon, model = ref.partition(":")
            record = self.providers.get(provider)
            if not colon or record is None or model not in record.models:
                raise ValueError(f"roles.{role}: provider:model must name a model of this file's providers")
        return self

    @field_validator("capabilities", mode="before")
    @classmethod
    def _typed_capability_bindings(cls, bindings):
        # Empty web/delegation records both have defaults. Select by the trusted
        # binding key before the union can accept the other record's defaults.
        expected = {"retrieval": RetrievalDeploySpec, "web": WebDeploySpec, "delegation": DelegationDeploySpec}
        if isinstance(bindings, Mapping):
            return {key: expected[key].model_validate(value) if key in expected else value
                    for key, value in bindings.items()}
        return bindings

    @field_validator("capabilities")
    @classmethod
    def _matching_capability_binding(cls, bindings):
        expected = {"retrieval": RetrievalDeploySpec, "web": WebDeploySpec, "delegation": DelegationDeploySpec}
        if any(not isinstance(binding, expected[name]) for name, binding in bindings.items()):
            raise ValueError("capability deployment binding has an incompatible shape")
        return bindings

    @field_validator("mcp", mode="before")
    @classmethod
    def _no_leaking_mcp_keys(cls, data: Any) -> Any:
        # Reuse AgentSpec's key guard before nested validation can put a pasted
        # credential into an error location; hide_input_in_errors omits values only.
        if _has_credential_binding_key(data):
            raise ValueError("MCP binding keys: <redacted key>: credentials belong in deployment secret references")
        if found := _key_leaks(data):
            raise ValueError("MCP binding keys: " + "; ".join(found))
        return data

    _no_later_sections = _refuse_later(LATER_SECTIONS)


def period_allowances(spec: AgentSpec, deploy: DeploySpec) -> PeriodAllowances:
    """The day allowances of the budget's period scopes (02.61 `PeriodAllowances`): the deployment's
    from the spec's `budget.per_deployment_day`, in micro-units, and the principal's from the deploy
    file's `budget.principal_day`; `None` turns a scope off. Raises `SpecRejected` when they are in two
    currencies. The paid plan's accounts are added by the host (`hosts/plans.py`)."""
    deployment_day = spec.budget.per_deployment_day_micro
    try:
        return PeriodAllowances(
            deployment_day=(
                None if deployment_day is None else Cost(amount=deployment_day, currency=spec.budget.currency or "")
            ),
            principal_day=deploy.budget.principal_day,
        )
    except ValueError as error:
        raise SpecRejected({"refusals": [f"budget: {error}"]}) from None
