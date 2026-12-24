"""04.86: strict authenticated write-only management, metadata-only reads."""
from typing import Annotated, Literal
from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from starlette.exceptions import HTTPException

from agentogami.contracts import GuardViolation, Principal, SecretUnavailable
from agentogami.hosts.credentials import (CredentialService, DestinationMoved, HelperEntered, KindClosed, LoginNeeded,
                                          PastedRef, ReservedRef)


class PutCredential(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    # None: a database card that changes the schema alone keeps the stored login (`CredentialService._kept_value`)
    value: str | None = Field(default=None, strict=True, min_length=1, repr=False)
    kind: Literal["postgresql", "mysql", "http", "ssh", "smtp"]
    expected_revision: int | None = Field(ge=0, strict=True)
    destination: dict | None = None

    @field_validator("value")
    @classmethod
    def text_value(cls, value):
        if value is None:
            return value
        if not value.strip():
            raise ValueError("credential must be nonblank")
        value.encode("utf-8")
        return value

    @model_validator(mode="after")
    def fixed_destination(self):
        check_destination(self.kind, self.destination)
        if self.value is None and (self.kind not in ("postgresql", "mysql") or self.expected_revision is None):
            raise ValueError("only a stored database login can be kept")
        return self


class UsePasted(BaseModel):
    """The owner's click on a pasted key's card, "use it for <connection>": the connection's key reference, and its
    revision as the card read it (None: no value stored yet), as a typed card sends it."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    ref: str = Field(strict=True, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
    expected_revision: int | None = Field(ge=0, strict=True)


class SetDedicated(BaseModel):
    """The owner's word on the credential card, "this database belongs only to this client". Nonsecret and its own
    call, so a credential a developer entered through a helper link (05.56) can be marked without entering it again."""
    model_config = ConfigDict(extra="forbid", frozen=True)
    dedicated: bool = Field(strict=True)
    expected_revision: int = Field(ge=0, strict=True)
    expected_mark: int = Field(ge=0, strict=True)   # `dedicated_mark` as the owner saw it: a stale request changes nothing


# The engines' own identifier limits (PostgreSQL NAMEDATALEN 64 less one, MySQL 64
# characters); a longer database or schema name is refused when the client types it, not first at a dial
DATABASE_NAME_LIMITS = {"postgresql": 63, "mysql": 64}


class AddressNotPublic(ValueError):
    """A database address the platform never dials, refused when the client types it (`database_address_not_public`)."""


# Whether this process dials a database on loopback. Production never does: every database driver it builds refuses a
# loopback address at the dial, so this only decides whether a card may STORE such an address. Only the offline tests set it
# (their test database is on loopback; they dial it with `PostgresDriver(dev=True)`): `tests/conftest.py`, `tests_e2e/conftest.py`.
# It is an environment variable read at the call, not a module constant, so the tests can set it before every test without
# importing anything: loading a module of `agentogami.hosts` there left that package in the import cache of tests that snapshot it
# (pytester), and `from agentogami.hosts import client` then gave a different module than `importlib.import_module` did.
OFFLINE_TESTS_LOOPBACK_VAR = "AGENTOGAMI_OFFLINE_TESTS_DIAL_LOOPBACK"

def _not_public(host):
    """Whether the dial check refuses `host`: a blocked name or a non-public IP literal (`web.literal_not_public`), loopback included
    unless the offline tests dial it (`OFFLINE_TESTS_LOOPBACK_VAR`)."""
    import ipaddress
    import os
    from agentogami.adapters.http.web import literal_not_public
    if os.environ.get(OFFLINE_TESTS_LOOPBACK_VAR) == "1":
        try:
            if ipaddress.ip_address(host).is_loopback:
                return False
        except ValueError:
            pass
    return literal_not_public(host)


def check_destination(kind, destination):
    """The typed, nonsecret destination a credential of `kind` may carry (and nothing else). Raises ValueError. The
    helper link (05.56) validates its fixed card description with this same rule."""
    from agentogami.adapters.sql import SqlDestination, SqlSshRoute
    if kind in {"postgresql", "mysql"}:
        required = {"host", "port", "database", "schema", "driver"}
        if destination is None or set(destination) not in (required, required | {"ssh"}):
            raise ValueError("database requires a fixed typed destination")
        fields = dict(destination)
        if "ssh" in fields:
            SqlSshRoute.from_metadata(fields.pop("ssh"))
        checked = SqlDestination(**fields)
        if checked.driver != kind:
            raise ValueError("database driver must match credential kind")
        if max(len(checked.database), len(checked.schema)) > DATABASE_NAME_LIMITS[kind]:
            raise ValueError("database and schema names are longer than the engine allows")
        if "ssh" not in destination and _not_public(checked.host):   # through a bastion the database sits behind it
            raise AddressNotPublic("database address is not public")
    elif kind == "smtp":
        check_smtp_destination(destination)
    elif kind == "http" and destination is not None:
        # A connector's or an MCP server's key: the origin its card showed (`scheme://host:port`, already normalised);
        # A custom tool's key: that tool's module and the hosts it declares, as its card showed them
        from agentogami.connector_recipes import origin_of
        if set(destination) == {"origin"}:
            if not isinstance(destination["origin"], str) or origin_of(destination["origin"]) != destination["origin"]:
                raise ValueError("an API key's destination is one normalised origin")
        elif set(destination) == {"tool", "hosts"}:
            import re
            hosts = destination["hosts"]
            if (not isinstance(destination["tool"], str) or not re.fullmatch(r"agentogami_tool_[0-9a-f]{64}", destination["tool"])
                    or not isinstance(hosts, list) or not 1 <= len(hosts) <= 20
                    or not all(isinstance(host, str) and 0 < len(host) <= 253 for host in hosts)):
                raise ValueError("a custom tool's key names its tool and the hosts it declares")
        else:
            raise ValueError("an API key's destination is an origin or a custom tool")
    elif destination is not None:
        raise ValueError("destination is unsupported for this credential kind")


SMTP_FIELDS = frozenset({"host", "port", "security", "sender", "username", "allowed_recipients"})


def check_smtp_destination(destination):
    """A mail account card's typed, nonsecret destination, entered by the client: the server (one host name, a port,
    `starttls` or `tls`), the sender address, the login (optional, the sender by default) and the client's own list of
    recipients for this account (addresses or `@domain`; at least one). Raises ValueError (never echoing a value)."""
    from agentogami.adapters.smtp import SmtpAccount
    from agentogami.capabilities.email.adapter import EmailRefused, address_of, rule_of
    from agentogami.capabilities.email.descriptor import MAX_RECIPIENT_RULES
    if (not isinstance(destination, dict) or not SMTP_FIELDS - {"username"} <= set(destination)
            or not set(destination) <= SMTP_FIELDS):
        raise ValueError("a mail account needs its server, port, security, sender and allowed recipients")
    rules = destination["allowed_recipients"]
    try:
        sender = address_of(destination["sender"])
        username = destination.get("username")
        if username is not None and not isinstance(username, str):
            raise ValueError
        SmtpAccount(host=destination["host"], port=destination["port"], security=destination["security"], sender=sender,
                    username=username or sender)
        if (not isinstance(rules, list) or not 1 <= len(rules) <= MAX_RECIPIENT_RULES
                or len({rule_of(rule) for rule in rules}) != len(rules)):
            raise ValueError
    except (EmailRefused, ValueError, TypeError):
        raise ValueError("the mail account's destination is refused: a host name, a port, starttls or tls, one sender "
                         "address and a list of allowed recipients") from None


def admit_test(service: CredentialService, principal: Principal) -> None:
    """Counts one call that dials a person's own system and costs no model money (`/test`, `/metadata`), or refuses it before
    anything is sent. The Brain's own test needs no cap: its turn is paid from the person's day budget."""
    person = "\0".join((principal.client_id, principal.tenant_id, principal.subject_id))
    if not service.test_limit.allow(person):
        raise HTTPException(429, "Too many connection tests in a short time. Wait a minute, then try again.",
                            headers={"Retry-After": str(service.test_limit.retry_after(person))})


def credential_router(authority, service: CredentialService):
    from agentogami.hosts.api import _json_body, bearer
    actor = Annotated[Principal, Depends(bearer(authority))]
    ref_type = Annotated[str, Path(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")]
    router = APIRouter(prefix="/api/credentials")

    async def body(request: Request, _actor: actor):
        parsed, private = None, False
        try:
            parsed = PutCredential.model_validate(_json_body(await request.body(), request.headers.get("content-type")))
        except ValidationError as error:
            # A fixed code the card words for the client; nothing of the body goes back
            private = any(isinstance((found.get("ctx") or {}).get("error"), AddressNotPublic) for found in error.errors())
        except ValueError:
            pass
        # Outside except: no raw validation input/context remains attached.
        if private:
            raise HTTPException(422, "database_address_not_public")
        if parsed is None:
            raise HTTPException(422, "invalid credential body")
        return parsed

    @router.get("")
    async def listing(principal: actor):
        return JSONResponse({"credentials": await service.list(principal)})

    @router.get("/pasted")
    async def pasted(principal: actor):
        """The keys the person pasted into a chat that wait for their Use or Delete click (metadata only)."""
        return JSONResponse({"pasted": await service.pasted(principal)}, headers={"Cache-Control": "no-store"})

    @router.post("/{ref}/use", status_code=204)
    async def use_pasted(ref: ref_type, principal: actor, payload: UsePasted):
        try:
            await service.use_pasted(principal, ref, payload.ref, payload.expected_revision)
        except ReservedRef:
            raise HTTPException(422, "this reference cannot hold a pasted key") from None
        except DestinationMoved:
            raise HTTPException(409, "the connector's address changed; read the card again") from None
        except GuardViolation:
            raise HTTPException(409, "credential revision changed") from None
        return Response(status_code=204)

    @router.delete("/{ref}", status_code=204)
    async def delete_pasted(ref: ref_type, principal: actor):
        try:
            await service.delete_pasted(principal, ref)
        except GuardViolation:
            raise HTTPException(409, "credential revision changed") from None
        return Response(status_code=204)

    @router.put("/{ref}")
    async def put(ref: ref_type, principal: actor, payload: Annotated[PutCredential, Depends(body)]):
        if (payload.destination is not None and "ssh" in payload.destination
                and payload.destination["ssh"]["credential"] == ref):
            raise HTTPException(422, "invalid credential body")
        unavailable = False
        try:
            await service.put(principal, ref, payload)
        except SecretUnavailable:
            unavailable = True
        except KindClosed:
            raise HTTPException(403, "this account cannot connect a mail account or an SSH host") from None
        except LoginNeeded:
            raise HTTPException(422, "credential_login_needed") from None
        except PastedRef:
            raise HTTPException(422, "this reference holds a pasted key") from None
        except ReservedRef:
            raise HTTPException(422, "this reference is a sign-in") from None
        except DestinationMoved:
            raise HTTPException(409, "the connector's address changed; read the card again") from None
        except GuardViolation:
            raise HTTPException(409, "credential revision changed") from None
        if unavailable:
            raise HTTPException(503, "credential key unavailable")
        return Response(status_code=204)

    @router.post("/{ref}/dedicated", status_code=204)
    async def dedicated(ref: ref_type, principal: actor, payload: SetDedicated):
        try:
            await service.set_dedicated(principal, ref, payload.dedicated, expected_revision=payload.expected_revision,
                                        expected_mark=payload.expected_mark)
        except HelperEntered:
            raise HTTPException(403, "a helper entered this login; enter it yourself to mark it") from None
        except GuardViolation:
            raise HTTPException(409, "credential revision changed") from None
        return Response(status_code=204)

    @router.post("/{ref}/test")
    async def probe(ref: ref_type, principal: actor, request: Request,
                    expected_revision: Annotated[int | None, Query(ge=0)] = None,
                    free_sql: Annotated[bool, Query()] = False):
        if await request.body():
            raise HTTPException(422, "credential test takes no body")
        admit_test(service, principal)
        options = {} if expected_revision is None else {"expected_revision": expected_revision}
        if free_sql:   # Go live tests a login a free-SQL access reads with the stricter grant check
            options["free_sql"] = True
        return JSONResponse(await service.probe(principal, ref, **options))
    return router
