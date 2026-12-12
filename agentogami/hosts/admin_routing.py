"""The Operator area's model routing (Studio's Models and keys page, the Models half): which models the brain's roles use, and a
change of a role's model and its fallbacks from the page, applied from the next run with no restart.

Mounted on the admin router (`admin_routes.py`) only when the Studio product layer is on, behind the same two dependencies as every
admin route: a caller who is not an operator, and an operator of any other account, gets the admin area's 404 and nothing is
written. A team builder never reaches `/api/admin/*` (`hosts/team_roles.py` lists these routes as owner-only). The writes follow the
provider keys' rule (`admin_keys.person_refusal`): with Google sign-in on, the Google admin on their own same-origin session cookie
(the operator token gets 403 `person_required`); with it off, the operator token.

- `GET /api/admin/routing`: the route's revision and where it comes from (`operator`: saved here; `file`: the server file), one row
  per role: `main` (the brain), `client` (the model a NEW built agent starts from) and `summarizer` (the brain's summaries), each with
  its chain as runs use it now (model, window, output limit, prices, the key reference and whether it has a usable key) and the
  server file's chain; the judge and the embedding model read-only with the reason; the priced chat rows a role may use (`choices`,
  embedding rows left out, each with whether its provider has a usable key); how many accounts chose their own brain model (a count, no names); and up to 20 earlier versions.
- `PUT /api/admin/routing` `{"revision", "roles": {role: {"model", "fallback": [...]}}, "note"}`: the roles given replace the route
  (a role left out keeps the server file's chain; no role at all is "Back to the server file"). Refused with 422 and one line per
  refusal (`where`, `message`): a role that is not the agent's or not editable (the judge, the embedding model), a model that is not
  one of the deploy file's rows in `provider:model` form, an embedding row, more than 2 fallbacks, a model twice in a chain, a model
  the catalog knows cannot call tools; then compose's own `validate` and the thinking levels file on the agent's spec with the route
  in place, so a saved route never gives a spec the host would refuse at its next start (the validator's own sentence). 409 `stale`
  when the revision is not the current one. A role none of whose models has a usable key is refused too (every run of it would
  stop). A fallback with a smaller window than the model is a warning, never a refusal, and so is a first model with no key
  (`no_key`, with `runs_on`: the gateway skips a keyless link, recorded, and the run answers on the next one). The row
  and the audit row (`route_saved`, or `route_file` for "Back to the server file") are written in one unit of work; the in-process
  route is swapped after it commits.
- `POST /api/admin/routing/restore` `{"revision", "current"}`: an earlier version again, as a new revision (`route_restored`),
  checked as a save is (the deploy file may have changed since). 404 `no_revision` when it is not kept, 409 `stale`.
- `POST /api/admin/routing/test` `{"role"}`: the gateway's provider check (`kernel/gateway/probe.py`) with one short live answer per
  model of the role's chain, in order, each at the deploy file's address with the key in use (logged before it is sent: the probe's
  rule for an operator step). Answers each link's outcome and timing, never a provider's body.

Agents already built keep the models compiled into their build until they are built again; the page says so.

Errors are JSON `{"detail": "<plain sentence>", "code": "<code>"}` (the People page's shape); a refused save adds `refusals`.
"""
# No `from __future__ import annotations`: FastAPI resolves the `owner` dependency annotation of each route at definition.
import asyncio
import logging
from typing import TYPE_CHECKING, Annotated, Any, Final, Literal

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, StrictInt, StringConstraints, ValidationError
from sqlalchemy import distinct, func, select

from agentogami.contracts import Principal, Scope, SecretRef, SecretUnavailable

if TYPE_CHECKING:
    from agentogami.hosts.auth import Authenticator
    from agentogami.hosts.wiring import Kernel

__all__ = ["RouteBody", "mount_routing"]

logger = logging.getLogger(__name__)

LABELS: Final = {"main": "brain", "client": "built_agents", "summarizer": "summaries", "judge": "judge", "embedding": "embeddings"}
NOTE_MAX: Final = 200   # docs/REFERENCE-PARAMETERS.md, "Operator area: model routing"
_HEADERS: Final = {"Cache-Control": "no-store"}

