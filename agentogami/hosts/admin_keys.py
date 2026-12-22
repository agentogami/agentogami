"""The Operator area's provider keys (Studio's Models and keys page): the keys this server uses, and a safe replacement of one
from the page, with no restart and no new deploy.

Mounted on the admin router (`admin_routes.py`) only when the Studio product layer is on, behind the same two dependencies as
every admin route: a caller who is not an operator, and an operator of any other account, gets the admin area's 404 and
nothing is written. A team builder never reaches `/api/admin/*` (`hosts/team_roles.py` lists these routes as owner-only).

- `GET /api/admin/keys`: one row per secret reference the deploy file's providers name (`providers.*.api_key`): the
  providers and the roles that use it (`first_for`: the roles whose own model, not a fallback, uses it), the address it is sent to (the origin those providers share), where the key in use
  comes from (`set_here`: this page; `server`: the server's environment; `missing`: neither gives a usable value, the
  self-hosting compose file's placeholders included), the last four characters of a key set here, who set it and when, the
  previous key's last four characters, the last day the providers were used, and, when this server serves live agents, how
  many there are (they read the server's key file, not this page: the page says so). Then the counts of accounts with a key
  of their own (no names, no values), `first_run` (a key that a chat role's own model needs is missing) and the newest
  changes (`operator_audit`), a refused key change and a check of a key included.
- `PUT /api/admin/keys/{ref}` `{"key", "skip_check"}`: the free key check first (`kernel/gateway/probe.py`, the provider's
  model list, never a model request), at the deploy file's address only. A key the provider refuses (401, 403) is never
  saved (422 `key_refused`): no fallback saves a run from a bad key. Any other unclear outcome (no model list, no answer) is
  409 `unchecked` with the steps, unless `skip_check`. Either refusal, and an operator's new key refused by the write rule below
  (`person_required`), is listed (`key_refused`, with the outcome, nothing of the
  key). Then the key is sealed (`ProviderKeys.replace`, which keeps the key it replaces as the previous one) and the change is
  recorded, in one unit of work.
- `POST /api/admin/keys/{ref}/restore`: the previous key is the key again (404 `no_previous` when there is none).
- `DELETE /api/admin/keys/{ref}`: the key set here goes, so the server's key applies again; 409 `last_key` when the server
  has no usable key for a reference a role uses.
- `POST /api/admin/keys/{ref}/test` `{"live"}`: the check with the key in use, at the deploy file's address; with `live`, one
  short answer from the first role model that uses the reference (a fraction of a cent, logged before it is sent). The check is
  listed (`key_tested`, with its outcome).

The gateway resolves a provider's key before every attempt (`ChainedSecrets` puts this store before the environment, and
`KeyedModel.refresh` builds the SDK client again when the key changed), so the next model attempt uses a key saved here.
Agents already live run in their own containers with the server's key file: this page does not change their keys.

**Who may write.** On a host with Google sign-in, an admin signed in with Google, on their own session cookie (with the
deployment's `Origin`, which `google_signin` requires of every cookie write); the operator token reads and checks but gets 403
`person_required`, as on the Brain skills page. On a host without Google sign-in, the operator token writes: it travels in a
header, never sent by another site.

**What never leaves.** A key is in no answer, log line, audit row, event or error: the bodies are bound with
`hide_input_in_errors`, a refusal is a fixed sentence, a check answers each step's outcome and status (never a provider's
body, which can echo the key), and the audit row holds the last four characters at most. The address is always the deploy
file's: a request naming an address is refused before anything is sent, so a session cannot send a stored key elsewhere.
A reference is accepted only when the deploy file's providers name it (so the page cannot set any other secret the host
resolves, a sign-in secret for one), and never with `#` (the store's own suffix).

Errors are JSON `{"detail": "<plain sentence>", "code": "<code>"}` (the People page's shape).
"""
# No `from __future__ import annotations`: FastAPI resolves the `owner` dependency annotation of each route at definition.
import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Annotated, Any, Final
from urllib.parse import urlsplit

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, StrictBool, StringConstraints, ValidationError
from sqlalchemy import func, select

