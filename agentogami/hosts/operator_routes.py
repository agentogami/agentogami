"""The Operator area's model route: the ONE writer of `operator_model_routes` (migration 0070, `PRIVATE_TABLE_WRITERS`), and the
in-process copy of the route that the brain host's runs read.

A route is the models the deployment's operator chose for the brain's own roles, each a model and up to `MAX_FALLBACKS` ordered
fallbacks: `main` (the brain), `client` (the model a NEW built agent starts from, `hosts/built_agent_base.py`) and `summarizer`
(the brain's summaries). A role left out keeps the server file's chain (`deploy/<env>.models.yaml`, else `agent.yaml`); an empty
route is the server file again. The order of precedence for a run: the agent's own setting, else the account's saved default (for
the brain, its `default_brain_model`, which swaps only the head of `main`), else this route, else the server file.

- `read` / `save`: one row per client with the active roles, a `revision` (a save names the revision it was made from; a stale one
  is `RouteConflict` and writes nothing) and up to `MAX_HISTORY` earlier versions, newest first (the brain skills pattern,
  `brain_skill_store.save_set`). Using an earlier version again is a save of its roles, as a new revision.
- `with_routes(spec, roles)`: `spec` with the roles' models and fallbacks in place, each role keeping its output limit (the merge
  `client.with_deploy_models` makes for the models file); a role the spec does not have is left out.
- The in-process copy: `attach` registers the brain host's own spec objects with the route read at start; `effective(spec)` is the
  spec with the active route applied when `spec` is one of them, else `spec` itself (a workspace agent's spec, any other host's);
  `ActiveRoute.chains()` is the hook the composer reads at every assembly (`Composer(_route_for=...)`, `hosts/wiring.py`). The
  admin route swaps the copy after its unit of work commits, so the next run assembles on the new route and a run already
  assembled keeps its models. The brain host is one process (the worker runs in it), so one copy is enough.

Imported by the admin routes (`hosts/admin_routing.py`), the brain host's wiring and the readers of the deployment's models
(`built_agent_base`, `provider_api`, `admin_system`, `admin_keys`); no brain tool, capability or served agent writes it.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Iterable, Mapping

from sqlalchemy import Column, DateTime, Integer, MetaData, Table, Text, func, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert

__all__ = ["MAX_FALLBACKS", "MAX_HISTORY", "ROUTED_ROLES", "ActiveRoute", "Route", "RouteConflict", "attach", "detach",
           "effective", "load", "operator_model_routes", "read", "save", "with_routes"]

logger = logging.getLogger(__name__)

# docs/REFERENCE-PARAMETERS.md, "Operator area: model routing".
MAX_FALLBACKS: Final = 2       # "a fallback and a second fallback" per role
MAX_HISTORY: Final = 20        # earlier versions kept (brain_skill_store.MAX_SET_HISTORY)
ROUTED_ROLES: Final = ("main", "client", "summarizer")
CLIENT_WIDE: Final = "*"

_metadata = MetaData()
operator_model_routes = Table(
    "operator_model_routes", _metadata,
    Column("client_id", Text, primary_key=True), Column("tenant_id", Text, nullable=False),
    Column("roles", JSONB, nullable=False), Column("note", Text), Column("history", JSONB, nullable=False),
    Column("revision", Integer, nullable=False), Column("updated_by", Text, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False, server_default=func.now()),
    Column("updated_at", DateTime(timezone=True), nullable=False, server_default=func.now()))


class RouteConflict(Exception):
    """The route was saved by someone else since the revision the save names."""


@dataclass(frozen=True)
class Route:
    """The saved route of one client: `roles` is `{role: {"model": "provider:model", "fallback": [...]}}`; revision 0 is none."""

    roles: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    revision: int = 0
    note: str | None = None
    updated_by: str | None = None
    updated_at: datetime | None = None
    history: tuple[dict, ...] = ()

    def chains(self) -> dict[str, tuple[str, tuple[str, ...]]]:
        """`{role: (model, fallbacks)}`, the composer hook's shape."""
        return {role: (str(given["model"]), tuple(given.get("fallback") or ())) for role, given in self.roles.items()}

    def summary(self) -> dict[str, Any]:
        """This version as one entry of the history."""
        return {"revision": self.revision, "roles": dict(self.roles), "note": self.note, "updated_by": self.updated_by,
                "updated_at": None if self.updated_at is None else self.updated_at.isoformat()}


def with_routes(spec: Any, roles: Mapping[str, Mapping[str, Any]]) -> Any:
    """`spec` with each role of `roles` it has on the role's model and fallbacks, keeping the role's output limit."""
    if not roles:
        return spec
    data = spec.model_dump(mode="json")
    for role, given in roles.items():
        if role in data["models"]:
            data["models"][role] = {**data["models"][role], "model": given["model"], "fallback": list(given.get("fallback") or ())}
    return type(spec).model_validate(data)