_ModelName = Annotated[str, StringConstraints(strict=True, strip_whitespace=True, min_length=1, max_length=200)]


class RoleBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    model: _ModelName
    fallback: Annotated[list[_ModelName], Field(max_length=8)] = []


class RouteBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    revision: Annotated[StrictInt, Field(ge=0)]
    roles: Annotated[dict[Annotated[str, StringConstraints(max_length=64)], RoleBody], Field(max_length=8)] = {}
    note: Annotated[str, StringConstraints(strip_whitespace=True, max_length=NOTE_MAX)] | None = None


class RestoreBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    revision: Annotated[StrictInt, Field(ge=1)]
    current: Annotated[StrictInt, Field(ge=0)]


class TestBody(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)
    role: Literal["main", "client", "summarizer"]


def _refusal(status: int, code: str, sentence: str, **more: Any) -> JSONResponse:
    return JSONResponse({"detail": sentence, "code": code, **more}, status_code=status)


def _is_embedding(deploy: Any, spec: Any, provider: str, name: str) -> bool:
    """Whether the deploy row `provider:name` is an embedding model: one a knowledge index can be made with, or the spec's own
    embedding role's."""
    from agentogami.hosts.knowledge_wiring import new_index_size

    embedding = spec.models.get("embedding")
    return (new_index_size(name, deploy.providers[provider].models[name]) is not None
            or (embedding is not None and embedding.model == f"{provider}:{name}"))


def _row(deploy: Any, model: str) -> tuple[str, str] | None:
    """`(provider, model)` when `model` names a deploy row exactly (`provider:model`), else None."""
    provider, colon, name = model.partition(":")
    found = deploy.providers.get(provider) if colon else None
    return (provider, name) if found is not None and name in found.models else None


