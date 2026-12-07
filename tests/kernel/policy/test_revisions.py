"""T02.81: roles as a ceiling, and policy revisions (work item 02.81, spec 02 dispatch-policy §4 `scopes_for`
and `policy_revisions` rows, §5 row 02.81, §6 T02.81; design §12.2 L1196-1202, §8.1 L785, §5 L420-423).

- `scopes_for(granted, roles, spec)` is `granted` ∩ the scopes the spec gives the roles the host's record
  names. A role in a spec only narrows, so a spec the brain writes can never widen access.
- `policy_revisions` has one row per distinct policy content: keyed by the sha256 of its canonical JSON,
  written by `record_revision` under a per-client advisory lock, and written by `Composer.register` in the
  same unit as the spec snapshot.

The expected values are literals, never recomputed the way the code computes them. The Postgres tests run
on the compose harness's migrated schema; each one uses client IDs of its own, so they share the schema.
"""

from __future__ import annotations

import asyncio
import hashlib
import random
import re
import sys
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

# The compose tests' harness (a test folder is on `sys.path` only while pytest collects that folder, as
# `compose_harness` says of the budget tests'): the assist example, its dev deploy file and a composer.
_COMPOSE_TESTS = str(Path(__file__).resolve().parents[1] / "compose")
if _COMPOSE_TESTS not in sys.path:
    sys.path.insert(0, _COMPOSE_TESTS)

from compose_harness import (  # noqa: E402
    AGENT_YAML,
    CLIENT_ID,
    EXAMPLE,
    BudgetDb,
    composer,
    migrated_budget_db,
    new_id,
    tools_on_path,
)

from agentogami.contracts import AgentSpec, PolicyRevision, PolicySpec, Scope  # noqa: E402
from agentogami.kernel.compose import composer as composer_module  # noqa: E402
from agentogami.kernel.compose import spec_hash  # noqa: E402
from agentogami.kernel.dispatch.prepare import canonical_json  # noqa: E402
from agentogami.kernel.policy import policy_hash, scopes_for  # noqa: E402
from agentogami.kernel.policy.revisions import policy_content, record_revision, revision_of  # noqa: E402
from agentogami.kernel.state import CLIENT_WIDE_TENANT, SqlUnitOfWorkFactory  # noqa: E402
from agentogami.testing.db import PgSchema  # noqa: E402

# The two roles of the design's example (§12.2 L1197-1199).
TECHNICIAN = ("assets.read", "workorders.read", "crm.read")
SUPERVISOR = ("assets.read", "workorders.read", "workorders.write", "crm.read", "crm.write")


def _spec(roles: dict[str, tuple[str, ...]]) -> PolicySpec:
    return PolicySpec(roles=roles)


# --------------------------------------------------------------------------------------------
# scopes_for: a ceiling, never a grant
# --------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("granted", "roles", "spec_roles", "expected"),
    [
        pytest.param(
            ["assets.read", "hr.read"], ["technician"], {}, {"assets.read", "hr.read"},
            id="a spec with no roles narrows nothing",
        ),
        pytest.param(
            ["assets.read", "hr.read"], [], {}, {"assets.read", "hr.read"},
            id="a spec with no roles and a record with none gives granted",
        ),
        pytest.param(
            ["assets.read", "workorders.write", "hr.read"], ["technician"], {"technician": TECHNICIAN},
            {"assets.read"},
            id="one role: granted meets the role",
        ),
        pytest.param(
            ["a.read", "b.write", "c.admin"], ["reader", "writer"],
            {"reader": ("a.read",), "writer": ("b.write",)}, {"a.read", "b.write"},
            id="two roles: granted meets the union of both",
        ),
        pytest.param(
            ["a.read", "c.admin"], ["reader", "writer"], {"reader": ("a.read",), "writer": ("b.write",)},
            {"a.read"},
            id="two roles, one of them with nothing granted",
        ),
        pytest.param(
            ["assets.read"], ["supervisor"], {"supervisor": SUPERVISOR}, {"assets.read"},
            id="a scope only the role names is dropped",
        ),
        pytest.param(
            ["a.read"], ["ghost"], {"reader": ("a.read",)}, set(),
            id="a role the spec does not define gives no scope",
        ),
        pytest.param(
            ["a.read"], ["ghost", "reader"], {"reader": ("a.read",)}, {"a.read"},
            id="an unknown role beside a known one adds nothing and removes nothing",
        ),
        pytest.param(
            ["a.read"], ["Reader"], {"reader": ("a.read",)}, set(),
            id="role names match exactly",
        ),
        pytest.param(
            ["a.read", "b.write"], [], {"reader": ("a.read",)}, set(),
            id="a spec with roles and a record with none gives the empty set",
        ),
        pytest.param(
            ["a.read"], ["nothing"], {"nothing": ()}, set(),
            id="a role with no scopes gives none",
        ),
        pytest.param(
            [], ["reader"], {"reader": ("a.read",)}, set(),
            id="nothing granted gives nothing",
        ),
        pytest.param(
            ["a.read", "a.read", "b.write"], ["reader", "reader"], {"reader": ("a.read", "a.read")},
            {"a.read"},
            id="repeats change nothing",
        ),
    ],
)
def test_roles_map_to_scopes(
    granted: list[str], roles: list[str], spec_roles: dict[str, tuple[str, ...]], expected: set[str]
) -> None:
    result = scopes_for(granted, roles, _spec(spec_roles))
    assert result == frozenset(expected)
    assert isinstance(result, frozenset)