from agentogami.contracts import Principal, Scope, SecretRef, SecretUnavailable

if TYPE_CHECKING:
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.wiring import Kernel

__all__ = ["KeyBody", "TestBody", "env_variable", "key_refs", "keys_missing", "mount_keys", "note_placeholder_keys", "person_refusal",
           "server_keys"]

logger = logging.getLogger(__name__)

STORE_SETTING: Final = "AGENTOGAMI_PROVIDER_KEYS"
# The self-hosting compose file's default provider keys (`local-compose-set-<provider>-api-key`): they let the stack start,
# and they are no key. `has_usable_secret` does not know this shape, so the page counts it as missing here.
COMPOSE_PLACEHOLDER: Final = "local-compose-"
_CHAT_EXCLUDED: Final = frozenset({"embedding"})

# A key goes into an HTTP header: printable ASCII only, 8 to 4,096 characters (`provider_api._AsciiKey`, the same bound).
_AsciiKey = Annotated[str, StringConstraints(strip_whitespace=True, min_length=8, max_length=4096, pattern=r"^[!-~]+$")]


class KeyBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    key: _AsciiKey
    skip_check: StrictBool = False


class TestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    live: StrictBool = False


@dataclass(frozen=True)
class KeyRef:
    """One secret reference of the deploy file's providers, and what uses it."""
    ref: str
    providers: tuple[str, ...]
    roles: tuple[str, ...]
    primary_roles: tuple[str, ...]   # the roles whose own model (not a fallback) uses it
    address: str | None              # the origin every provider naming it shares; None when they differ
    wire: str
    base_url: str
    server: str
    model: str                       # the model a live check asks: the first role model that uses it, else the first listed
    max_output: int


def refusal(status: int, code: str, sentence: str, **more: Any) -> JSONResponse:
    return JSONResponse({"detail": sentence, "code": code, **more}, status_code=status)


def person_refusal(authenticator: Any, request: Request, principal: Principal, sentence: str) -> JSONResponse | None:
    """The operator's write rule (the module docstring, "Who may write"), shared with the model routing page: None when this request
    may write; else 403 `person_required` with `sentence`. With Google sign-in on, only the Google admin on their own session cookie
    (no `Authorization` header); with it off, the operator token, which travels in a header no other site sends."""
    google = getattr(authenticator, "google", None)
    if google is None:
        return None
    if request.headers.get("authorization") or google.authenticate(request, admin=True) != principal:
        return refusal(403, "person_required", sentence)
    return None


def _origin(base_url: str) -> str:
    parts = urlsplit(base_url.strip())
    return f"{parts.scheme}://{parts.netloc}"


def key_refs(kernel: "Kernel") -> dict[str, KeyRef]:
    """Every reference the deploy file's providers name, sorted by name, with the roles of the agent that use it."""
    from agentogami.hosts.operator_routes import effective

    deploy, spec = kernel.client.deploy, effective(kernel.spec)   # the roles as the operator's model route has them
    chains: list[tuple[str, str]] = []   # (role label, provider:model), in the spec's order
    primary: set[tuple[str, str]] = set()
    for role, record in spec.models.items():
        for position, model in enumerate((record.model, *record.fallback)):
            chains.append((role if position == 0 else f"{role}.fallback.{position}", model))
            if position == 0 and role not in _CHAT_EXCLUDED:
                primary.add((role, model))
    if deploy.roles.get("judge"):
        chains.append(("judge", deploy.roles["judge"]))
    grouped: dict[str, list[str]] = {}
    for name, record in sorted(deploy.providers.items()):
        grouped.setdefault(record.api_key.secret, []).append(name)
    found: dict[str, KeyRef] = {}
    for ref, names in sorted(grouped.items()):
        rows = [deploy.providers[name] for name in names]
        origins = {_origin(row.base_url) for row in rows}
        using = [(label, model) for label, model in chains if model.partition(":")[0] in names]
        first_provider, _, first_model = (using[0][1] if using else f"{names[0]}:{next(iter(rows[0].models))}").partition(":")
        record = deploy.providers[first_provider]
        found[ref] = KeyRef(
            ref=ref, providers=tuple(names), roles=tuple(dict.fromkeys(label for label, _ in using)),
            primary_roles=tuple(sorted({role for role, model in primary if model.partition(":")[0] in names})),
            address=origins.pop() if len(origins) == 1 else None, wire=record.wire, base_url=record.base_url,
            server=record.server, model=first_model, max_output=record.models[first_model].max_output)
    return found