def _route(row: Any) -> Route:
    if row is None:
        return Route()
    return Route(roles=dict(row.roles or {}), revision=row.revision, note=row.note, updated_by=row.updated_by,
                 updated_at=row.updated_at, history=tuple(row.history or ()))


async def read(uow: Any, *, client_id: str, lock: bool = False) -> Route:
    query = select(operator_model_routes).where(operator_model_routes.c.client_id == client_id)
    return _route((await uow.session.execute(query.with_for_update() if lock else query)).first())  # writer-check: operator_model_routes


async def save(uow: Any, *, client_id: str, roles: Mapping[str, Mapping[str, Any]], note: str | None, revision: int,
               updated_by: str) -> Route:
    """Make `roles` the route, from `revision`; the version it replaces goes first in the history (at most `MAX_HISTORY`).
    `RouteConflict` when `revision` is not the current one; nothing is written then. The caller checked the roles."""
    current = await read(uow, client_id=client_id, lock=True)
    if current.revision != revision:
        raise RouteConflict("The models were changed by someone else since they were read: reload them and try again.")
    values = dict(roles={role: {"model": given["model"], "fallback": list(given.get("fallback") or ())}
                         for role, given in roles.items()},
                  note=note, revision=revision + 1, updated_by=updated_by, updated_at=func.now())
    if current.revision == 0:
        written = await uow.session.execute(pg_insert(operator_model_routes).values(  # writer-check: operator_model_routes
            client_id=client_id, tenant_id=CLIENT_WIDE, history=[], **values)
            .on_conflict_do_nothing(index_elements=["client_id"]).returning(operator_model_routes.c.revision))
    else:
        history = [current.summary(), *current.history][:MAX_HISTORY]
        written = await uow.session.execute(update(operator_model_routes).where(  # writer-check: operator_model_routes
            operator_model_routes.c.client_id == client_id, operator_model_routes.c.revision == revision)
            .values(history=history, **values).returning(operator_model_routes.c.revision))
    if written.first() is None:   # of two saves from one revision, one lands
        raise RouteConflict("The models were changed by someone else since they were read: reload them and try again.")
    logger.info("operator routes: revision %d -> %d roles=%s by=%s (client=%s)", revision, revision + 1, sorted(roles),
                updated_by, client_id)
    return await read(uow, client_id=client_id)


class ActiveRoute:
    """The route the brain host's runs use now: read at start, replaced after each committed save (`route = ...`)."""

    def __init__(self, client_id: str, route: Route) -> None:
        self.client_id, self.route = client_id, route
        self._applied: dict[int, tuple[int, Any]] = {}

    def chains(self) -> dict[str, tuple[str, tuple[str, ...]]] | None:
        return self.route.chains() or None

    def applied(self, spec: Any) -> Any:
        """`with_routes(spec, the route)`, made once per spec and revision."""
        hit = self._applied.get(id(spec))
        if hit is None or hit[0] != self.route.revision:
            hit = self._applied[id(spec)] = (self.route.revision, with_routes(spec, self.route.roles))
        return hit[1]


# id(spec) -> (spec, the active route): the brain host's own spec objects only (`attach`). The spec is held, so its id is not
# reused while it is registered; `effective` checks it is the same object.
_ATTACHED: dict[int, tuple[Any, ActiveRoute]] = {}


async def load(units: Any, client_id: str) -> ActiveRoute:
    from agentogami.contracts import Scope

    async with units(Scope.system(client_id)) as uow:
        route = await read(uow, client_id=client_id)
    if route.roles:
        logger.info("operator routes: revision %d in force for %s", route.revision, ", ".join(sorted(route.roles)))
    return ActiveRoute(client_id, route)


def attach(active: ActiveRoute, specs: Iterable[Any]) -> None:
    """Make `active` the route of each spec object in `specs` (the brain host's spec and its client file's spec)."""
    for spec in specs:
        _ATTACHED[id(spec)] = (spec, active)


def detach(active: ActiveRoute) -> None:
    for key, (_, held) in list(_ATTACHED.items()):
        if held is active:
            del _ATTACHED[key]


def active_for(spec: Any) -> ActiveRoute | None:
    found = _ATTACHED.get(id(spec))
    return found[1] if found is not None and found[0] is spec else None


def effective(spec: Any) -> Any:
    """`spec` with the active route applied when it is one of the brain host's own spec objects; else `spec` itself."""
    active = active_for(spec)
    return spec if active is None else active.applied(spec)