def test_scopes_for_reads_each_iterable_once() -> None:
    """The host may hand it generators; a single pass must be enough."""
    result = scopes_for(
        (scope for scope in ["assets.read", "crm.write"]), iter(["technician"]), _spec({"technician": TECHNICIAN})
    )
    assert result == frozenset({"assets.read"})


@pytest.mark.parametrize("granted, roles", [("assets.read", ["technician"]), (["assets.read"], "technician")])
def test_scopes_for_refuses_a_bare_string(granted: object, roles: object) -> None:
    """A string is an iterable of characters: read as scopes or roles it would be a silent mistake."""
    with pytest.raises(TypeError):
        scopes_for(granted, roles, _spec({"technician": TECHNICIAN}))  # type: ignore[arg-type]


def test_a_spec_role_never_widens() -> None:
    """Whatever the spec's roles say, the result holds nothing that was not granted; and with roles in
    the spec it also holds nothing outside the named roles' scopes. A seeded loop, no dependency."""
    rng = random.Random(20261012)
    pool = [f"s{number}.{kind}" for number in range(8) for kind in ("read", "write")]
    role_names = ["r0", "r1", "r2", "r3", "r4"]
    for _ in range(300):
        granted = rng.sample(pool, rng.randint(0, len(pool)))
        defined = rng.sample(role_names, rng.randint(0, len(role_names)))
        spec_roles = {name: tuple(rng.sample(pool, rng.randint(0, len(pool)))) for name in defined}
        named = rng.sample([*role_names, "ghost"], rng.randint(0, 5))
        result = scopes_for(granted, named, _spec(spec_roles))
        assert result <= frozenset(granted), (granted, named, spec_roles, result)
        if spec_roles:
            ceiling = frozenset(scope for name in named for scope in spec_roles.get(name, ()))
            assert result <= ceiling, (granted, named, spec_roles, result)
        else:
            assert result == frozenset(granted)


# --------------------------------------------------------------------------------------------
# The policy's content and its hash
# --------------------------------------------------------------------------------------------

# sha256 of the canonical JSON `{"approvals":{},"controls":[],"max_policy_denials":null,"roles":{}}`, worked out apart from
# the code under test: the empty policy, with no default filled in.
EMPTY_POLICY_HASH = "7a90bc2b2b2c1e4bc590c81fa886f262573ae9c24775e5208fe6e73fe6b386d9"
# sha256 of `{"approvals":{},"controls":[],"max_policy_denials":3,"roles":{"supervisor":["crm.write"],"technician":
# ["assets.read","crm.read"]}}` (one line, no spaces).
TWO_ROLES_HASH = "b8e58996efc76a6f92b56025b20262bb71885e9cb88acac4c5145e9b6d493de9"


def _two_roles(*, technician: tuple[str, ...] = ("assets.read", "crm.read"), denials: int | None = 3) -> PolicySpec:
    return PolicySpec(roles={"technician": technician, "supervisor": ("crm.write",)}, max_policy_denials=denials)