def _store(kernel: "Kernel"):
    return getattr(kernel.host.secrets, "provider_keys", None)


def _server(kernel: "Kernel"):
    """The resolver behind the store: the server's environment (the whole resolver when the store is off)."""
    secrets = kernel.host.secrets
    return secrets.server if _store(kernel) is not None else secrets


async def _usable(resolver: Any, ref: str) -> bool:
    """Whether `ref` resolves to a usable key there. The value is read to test it and dropped; a failure's cause is not logged."""
    from agentogami.hosts.auth import has_usable_secret

    try:
        value = (await resolver.resolve(SecretRef(secret=ref))).reveal()
    except SecretUnavailable:
        return False
    except Exception:   # noqa: BLE001 - any resolver failure is "missing"; its text is not read
        logger.warning("admin keys: a key reference could not be checked")
        return False
    return has_usable_secret(value) and not value.strip().startswith(COMPOSE_PLACEHOLDER)


async def _source(kernel: "Kernel", ref: str) -> str:
    store = _store(kernel)
    if store is not None and store.has(ref):
        return "set_here"
    return "server" if await _usable(_server(kernel), ref) else "missing"


def env_variable(ref: str) -> str:
    """The `.env` name of a key reference on the self-hosting compose file: `openrouter_api_key` is `OPENROUTER_API_KEY`, which the
    compose file passes on as `AGENTOGAMI_SECRET_OPENROUTER_API_KEY` (the environment resolver's name, `adapters/secrets/env.py`)."""
    from agentogami.adapters.secrets.env import VARIABLE_PREFIX, variable_for

    return variable_for(SecretRef(secret=ref)).removeprefix(VARIABLE_PREFIX)


async def _placeholder(resolver: Any, ref: str) -> bool:
    """Whether `ref` resolves to the compose file's placeholder there (it is no key, so reading it is safe; a failure is "no")."""
    try:
        return (await resolver.resolve(SecretRef(secret=ref))).reveal().strip().startswith(COMPOSE_PLACEHOLDER)
    except Exception:   # noqa: BLE001 - not set, or not readable: not the placeholder
        return False


async def note_placeholder_keys(kernel: "Kernel") -> list[str]:
    """At start: one warning line for each provider key that is still the compose file's placeholder (the key store sets none of
    them), naming its `.env` variable and the two ways to set it. Answers the variables named. A first install without a key then
    says so in the log, instead of failing at the first message."""
    store = _store(kernel)
    named = []
    for ref in sorted({record.api_key.secret for record in kernel.client.deploy.providers.values()}):
        if (store is not None and store.has(ref)) or not await _placeholder(_server(kernel), ref):
            continue
        variable = env_variable(ref)
        logger.warning("model key %s is not set, so the models that use it cannot answer. Set it in Studio as the operator "
                       "(Operator > Models and keys, no restart), or put %s=<your key> in .env and run `docker compose up -d`.",
                       variable, variable)
        named.append(variable)
    return named


async def server_keys(kernel: "Kernel") -> list[dict[str, Any]]:
    """The `.env` variable of each key the chat roles' own models need (not a fallback's, not the embedding's), and whether a usable
    key is set (here or in the server's environment; the compose placeholder is not one). Names only, never a value."""
    return [{"variable": env_variable(ref), "set": await _source(kernel, ref) != "missing"}
            for ref, found in key_refs(kernel).items() if found.primary_roles]


