"""D5 (05.39 ladder): the production host's WooCommerce binding (04.87 capability, `hosts/woocommerce.py` host).

Explicit trusted-host wiring, never automatic, built the way `knowledge_wiring.py` builds the knowledge host. The
capability is inert until a host binds one shop (`WooCommerceDescriptor.build` refuses without it), and until now only the
tests did: `_woocommerce` reached `open_kernel` from a test, so a deployed host could not compose a spec that selects
`woocommerce` and a designed agent's build stalled.

The binding is the deployment's own file, `deploy/<env>.woocommerce.yaml`, beside the delivery file. It holds references
and the shop's address, never a value:

    shop: https://shop.example.com        # the exact shop (https, a host and an optional path; no port, user or query)
    account: t1                           # the account and the user whose sealed credentials these are (they are in the
    user: u1                              # deploy file's identity table and hold `credentials.write`)
    key: woo-key                          # the sealed credential refs (names) of the shop's REST key pair
    secret: woo-secret
    timeout_s: 15                         # optional bounds, as the probe takes them
    max_response_bytes: 1048576
    customer_facing: true                 # false for a staff-only agent (it then gets `list_customers`)

The values live in the sealed credential store (04.86): the client enters them on the credential cards, or a helper does
through a link (05.56). The host reads them only inside the guarded HTTP custody (`hosts/credential_http.py`): the policy
lock, the owner row lock, the exact pinned revisions, the fixed endpoint and the guarded egress client
(`adapters/http/web.create_web_client`, which refuses private addresses). The probe pins each credential's REVISION as it
is when the host starts (an absent credential is revision 0, which is what its first save creates), so a rotation takes
effect at the next start, as a token table does.

A bad file stops the DESIGNER from starting: the designer's kernel builds the host whenever the file exists (it composes any agent
the client may design, and cannot know in advance that none will select woocommerce), so a file naming an identity the deploy file
does not have, or a credential another person owns, refuses the whole start with that one line, even if no WooCommerce agent is
ever designed. The shop is one per deployment: its owner serves every agent designed there. Fix or remove the file.

Which kernels get the host: one whose spec selects `woocommerce`, and the designer's kernel (it composes the agents it
designs, and a designed agent selects capabilities the designer itself does not). A spec that selects `woocommerce` with no
file is refused at start, in words; a designed spec for a deployment with no file is refused at its build, also in words.
"""
from __future__ import annotations

from types import SimpleNamespace
from typing import Annotated, Any
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError, field_validator

from agentogami.contracts import NotFound, SecretRef
from agentogami.hosts import credential_rows
from agentogami.hosts.settings import SettingsError
from agentogami.kernel.policy import scope_of

__all__ = ["WooCommerceFile", "WooCommerceRefused", "build_woocommerce_host", "load_woocommerce", "shop_credential_refs",
           "shop_host", "woocommerce_file", "woocommerce_problems"]

_REF = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")]


class WooCommerceRefused(SettingsError):
    """The deployment's WooCommerce file cannot be used (one line: the key, never a value)."""

    def __init__(self, where: str, why: str) -> None:
        super().__init__(where, why)


class WooCommerceFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    shop: Annotated[str, StringConstraints(min_length=9, max_length=253)]
    account: Annotated[str, StringConstraints(pattern=r"\S", max_length=128)]
    user: Annotated[str, StringConstraints(pattern=r"\S", max_length=128)]
    key: _REF
    secret: _REF
    timeout_s: float = Field(default=15.0, gt=0, le=60, allow_inf_nan=False)
    max_response_bytes: int = Field(default=1_048_576, strict=True, ge=1024, le=4_194_304)
    customer_facing: bool = Field(default=True, strict=True)

    @field_validator("account")
    @classmethod
    def _account(cls, value: str) -> str:
        if value == "*":
            raise ValueError("the account '*' is the client-wide tenant")
        return value

    @field_validator("shop")
    @classmethod
    def _shop(cls, value: str) -> str:
        parts = urlsplit(value)
        try:
            port = parts.port
        except ValueError:
            port = -1
        path = parts.path
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None or parts.password is not None
                or port is not None or parts.query or parts.fragment or "%" in path or path.endswith("/") and path != "/"
                or any(part in {".", ".."} for part in path.split("/"))):
            raise ValueError("must be the shop's https address: a host and an optional path, with no port, user, query or fragment")
        return value

    @field_validator("secret")
    @classmethod
    def _two_refs(cls, value: str, info) -> str:
        if value == info.data.get("key"):
            raise ValueError("the key and the secret are two credentials")
        return value

    @property
    def host(self) -> str:
        return urlsplit(self.shop).hostname or ""

    @property
    def path(self) -> str:
        return urlsplit(self.shop).path.rstrip("/")