def test_policy_content_is_the_specs_policy_and_fills_in_nothing() -> None:
    assert policy_content(PolicySpec()) == {"roles": {}, "approvals": {}, "max_policy_denials": None, "controls": []}
    spec = PolicySpec(
        roles={"technician": ("crm.read", "assets.read"), "supervisor": ("crm.write",)},
        approvals={
            "workorders.create": {"reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": "24h"}
        },
        max_policy_denials=3,
    )
    assert policy_content(spec) == {
        "roles": {"technician": ["assets.read", "crm.read"], "supervisor": ["crm.write"]},
        "approvals": {
            "workorders.create": {"reviewers": {"role": "supervisor", "not_requester": True}, "expires_after": "24h"}
        },
        "max_policy_denials": 3,
        "controls": [],
    }


def test_policy_hash_is_the_sha256_of_the_canonical_content() -> None:
    assert policy_hash(PolicySpec()) == EMPTY_POLICY_HASH
    assert policy_hash(_two_roles()) == TWO_ROLES_HASH
    assert re.fullmatch(r"[0-9a-f]{64}", policy_hash(_two_roles()))


def test_policy_hash_uses_the_codebases_canonical_json() -> None:
    """One canonicalisation rule: dispatch's `canonical_json` (sorted keys, compact separators, no ASCII
    escaping, no NaN) over the content gives the same digest as `policy_hash`."""
    spec = _two_roles()
    expected = hashlib.sha256(canonical_json(policy_content(spec)).encode("utf-8")).hexdigest()
    assert policy_hash(spec) == expected


def test_one_content_one_hash_whatever_the_spelling() -> None:
    """A role's scopes are a set: order and repeats do not make a new policy (Hermes sorts its toolsets
    before it digests), and neither does the order of the roles."""
    reordered = PolicySpec(
        roles={"supervisor": ("crm.write", "crm.write"), "technician": ("crm.read", "assets.read", "crm.read")},
        max_policy_denials=3,
    )
    assert policy_hash(reordered) == policy_hash(_two_roles()) == TWO_ROLES_HASH


@pytest.mark.parametrize(
    "changed",
    [
        pytest.param(_two_roles(technician=("assets.read",)), id="a scope less"),
        pytest.param(_two_roles(technician=("assets.read", "crm.read", "hr.read")), id="a scope more"),
        pytest.param(_two_roles(denials=4), id="another denial limit"),
        pytest.param(_two_roles(denials=None), id="no denial limit: the default is not filled in"),
        pytest.param(
            PolicySpec(roles={"tech": ("assets.read", "crm.read"), "supervisor": ("crm.write",)}, max_policy_denials=3),
            id="a role renamed",
        ),
        pytest.param(
            PolicySpec(
                roles={"technician": ("assets.read", "crm.read"), "supervisor": ("crm.write",)},
                approvals={"crm.write": {"reviewers": {"role": "supervisor"}}},
                max_policy_denials=3,
            ),
            id="an approval rule",
        ),
    ],
)
def test_a_changed_policy_has_another_hash(changed: PolicySpec) -> None:
    assert policy_hash(changed) not in {TWO_ROLES_HASH, EMPTY_POLICY_HASH}


# --------------------------------------------------------------------------------------------
# The policy_revisions table: one row per content, written under a lock (Postgres)
# --------------------------------------------------------------------------------------------

FIRST_AT = datetime(2026, 10, 12, 9, 0, tzinfo=timezone.utc)
LATER = timedelta(hours=1)


@pytest.fixture(scope="module")
def policy_db(pg_schema: PgSchema) -> Iterator[BudgetDb]:
    """A schema of its own for this test module, migrated to head. Each test names clients of its own."""
    yield from migrated_budget_db(pg_schema)


@pytest.fixture
def example_tools() -> Iterator[None]:
    """The assist example's folder on `sys.path`, so its `tools` module imports, for one test."""
    with tools_on_path(EXAMPLE, "tools"):
        yield


def _units_scope(client_id: str) -> Scope:
    """The scope a policy writer's unit runs in: the client's, and the client-wide tenant (state-events.md L66)."""
    return Scope(client_id=client_id, tenant_id=CLIENT_WIDE_TENANT)