async def keys_missing(kernel: "Kernel") -> int:
    """How many references a role of the agent uses have no usable key (the admin's System card and the home line)."""
    return sum([bool(found.roles) and await _source(kernel, ref) == "missing" for ref, found in key_refs(kernel).items()])


async def _first_run(kernel: "Kernel", refs: dict[str, KeyRef]) -> bool:
    for ref, found in refs.items():
        if found.primary_roles and await _source(kernel, ref) == "missing":
            return True
    return False


def _live_agents(request: Request) -> int | None:
    """How many agents the Go live deployer serves now (its state files), or None when this server serves none."""
    live = getattr(request.app.state, "golive", None)
    root = getattr(live, "root", None)
    if root is None:
        return None
    from pydantic import ValidationError as Invalid

    from agentogami.hosts.golive_spool import STATE, ServeState, read_json, read_reply

    count = 0
    for path in sorted((root / STATE).glob("*.json")):
        raw = read_json(path)
        try:
            state = read_reply(ServeState, raw) if raw else None
        except (Invalid, ValueError, TypeError):
            continue
        count += state is not None and state.status == "live"
    return count


async def _row(kernel: "Kernel", found: KeyRef, *, set_by: dict[str, dict], last_used: dict[str, str],
               live: int | None) -> dict[str, Any]:
    store = _store(kernel)
    source = await _source(kernel, found.ref)
    entry = store.entry(found.ref) if store is not None and source == "set_here" else None
    previous = store.previous(found.ref) if store is not None else None
    days = [last_used[name] for name in found.providers if name in last_used]
    return {
        "ref": found.ref, "providers": list(found.providers), "roles": list(found.roles), "first_for": list(found.primary_roles),
        "address": found.address,
        "settable": store is not None and found.address is not None, "source": source,
        "hint": None if entry is None else entry["hint"], "set_at": None if entry is None else entry["set_at"],
        "set_by": (set_by.get(found.ref) or {}).get("actor") if entry is not None else None,
        "previous": None if previous is None else {"hint": previous["hint"], "set_at": previous["set_at"]},
        "last_used_day": max(days) if days else None,
        "live_agents": None if live is None else {"count": live, "source": "server_file"},
    }


def _failed(steps: list) -> str:
    """The outcome of the first step that did not pass (`other` when none says why)."""
    return next((step.outcome for step in steps if not step.ok), "other")


def _probe_client(request: Request):
    """The HTTP client the key check uses: none (the check makes its own, no redirects) unless a test put one on the app."""
    return getattr(request.app.state, "probe_http_client", None)