def mount_routing(router: APIRouter, kernel: "Kernel", authenticator: "Authenticator", owner: Any) -> None:
    """Add the model routing routes to the admin `router`; `owner` is its dependency for the deployment's own operator."""
    from agentogami.hosts import operator_audit as audit
    from agentogami.hosts import operator_routes as routes
    from agentogami.hosts.admin_keys import _source, person_refusal
    from agentogami.hosts.admin_system import _per_mtok

    deploy, client = kernel.client.deploy, kernel.client
    base_report: list[Any] = []   # the agent's own spec's refusals (validated once): a route is refused only for what it adds

    def scope(principal: Principal) -> Scope:
        return Scope.system(principal.client_id)

    def active() -> "routes.ActiveRoute | None":
        return routes.active_for(kernel.spec)

    def editable() -> list[str]:
        return [role for role in routes.ROUTED_ROLES if role in kernel.spec.models]

    async def link(model: str, keys: dict[str, bool]) -> dict[str, Any]:
        provider, _, name = model.partition(":")
        record = deploy.providers.get(provider)
        served = None if record is None else record.models.get(name)
        ref = None if record is None else record.api_key.secret
        if ref is not None and ref not in keys:
            keys[ref] = await _source(kernel, ref) != "missing"
        prices = None if served is None else served.prices
        return {"model": model, "provider": provider, "name": name,
                "window": None if served is None else served.window, "max_output": None if served is None else served.max_output,
                "input_usd_per_mtok": None if prices is None else _per_mtok(prices.input, prices.currency),
                "output_usd_per_mtok": None if prices is None else _per_mtok(prices.output, prices.currency),
                "key_ref": ref, "key_ok": None if ref is None else keys[ref]}

    async def choices(keys: dict[str, bool]) -> list[dict[str, Any]]:
        found = []
        for provider, record in deploy.providers.items():
            for name, served in record.models.items():
                if _is_embedding(deploy, kernel.spec, provider, name):
                    continue
                ref = record.api_key.secret
                if ref not in keys:
                    keys[ref] = await _source(kernel, ref) != "missing"
                found.append({"model": f"{provider}:{name}", "provider": provider, "name": name, "window": served.window,
                              "max_output": served.max_output,
                              "input_usd_per_mtok": _per_mtok(served.prices.input, served.prices.currency),
                              "output_usd_per_mtok": _per_mtok(served.prices.output, served.prices.currency),
                              "key_ok": keys[ref]})
        return found

    async def keyed(given: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        """(refusals, warnings) of the keys of the route `given`: a role none of whose models has a key is refused (every run of it
        would stop); a role whose first model has no key is a warning naming the model it runs on until a key is set (the gateway
        skips a keyless link, recorded). A keyless fallback is neither: the operator may be adding that key next."""
        refusals: list[dict[str, str]] = []
        warnings: list[dict[str, Any]] = []
        keys: dict[str, bool] = {}
        for role, chosen in given.items():
            models = [chosen["model"], *chosen["fallback"]]
            usable = [(await link(model, keys))["key_ok"] is True for model in models]
            if not any(usable):
                refusals.append({"where": f"roles.{role}",
                                 "message": "no model of this chain has a key: set a key for one of them on the Keys list first"})
            elif not usable[0]:
                warnings.append({"where": f"roles.{role}.model", "code": "no_key", "model": models[0],
                                 "runs_on": models[usable.index(True)]})
        return refusals, warnings

    async def own_brain_model(principal: Principal) -> int:
        from agentogami.hosts.tenant_providers import workspace_model_defaults as defaults

        async with kernel.host.units(scope(principal)) as uow:
            return int((await uow.session.execute(
                select(func.count(distinct(defaults.c.tenant_id))).where(
                    defaults.c.client_id == principal.client_id, defaults.c.default_brain_model != ""))).scalar_one())

    async def view(principal: Principal, route: "routes.Route", **more: Any) -> dict[str, Any]:
        spec, keys = kernel.spec, {}
        routed = routes.with_routes(spec, route.roles)
        rows: list[dict[str, Any]] = []
        for role in editable():
            mine = routed.models[role]
            rows.append({"role": role, "label": LABELS[role], "editable": True,
                         "source": "operator" if role in route.roles else "file",
                         "chain": [await link(model, keys) for model in (mine.model, *mine.fallback)],
                         "file_chain": [spec.models[role].model, *spec.models[role].fallback]})
        if deploy.roles.get("judge"):
            rows.append({"role": "judge", "label": LABELS["judge"], "editable": False, "reason": "pinned_per_test_set",
                         "chain": [await link(deploy.roles["judge"], keys)], "file_chain": [deploy.roles["judge"]]})
        if "embedding" in spec.models:
            rows.append({"role": "embedding", "label": LABELS["embedding"], "editable": False, "reason": "pinned_per_index",
                         "chain": [await link(spec.models["embedding"].model, keys)],
                         "file_chain": [spec.models["embedding"].model]})
        return {"revision": route.revision, "source": "operator" if route.roles else "file", "note": route.note,
                "updated_by": route.updated_by, "updated_at": None if route.updated_at is None else route.updated_at.isoformat(),
                "roles": rows, "choices": await choices(keys), "max_fallbacks": routes.MAX_FALLBACKS,
                "accounts_own_brain_model": await own_brain_model(principal), "history": list(route.history), **more}

    def checked(given: dict[str, Any]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        """(refusals, warnings) of the route `given` (`{role: {"model", "fallback"}}`), the module docstring's checks."""
        from agentogami.capabilities.catalog import CATALOG
        from agentogami.hosts.requirements import profile_requirements
        from agentogami.hosts.thinking_levels import ThinkingLevelsRefused, load_thinking_levels
        from agentogami.kernel.compose import validate
        from agentogami.kernel.gateway.catalog import resolve_model

        refusals: list[dict[str, str]] = []
        warnings: list[dict[str, Any]] = []

        def refuse(where: str, message: str) -> None:
            refusals.append({"where": where, "message": message})

        spec = kernel.spec
        for role, chosen in given.items():
            if role == "judge":
                refuse("roles.judge", "the judge's model is set in the server file: it is pinned per self-test set")
                continue
            if role == "embedding":
                refuse("roles.embedding", "the embedding model is set in the server file: a knowledge index is pinned to the "
                                          "model it was embedded with")
                continue
            if role not in editable():
                refuse(f"roles.{role}", "is not a role of this server's agent")
                continue
            chain = [chosen["model"], *chosen["fallback"]]
            if len(chain) - 1 > routes.MAX_FALLBACKS:
                refuse(f"roles.{role}.fallback", f"at most {routes.MAX_FALLBACKS} fallbacks")
                continue
            for position, model in enumerate(chain):
                where = f"roles.{role}.model" if position == 0 else f"roles.{role}.fallback.{position}"
                provider, colon, name = model.partition(":")
                if not colon or not provider or not name:
                    refuse(where, f"{model} does not name provider:model")
                elif _row(deploy, model) is None:
                    refuse(where, f"{model} is not a model this server's deploy file serves")
                elif _is_embedding(deploy, spec, provider, name):
                    refuse(where, f"{model} is an embedding model, not a chat model")
                elif model in chain[:position]:
                    refuse(where, f"{model} is in the chain twice")
                elif resolve_model(provider, name).capabilities.tools is False:
                    refuse(where, f"{model} cannot call tools (the model catalog says so)")
            if refusals:
                continue
            primary = deploy.providers[chain[0].partition(":")[0]].models[chain[0].partition(":")[2]].window
            for position, model in enumerate(chain[1:], start=1):
                window = deploy.providers[model.partition(":")[0]].models[model.partition(":")[2]].window
                if window < primary:
                    warnings.append({"where": f"roles.{role}.fallback.{position}", "code": "smaller_window", "model": model,
                                     "window": window, "primary_window": primary})
        if refusals:
            return refusals, []
        candidate = routes.with_routes(spec, given)
        requirements = profile_requirements(spec.profile)
        if not base_report:
            base_report.append({(item.rule, item.where, item.message) for item in validate(
                spec, deploy, catalog=CATALOG, act_requirements=requirements, _client_root=client.root).refusals})
        for item in validate(candidate, deploy, catalog=CATALOG, act_requirements=requirements,
                             _client_root=client.root).refusals:
            if (item.rule, item.where, item.message) not in base_report[0]:
                refuse(item.where, item.message)
        try:
            load_thinking_levels(client.root, client.env, deploy, candidate)
        except ThinkingLevelsRefused as refused:
            refuse(refused.where, refused.message)
        return refusals, warnings

    async def body_of(request: Request, model: type[BaseModel], shape: str) -> BaseModel | JSONResponse:
        try:
            raw = await request.json()
        except ValueError:
            raw = None
        try:
            return model.model_validate(raw if raw is not None else {})
        except ValidationError:
            return _refusal(422, "invalid", f"The body must be {shape}.")

    async def write(principal: Principal, *, roles: dict[str, Any], note: str | None, revision: int, action: str,
                    recorded: int | None = None) -> JSONResponse:
        """Check `roles`, then save them from `revision` with the audit row `action`, and swap the in-process route."""
        current = active()
        refusals, warnings = await asyncio.to_thread(checked, roles)   # compose's validate imports the tool modules: off the loop
        if not refusals:
            refusals, missing = await keyed(roles)
            warnings = [*missing, *warnings]
        if refusals:
            logger.info("admin routing: a route was refused (%s); nothing saved", ", ".join(item["where"] for item in refusals))
            return _refusal(422, "refused", "The models were not saved: " + refusals[0]["message"] + ".", refusals=refusals)
        try:
            async with kernel.host.units(scope(principal)) as uow:
                saved = await routes.save(uow, client_id=principal.client_id, roles=roles, note=note, revision=revision,
                                          updated_by=principal.subject_id)
                await audit.record(uow, client_id=principal.client_id, actor=principal.subject_id, action=action,
                                   target="routes", revision=saved.revision if recorded is None else recorded, note=note)
        except routes.RouteConflict as stale:
            return _refusal(409, "stale", str(stale))
        current.route = saved   # after the commit: the next assembly uses it, one already made keeps its models
        logger.info("admin routing: revision %d saved by %s (%s)", saved.revision, principal.subject_id,
                    ", ".join(sorted(roles)) or "the server file")
        return JSONResponse(await view(principal, saved, warnings=warnings), headers=_HEADERS)

    def person(request: Request, principal: Principal) -> JSONResponse | None:
        return person_refusal(authenticator, request, principal, "Changing the models needs an admin signed in with Google; a "
                                                                 "token cannot do it.")

    def absent() -> JSONResponse:
        return _refusal(404, "not_here", "This server has no model routing.")

    @router.get("/routing")
    async def reading(principal: owner) -> JSONResponse:
        current = active()
        if current is None:
            return absent()
        return JSONResponse(await view(principal, current.route), headers=_HEADERS)

    @router.put("/routing")
    async def saving(principal: owner, request: Request) -> JSONResponse:
        if (refused := person(request, principal)) is not None:
            return refused
        if active() is None:
            return absent()
        body = await body_of(request, RouteBody, '{"revision": <the revision read>, "roles": {"<role>": {"model": '
                                                  '"provider:model", "fallback": []}}, "note": "<optional>"}')
        if isinstance(body, JSONResponse):
            return body
        roles = {role: {"model": given.model, "fallback": list(given.fallback)} for role, given in body.roles.items()}
        # no role at all is "Back to the server file": listed under its own name, not as a save of models
        return await write(principal, roles=roles, note=body.note or None, revision=body.revision,
                           action="route_saved" if roles else "route_file")

    @router.post("/routing/restore")
    async def restoring(principal: owner, request: Request) -> JSONResponse:
        if (refused := person(request, principal)) is not None:
            return refused
        current = active()
        if current is None:
            return absent()
        body = await body_of(request, RestoreBody, '{"revision": <the version to use again>, "current": <the revision read>}')
        if isinstance(body, JSONResponse):
            return body
        async with kernel.host.units(scope(principal)) as uow:
            route = await routes.read(uow, client_id=principal.client_id)
        if body.current != route.revision:
            return _refusal(409, "stale", "The models were changed by someone else since they were read: reload them and try "
                                          "again.")
        earlier = next((entry for entry in route.history if entry.get("revision") == body.revision), None)
        if earlier is None:
            return _refusal(404, "no_revision", "That version of the models is not kept any more.")
        roles = {role: {"model": given["model"], "fallback": list(given.get("fallback") or ())}
                 for role, given in (earlier.get("roles") or {}).items()}
        return await write(principal, roles=roles, note=earlier.get("note"), revision=body.current, action="route_restored",
                           recorded=body.revision)

    @router.post("/routing/test")
    async def testing(principal: owner, request: Request) -> JSONResponse:
        from agentogami.hosts.thinking_levels import ThinkingLevelsRefused, load_thinking_levels
        from agentogami.kernel.gateway.probe import probe_provider

        current = active()
        if current is None:
            return absent()
        body = await body_of(request, TestBody, '{"role": "main" | "client" | "summarizer"}')
        if isinstance(body, JSONResponse):
            return body
        if body.role not in editable():
            return _refusal(404, "no_role", "This server's agent has no such role.")
        mine = routes.with_routes(kernel.spec, current.route.roles).models[body.role]
        try:
            level = load_thinking_levels(client.root, client.env, deploy).get(body.role)
        except ThinkingLevelsRefused:
            level = None
        links = []
        for model in (mine.model, *mine.fallback):
            provider, _, name = model.partition(":")
            record = deploy.providers[provider]
            try:
                key = (await kernel.host.secrets.resolve(SecretRef(secret=record.api_key.secret))).reveal()
            except SecretUnavailable:
                links.append({"model": model, "ok": False, "outcome": "missing", "status": None})
                continue
            logger.info("admin routing: testing %s of role %s with one short answer at %s", model, body.role, record.base_url)
            steps = await probe_provider(record.wire, record.base_url, key, model=name, live=True,  # type: ignore[arg-type]
                                         http_client=getattr(request.app.state, "probe_http_client", None),
                                         server=record.server, thinking=level,
                                         max_output_tokens=min(mine.max_output_tokens, record.models[name].max_output))
            del key
            last = steps[-1]
            links.append({"model": model, "ok": all(step.ok for step in steps), "outcome": last.outcome, "status": last.status,
                          "first_word_ms": last.first_word_ms, "total_ms": last.total_ms})
        return JSONResponse({"role": body.role, "ok": all(item["ok"] for item in links), "links": links}, headers=_HEADERS)