def _rows(db: BudgetDb, client_id: str) -> list[dict[str, Any]]:
    found = db.execute(
        "SELECT client_id, tenant_id, revision, content_hash, content, author, effective_at, created_at "
        "FROM policy_revisions WHERE client_id = :c ORDER BY revision",
        {"c": client_id},
    )
    return [dict(row._mapping) for row in found]


@pytest.mark.postgres
def test_one_revision_per_hash(policy_db: BudgetDb) -> None:
    """The same policy recorded twice is one row and one revision; a changed policy is the next revision;
    `revision_of` finds each by content and writes nothing."""
    client, other = new_id("client"), new_id("client")
    first, second = _two_roles(), _two_roles(technician=("assets.read",))

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        units = SqlUnitOfWorkFactory(engine)

        async def record(who: str, spec: PolicySpec, author: str, at: datetime) -> PolicyRevision:
            async with units(_units_scope(who)) as uow:
                return await record_revision(uow, who, spec, author=author, effective_at=at)

        async def find(who: str, spec: PolicySpec) -> PolicyRevision | None:
            async with units(_units_scope(who)) as uow:
                return await revision_of(uow, who, spec)

        out: dict[str, Any] = {"before": await find(client, first)}
        out["first"] = await record(client, first, "support@1.0", FIRST_AT)
        out["again"] = await record(client, first, "someone-else@9", FIRST_AT + LATER)
        out["second"] = await record(client, second, "support@2.0", FIRST_AT + 2 * LATER)
        out["back"] = await record(client, first, "third@3", FIRST_AT + 3 * LATER)
        async with units(_units_scope(client)) as uow:  # twice in one unit
            out["twice"] = (
                await record_revision(uow, client, first, author="x@1", effective_at=FIRST_AT),
                await record_revision(uow, client, first, author="y@1", effective_at=FIRST_AT),
            )
        out["found_first"], out["found_second"] = await find(client, first), await find(client, second)
        out["unrecorded"] = await find(client, _two_roles(technician=("hr.read",)))
        out["other_before"] = await find(other, first)  # another client's: not seen
        out["other"] = await record(other, first, "other@1", FIRST_AT)
        return out

    got = policy_db.run(go)

    assert got["before"] is None and got["unrecorded"] is None and got["other_before"] is None
    first_row = got["first"]
    assert (first_row.revision, first_row.content_hash) == (1, TWO_ROLES_HASH)
    assert (first_row.client_id, first_row.tenant_id) == (client, "*")
    assert (first_row.author, first_row.effective_at) == ("support@1.0", FIRST_AT)
    assert first_row.model_dump(mode="json")["content"] == policy_content(_two_roles())
    # The second record of the same content is the first row, untouched: not its author, not its time.
    assert got["again"] == first_row and got["back"] == first_row
    assert got["twice"] == (first_row, first_row)
    assert got["second"].revision == 2 and got["second"].content_hash == policy_hash(second)
    assert got["second"].author == "support@2.0"
    assert got["found_first"] == first_row and got["found_second"] == got["second"]
    assert got["other"].revision == 1 and got["other"].client_id == other  # revisions count per client

    rows = _rows(policy_db, client)
    assert [(row["revision"], row["content_hash"]) for row in rows] == [(1, TWO_ROLES_HASH), (2, policy_hash(second))]
    assert [row["revision"] for row in _rows(policy_db, other)] == [1]


@pytest.mark.postgres
@pytest.mark.parametrize(
    ("author", "effective_at"),
    [
        pytest.param("support@1.0", datetime(2026, 10, 12, 9, 0), id="a time with no zone"),
        pytest.param("   ", FIRST_AT, id="a blank author"),
    ],
)
def test_record_revision_refuses_what_the_row_cannot_hold(
    policy_db: BudgetDb, author: str, effective_at: datetime
) -> None:
    client = new_id("client")

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(_units_scope(client)) as uow:
            await record_revision(uow, client, _two_roles(), author=author, effective_at=effective_at)

    with pytest.raises(ValueError):
        policy_db.run(go)
    assert _rows(policy_db, client) == []