def mount_keys(router: APIRouter, kernel: "Kernel", authenticator: "Authenticator", owner: Any) -> None:
    """Add the provider keys routes to the admin `router`; `owner` is its dependency for the deployment's own operator."""
    from agentogami.hosts import operator_audit as audit

    def scope(principal: Principal) -> Scope:
        return Scope.system(principal.client_id)

    def person(request: Request, principal: Principal) -> JSONResponse | None:
        return person_refusal(authenticator, request, principal, "Changing a provider key needs an admin signed in with Google; "
                                                                 "a token cannot do it.")

    def known(ref: str) -> KeyRef | JSONResponse:
        found = None if "#" in ref else key_refs(kernel).get(ref)
        if found is None:
            return refusal(404, "unknown_ref", "This server's deploy file names no provider key by that reference.")
        return found

    def writable(found: KeyRef) -> JSONResponse | None:
        if _store(kernel) is None:
            return refusal(409, "store_off", f"Keys cannot be set here: this server has no key store. Set {STORE_SETTING} "
                                             "to a file on a persistent volume and start the server again.")
        if found.address is None:
            return refusal(409, "mixed_address", "The providers that use this reference have different addresses, so a key "
                                                 "for it cannot be set here.")
        return None

    async def refused_change(principal: Principal, ref: str, outcome: str) -> None:
        """A new key that was not saved is listed too, with the check's outcome and nothing of the key (not even its last four)."""
        async with kernel.host.units(scope(principal)) as uow:
            await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action="key_refused", target=ref,
                               outcome=outcome)

    async def body_of(request: Request, model: type[BaseModel], shape: str) -> BaseModel | JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            raw = None
        try:
            return model.model_validate(raw if raw is not None else {})
        except ValidationError:
            return refusal(422, "invalid", f"The body must be {shape}.")

    async def view(principal: Principal, request: Request, only: str | None = None) -> dict[str, Any]:
        from agentogami.hosts.usage_ledger import usage_daily_rollups as usage

        refs = key_refs(kernel)
        async with kernel.host.units(scope(principal)) as uow:
            by = await audit.set_by(uow, client_id=principal.client_id, targets=sorted(refs))
            used = {name: day.isoformat() for name, day in (await uow.session.execute(
                select(usage.c.provider_id, func.max(usage.c.day_utc)).where(usage.c.client_id == principal.client_id)
                .group_by(usage.c.provider_id))).all()}
            if only is not None:
                return await _row(kernel, refs[only], set_by=by, last_used=used, live=_live_agents(request))
            own = await _tenants_own_keys(uow, principal.client_id)
            changes = await audit.newest(uow, client_id=principal.client_id)   # keys and model routes, newest first
        live = _live_agents(request)
        return {"store": "on" if _store(kernel) is not None else "off", "store_setting": STORE_SETTING,
                "keys": [await _row(kernel, found, set_by=by, last_used=used, live=live) for found in refs.values()],
                "tenants_own_keys": own, "first_run": await _first_run(kernel, refs), "changes": changes}

    @router.get("/keys")
    async def listing(principal: owner, request: Request) -> JSONResponse:
        return JSONResponse(await view(principal, request), headers={"Cache-Control": "no-store"})

    @router.put("/keys/{ref:path}")
    async def replace(ref: str, principal: owner, request: Request) -> JSONResponse:
        from agentogami.kernel.gateway.probe import probe_provider

        if (refused := person(request, principal)) is not None:
            # an operator who may not write here (a token where only a Google admin may) is listed too, for a reference the deploy
            # file names; the body is never read, so nothing of the key can reach the row
            if not isinstance(known(ref), JSONResponse):
                await refused_change(principal, ref, "person_required")
            return refused
        found = known(ref)
        if isinstance(found, JSONResponse):
            return found
        if (refused := writable(found)) is not None:
            return refused
        body = await body_of(request, KeyBody, '{"key": "<the key>", "skip_check": false}, the key 8 to 4,096 printable '
                                               'ASCII characters')
        if isinstance(body, JSONResponse):
            return body
        logger.info("admin keys: checking a new key for %s at %s (the free model list)", ref, found.address)
        steps = await probe_provider(found.wire, found.base_url, body.key, http_client=_probe_client(request),
                                     server=found.server)  # type: ignore[arg-type]
        shown = [step.as_json() for step in steps]
        if any(step.outcome == "key_refused" for step in steps):
            logger.info("admin keys: the provider refused the new key for %s; nothing saved", ref)
            await refused_change(principal, ref, "key_refused")
            return refusal(422, "key_refused", "The provider refused this key. Nothing was saved.", steps=shown)
        if not all(step.ok for step in steps) and not body.skip_check:
            logger.info("admin keys: the check of the new key for %s was unclear (%s); nothing saved", ref,
                        steps[-1].outcome if steps else "none")
            await refused_change(principal, ref, _failed(steps))
            return refusal(409, "unchecked", "The provider's answer could not confirm this key. Nothing was saved.",
                           steps=shown)
        store = _store(kernel)
        async with kernel.host.units(scope(principal)) as uow:
            await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action="key_set", target=ref,
                               hint=body.key[-4:])
            await store.replace(ref, body.key, found.address)
        logger.info("admin keys: key for %s set by %s", ref, principal.subject_id)
        return JSONResponse({**await view(principal, request, ref), "steps": shown}, headers={"Cache-Control": "no-store"})

    @router.post("/keys/{ref:path}/restore")
    async def restore(ref: str, principal: owner, request: Request) -> JSONResponse:
        if (refused := person(request, principal)) is not None:
            return refused
        found = known(ref)
        if isinstance(found, JSONResponse):
            return found
        if (refused := writable(found)) is not None:
            return refused
        store = _store(kernel)
        previous = store.previous(ref)
        if previous is None:
            return refusal(404, "no_previous", "There is no previous key to put back.")
        try:
            async with kernel.host.units(scope(principal)) as uow:
                await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action="key_restored",
                                   target=ref, hint=previous["hint"])
                if await store.restore_previous(ref) is None:
                    raise LookupError
        except LookupError:
            return refusal(404, "no_previous", "There is no previous key to put back.")
        except SecretUnavailable:
            return refusal(409, "unreadable", "The previous key can no longer be read on this server; enter it again.")
        logger.info("admin keys: previous key for %s put back by %s", ref, principal.subject_id)
        return JSONResponse(await view(principal, request, ref), headers={"Cache-Control": "no-store"})

    @router.delete("/keys/{ref:path}")
    async def remove(ref: str, principal: owner, request: Request) -> JSONResponse:
        if (refused := person(request, principal)) is not None:
            return refused
        found = known(ref)
        if isinstance(found, JSONResponse):
            return found
        if (refused := writable(found)) is not None:
            return refused
        store = _store(kernel)
        if not store.has(ref):
            return refusal(404, "not_set", "No key is set here for this reference.")
        if found.roles and not await _usable(_server(kernel), ref):
            return refusal(409, "last_key", "The server has no usable key for this reference, and a role uses it: replace "
                                            "the key instead of removing it.")
        async with kernel.host.units(scope(principal)) as uow:
            await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action="key_removed",
                               target=ref)
            await store.delete(ref)
        logger.info("admin keys: key for %s removed by %s; the server's key applies", ref, principal.subject_id)
        return JSONResponse(await view(principal, request, ref), headers={"Cache-Control": "no-store"})

    @router.post("/keys/{ref:path}/test")
    async def check(ref: str, principal: owner, request: Request) -> JSONResponse:
        from agentogami.kernel.gateway.probe import probe_provider

        found = known(ref)
        if isinstance(found, JSONResponse):
            return found
        body = await body_of(request, TestBody, '{"live": false}')
        if isinstance(body, JSONResponse):
            return body
        try:
            key = (await kernel.host.secrets.resolve(SecretRef(secret=ref))).reveal()
        except SecretUnavailable:
            key = ""
        if not await _usable(kernel.host.secrets, ref):
            return refusal(409, "missing", "There is no usable key for this reference to check.")
        logger.info("admin keys: checking the key in use for %s at %s (live=%s)", ref, _origin(found.base_url), body.live)
        steps = await probe_provider(found.wire, found.base_url, key, model=found.model if body.live else None,
                                     live=body.live, http_client=_probe_client(request), server=found.server,  # type: ignore[arg-type]
                                     max_output_tokens=found.max_output)
        del key
        ok = all(step.ok for step in steps)
        async with kernel.host.units(scope(principal)) as uow:   # the check is listed with its outcome, never with the key
            await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action="key_tested", target=ref,
                               outcome=("answered" if body.live else "accepted") if ok else _failed(steps))
        return JSONResponse({"ok": ok, "steps": [step.as_json() for step in steps]}, headers={"Cache-Control": "no-store"})


async def _tenants_own_keys(uow: Any, client_id: str) -> dict[str, Any]:
    """How many accounts saved a provider key of their own, and per provider (counts only: no account, no value)."""
    from agentogami.hosts.tenant_providers import tenant_provider_credentials as own

    rows = (await uow.session.execute(select(own.c.tenant_id, own.c.provider_id).where(own.c.client_id == client_id))).all()
    by_provider: dict[str, int] = {}
    for row in rows:
        by_provider[row.provider_id] = by_provider.get(row.provider_id, 0) + 1
    return {"accounts": len({row.tenant_id for row in rows}), "by_provider": dict(sorted(by_provider.items()))}