def woocommerce_file(root, env: str):
    return root / "deploy" / f"{env}.woocommerce.yaml"


def load_woocommerce(client: Any) -> WooCommerceFile | None:
    """The client's WooCommerce file, or `None` when it has none (or no root, a test's stand-in kernel)."""
    if client.root is None:
        return None
    path = woocommerce_file(client.root, client.env)
    if not path.is_file():
        return None
    where = f"deploy/{client.env}.woocommerce.yaml"
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise WooCommerceRefused(where, "is not readable YAML") from None
    if not isinstance(raw, dict):
        raise WooCommerceRefused(where, "must be a mapping")
    try:
        return WooCommerceFile.model_validate(raw)
    except ValidationError as refused:
        first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
        place = ".".join(str(part) for part in first["loc"]) or "(file)"
        raise WooCommerceRefused(f"{where}:{place}", f"is refused: {first['msg']}") from None


def shop_credential_refs(client: Any, actor: Any) -> tuple[str, str] | None:
    """The (key ref, secret ref) of this deployment's WooCommerce connector for `actor`, or None. The refs are the sealed
    credentials of ONE person, the file's account and user (the owner the probe is registered for); for anyone else the same
    names would be refs of their own that no probe reads, so the designer offers them nothing (P66). Also None when the
    deployment has no shop; a file that does not load is the start-up refusal's business, not the designer's."""
    try:
        config = None if client is None else load_woocommerce(client)
    except WooCommerceRefused:
        return None
    if config is None or (getattr(actor, "tenant_id", None), getattr(actor, "subject_id", None)) != (config.account, config.user):
        return None
    return config.key, config.secret


def shop_host(client: Any, actor: Any) -> str | None:
    """P109: the host of this deployment's shop (shop.example.com) for `actor`, from the same file and for the same person as
    `shop_credential_refs`; None when that function gives them no connector."""
    if shop_credential_refs(client, actor) is None:
        return None
    return load_woocommerce(client).host or None


def woocommerce_problems(spec: Any, config: WooCommerceFile | None, env: str) -> list[str]:
    """Why a spec that selects `woocommerce` cannot be served here (empty when it can)."""
    if "woocommerce" in spec.capabilities and config is None:
        return [f"the spec selects woocommerce, but deploy/{env}.woocommerce.yaml (the shop's address and the references of "
                "its REST key pair) is missing"]
    return []


async def build_woocommerce_host(host: Any, client: Any, config: WooCommerceFile, *, authority: Any, clock: Any):
    """The `WooCommerceHost` for `config`, with its owner-scoped probe registered with a credential service of its own.
    Raises `WooCommerceRefused` when the file's account and user are not in the deployment's identity table."""
    from agentogami.hosts.credentials import CredentialService
    from agentogami.hosts.woocommerce import WooCommerceHost, WooCommerceProbe
    where = f"deploy/{client.env}.woocommerce.yaml"
    current = await authority.current(host.settings.client_id, config.account, config.user)
    if current is None:
        raise WooCommerceRefused(f"{where}:account", "and user are not in the deploy file's identity table")
    owner = current.principal
    async with host.units(scope_of(owner)) as uow:
        for name in (config.key, config.secret):
            try:
                await credential_rows.owned(uow, name, owner)
            except NotFound:
                raise WooCommerceRefused(f"{where}:key", "names a credential another person owns") from None
    # P82: the pair's revisions are NOT read here. The probe pins them when a test or a shop call begins, so a card entered or
    # rotated after the app started needs no restart (the placeholder revision 0 is never used for a check).
    probe = WooCommerceProbe(client_id=owner.client_id, tenant_id=owner.tenant_id, subject_id=owner.subject_id,
        key=SecretRef(secret=config.key), secret=SecretRef(secret=config.secret), versions=(0, 0),
        host=config.host, shop_path=config.path, timeout_s=config.timeout_s, max_response_bytes=config.max_response_bytes)
    service = CredentialService(SimpleNamespace(host=host, client=client, clock=clock), authority, _http_probes=(probe,))
    return WooCommerceHost(service, owner, probe, customer_facing=config.customer_facing)