@pytest.mark.postgres
def test_a_unit_of_another_client_neither_records_nor_reads(policy_db: BudgetDb) -> None:
    """The unit's scope is its client's (design §8.1 L797): a call naming another client is refused."""
    mine, theirs = new_id("client"), new_id("client")

    async def go(engine: AsyncEngine) -> None:
        async with SqlUnitOfWorkFactory(engine)(_units_scope(mine)) as uow:
            await record_revision(uow, mine, _two_roles(), author="mine@1", effective_at=FIRST_AT)
        async with SqlUnitOfWorkFactory(engine)(_units_scope(mine)) as uow:
            with pytest.raises(ValueError):
                await record_revision(uow, theirs, _two_roles(), author="x@1", effective_at=FIRST_AT)
            with pytest.raises(ValueError):
                await revision_of(uow, theirs, _two_roles())

    policy_db.run(go)
    assert [row["client_id"] for row in _rows(policy_db, mine)] == [mine]
    assert _rows(policy_db, theirs) == []


@pytest.mark.postgres
def test_concurrent_records_get_distinct_revisions(policy_db: BudgetDb) -> None:
    """Two units record at once (each is its own unit, as two hosts' registers are): two different policies get
    revisions 1 and 2 and never a unique violation, and the same policy is one row. Repeated on fresh clients,
    because one lucky interleaving proves nothing."""
    rounds = 8
    different = (_two_roles(), _two_roles(technician=("assets.read",)))

    async def go(engine: AsyncEngine) -> tuple[list[list[int]], list[tuple[int, int]]]:
        units = SqlUnitOfWorkFactory(engine)

        async def record(who: str, spec: PolicySpec) -> PolicyRevision:
            async with units(_units_scope(who)) as uow:
                return await record_revision(uow, who, spec, author="race@1", effective_at=FIRST_AT)

        distinct: list[list[int]] = []
        same: list[tuple[int, int]] = []
        for round_number in range(rounds):
            mixed, alike = clients_distinct[round_number], clients_same[round_number]
            pair = await asyncio.gather(record(mixed, different[0]), record(mixed, different[1]))
            distinct.append(sorted(row.revision for row in pair))
            twin = await asyncio.gather(record(alike, different[0]), record(alike, different[0]))
            same.append((twin[0].revision, twin[1].revision))
        return distinct, same

    clients_distinct = [new_id("client") for _ in range(rounds)]
    clients_same = [new_id("client") for _ in range(rounds)]
    distinct, same = policy_db.run(go)

    assert distinct == [[1, 2]] * rounds
    assert same == [(1, 1)] * rounds
    assert [len(_rows(policy_db, client)) for client in clients_distinct] == [2] * rounds
    assert [len(_rows(policy_db, client)) for client in clients_same] == [1] * rounds


# --------------------------------------------------------------------------------------------
# Composer.register writes the revision in the snapshot's unit (Postgres, through compose's harness)
# --------------------------------------------------------------------------------------------


def _agent(name: str, *, policy: dict[str, Any], instructions: str | None = None) -> AgentSpec:
    """The assist example under `name`, with this `policy:` section (and these instructions, if given)."""
    raw = yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))
    raw.update(name=name, policy=policy)
    if instructions is not None:
        raw["instructions"] = instructions
    return AgentSpec.model_validate(raw)


async def _read(engine: AsyncEngine, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    async with engine.connect() as conn:
        return [dict(row._mapping) for row in await conn.execute(text(sql), params)]


async def _snapshots(engine: AsyncEngine, spec_hash: str) -> list[dict[str, Any]]:
    return await _read(
        engine,
        "SELECT xmin::text AS xmin, tenant_id, created_at FROM spec_snapshots WHERE client_id = :c AND spec_hash = :h",
        {"c": CLIENT_ID, "h": spec_hash},
    )


async def _revisions_of(engine: AsyncEngine, spec: AgentSpec) -> list[dict[str, Any]]:
    """The client's rows with this spec's policy content, with `xmin`: an UPDATE changes it."""
    return await _read(
        engine,
        "SELECT xmin::text AS xmin, tenant_id, revision, content_hash, content, author, effective_at, created_at "
        "FROM policy_revisions WHERE client_id = :c AND content_hash = :h",
        {"c": CLIENT_ID, "h": policy_hash(spec.policy)},
    )


async def _revision_count(engine: AsyncEngine) -> int:
    [row] = await _read(engine, "SELECT count(*) AS n FROM policy_revisions WHERE client_id = :c", {"c": CLIENT_ID})
    return int(row["n"])


@pytest.mark.postgres
def test_register_records_the_policy_revision(
    policy_db: BudgetDb, example_tools: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`register` writes the snapshot and the policy revision in one unit: a register that fails after both
    inserts leaves neither. A second register of the same spec writes nothing; a spec whose policy did not
    change reuses the revision; a changed policy is the next one, numbered without a gap."""
    role = new_id("role")  # a policy content no other test of this schema shares
    base = _agent("revision-probe", policy={"roles": {role: ["text.read"]}, "max_policy_denials": 2})
    edited = _agent(
        "revision-probe", policy={"roles": {role: ["text.read"]}, "max_policy_denials": 2}, instructions="Be terse."
    )
    changed = _agent("revision-probe", policy={"roles": {role: ["text.read", "text.write"]}, "max_policy_denials": 2})
    doomed = _agent(
        "revision-probe", policy={"roles": {role: ["text.write"]}, "max_policy_denials": 2}, instructions="Doomed."
    )

    async def go(engine: AsyncEngine) -> dict[str, Any]:
        made = composer(SqlUnitOfWorkFactory(engine))
        out: dict[str, Any] = {"count_before": await _revision_count(engine)}
        first = await made.register(base)
        out["snapshot"], out["revisions"] = await _snapshots(engine, first.spec_hash), await _revisions_of(engine, base)
        await made.register(base)  # the same spec again
        out["snapshot_again"], out["revisions_again"] = (
            await _snapshots(engine, first.spec_hash),
            await _revisions_of(engine, base),
        )
        edited_ref = await made.register(edited)  # a new spec hash, the same policy
        out["edited_snapshot"], out["edited_revisions"] = (
            await _snapshots(engine, edited_ref.spec_hash),
            await _revisions_of(engine, edited),
        )
        out["count_edited"] = await _revision_count(engine)
        await made.register(changed)
        out["changed_revisions"] = await _revisions_of(engine, changed)

        real = composer_module.record_revision

        async def record_then_fail(*args: Any, **kwargs: Any) -> Any:
            await real(*args, **kwargs)  # the revision is inserted, after the snapshot's insert ...
            raise RuntimeError("injected")  # ... and then the unit fails

        monkeypatch.setattr(composer_module, "record_revision", record_then_fail)
        with pytest.raises(RuntimeError, match="injected"):
            await made.register(doomed)
        monkeypatch.undo()
        out["doomed_snapshot"] = await _snapshots(engine, spec_hash(doomed))
        out["doomed_revisions"] = await _revisions_of(engine, doomed)
        out["count_after_failure"] = await _revision_count(engine)
        await made.register(doomed)  # the same spec, now that nothing fails
        out["doomed_after"] = await _revisions_of(engine, doomed)
        return out

    got = policy_db.run(go)

    [snapshot] = got["snapshot"]
    [revision] = got["revisions"]
    assert (revision["tenant_id"], revision["author"]) == ("*", "revision-probe@0.1.0")
    assert revision["content_hash"] == policy_hash(base.policy)
    assert revision["content"] == {"roles": {role: ["text.read"]}, "approvals": {}, "max_policy_denials": 2, "controls": []}
    # The unit's database `now()`: the snapshot's own `created_at`, from the same transaction.
    assert revision["effective_at"] == snapshot["created_at"]
    assert got["snapshot_again"] == got["snapshot"], "a second register wrote to the snapshot"
    assert got["revisions_again"] == got["revisions"], "a second register wrote to the revision"
    assert len(got["edited_snapshot"]) == 1
    assert got["edited_revisions"] == got["revisions"], "an unchanged policy got another revision"
    assert got["count_edited"] == got["count_before"] + 1
    [bumped] = got["changed_revisions"]
    assert bumped["revision"] == revision["revision"] + 1
    assert got["doomed_snapshot"] == [] and got["doomed_revisions"] == [], "a failed register left a row"
    assert got["count_after_failure"] == got["count_before"] + 2
    [retried] = got["doomed_after"]
    assert retried["revision"] == bumped["revision"] + 1, "the failed register used up a revision number"
