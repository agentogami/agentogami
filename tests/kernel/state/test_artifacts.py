"""T02.12 and the regression, the state side: the `artifacts` table and the row insert (work item
02.12; state-events.md section 4 row `artifacts` and section 6; design section 8.1 L787 and section 10.1
L1003; as amended by ).

- The table keeps one row per stored name, a non-negative size, and the tenancy and `created_at` of every
  row.
- The row insert (dispatch, its writer) takes only a `BlobRef`, so no row can come before its bytes. It
  records the ref and the call's fields in the caller's unit of work and tenancy, and never writes bytes.

The store itself (the bytes, the sweep, the crash between the bytes and the row) is an adapter and is
tested in `tests/adapters/test_artifact_store_filesystem.py`.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Artifact, BlobRef, Scope
from agentogami.kernel.dispatch import artifacts as dispatch_artifacts
from agentogami.kernel.dispatch.artifacts import insert_artifact
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables

CHECK_VIOLATION = "23514"
UNIQUE_VIOLATION = "23505"
SHA = "a" * 64
SCOPE = Scope(client_id="c1", tenant_id="t1")
# The FIPS 180-2 test vector: sha256(b"abc").
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
ROW = {"media_type": "text/plain", "data_class": "tool_result", "owner": "u1", "tool_call_id": "call-1"}


def _row(state_db: Any, **overrides: Any) -> dict[str, Any]:
    row = {
        "client_id": "c1",
        "tenant_id": "t1",
        "artifact_id": state_db.new_id("artifact"),
        "name": state_db.new_id("blob"),
        "sha256": SHA,
        "size": 3,
        "media_type": "text/plain",
        "data_class": "tool_result",
        "owner": "u1",
        "run_id": state_db.new_id("run"),
        "tool_call_id": state_db.new_id("call"),
    }
    row.update(overrides)
    return row


def _violates(state_db: Any, row: dict[str, Any], constraint: str, sqlstate: str) -> None:
    with pytest.raises(IntegrityError) as caught:
        state_db.insert(tables.artifacts, row)
    assert caught.value.orig.sqlstate == sqlstate, caught.value
    assert caught.value.orig.diag.constraint_name == constraint, caught.value


def _ref() -> BlobRef:
    """A ref as the store's `put` returns it: a random name, the sha256 and size of `abc`."""
    return BlobRef(name=uuid.uuid4().hex, sha256=ABC_SHA256, size=3)


def _inserted(state_db: Any, scope: Scope = SCOPE, **fields: Any) -> tuple[BlobRef, Artifact]:
    """The row insert in a unit of work of its own, on a fresh ref; the ref and the row it made."""
    ref = _ref()

    async def go(engine: AsyncEngine) -> Artifact:
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            return await insert_artifact(uow, ref, **{**ROW, "run_id": state_db.new_id("run"), **fields})

    return ref, state_db.run(go)


def _count(state_db: Any, column: str, value: str) -> int:
    [(count,)] = state_db.execute(f"SELECT count(*) FROM artifacts WHERE {column} = :v", {"v": value})
    return count


# --- the table ------------------------------------------------------------------------------------


def test_artifacts_key_unique_name_and_size_constraints(state_db: Any) -> None:
    """state-events.md L58: PK `artifact_id`. `name` is UNIQUE, so a stored file has at most one row and
    a `BlobRef` cannot be recorded twice. `size` is a BIGINT and never negative. `run_id` and
    `tool_call_id` are unset for an upload. Every row carries its tenancy and `created_at`."""
    first = _row(state_db)
    state_db.insert(tables.artifacts, first)
    _violates(state_db, {**first, "name": state_db.new_id("blob")}, "pk_artifacts", UNIQUE_VIOLATION)
    _violates(state_db, {**first, "artifact_id": state_db.new_id("artifact")}, "uq_artifacts_name", UNIQUE_VIOLATION)
    _violates(state_db, _row(state_db, size=-1), "ck_artifacts_size", CHECK_VIOLATION)
    state_db.insert(tables.artifacts, _row(state_db, size=0))
    state_db.insert(tables.artifacts, _row(state_db, size=5 * 2**31))  # over 4 GiB: a BIGINT
    upload = _row(state_db, run_id=None, tool_call_id=None)
    state_db.insert(tables.artifacts, upload)
    [(created_at,)] = state_db.execute(
        "SELECT created_at FROM artifacts WHERE artifact_id = :a", {"a": upload["artifact_id"]}
    )
    assert created_at.tzinfo is not None
    for column in ("client_id", "tenant_id", "sha256", "media_type", "data_class", "owner"):
        with pytest.raises(IntegrityError) as caught:
            state_db.insert(tables.artifacts, _row(state_db, **{column: None}))
        assert caught.value.orig.diag.column_name == column


# --- T02.12: the bytes first, then the row --------------------------------------------------------


def test_d011_row_insert_requires_blobref(state_db: Any) -> None:
    """The row insert takes only the store's `BlobRef`, so the bytes always precede the row. It
    records the ref's name, sha256 and size with the call's fields, in the caller's unit of work and
    tenancy, and returns the contract's `Artifact`; it never writes bytes. Anything else is
    refused before a row is written, and so is a unit of work without a tenant."""
    run_id = state_db.new_id("run")
    ref, row = _inserted(state_db, run_id=run_id)
    assert isinstance(row, Artifact)
    assert (row.name, row.sha256, row.size) == (ref.name, ABC_SHA256, 3)
    assert (row.client_id, row.tenant_id, row.owner) == ("c1", "t1", "u1")
    assert (row.run_id, row.tool_call_id) == (run_id, "call-1")
    assert (row.media_type, row.data_class) == ("text/plain", "tool_result")
    assert row.created_at.tzinfo is not None
    [(stored_name,)] = state_db.execute("SELECT name FROM artifacts WHERE artifact_id = :a", {"a": row.artifact_id})
    assert stored_name == ref.name

    refused_run = state_db.new_id("run")

    async def insert(engine: AsyncEngine, candidate: Any, scope: Scope = SCOPE) -> None:
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            await insert_artifact(uow, candidate, **{**ROW, "run_id": refused_run})

    for not_a_ref in (ref.model_dump(), ref.name, (ref.name, ref.sha256, ref.size), row, None):
        with pytest.raises(TypeError, match="BlobRef"):
            state_db.run(lambda engine, c=not_a_ref: insert(engine, c))
    with pytest.raises(ValueError, match="tenant"):
        state_db.run(lambda engine: insert(engine, ref, Scope.system("c1")))
    assert _count(state_db, "run_id", refused_run) == 0
    assert "ArtifactStore" not in Path(dispatch_artifacts.__file__).read_text(encoding="utf-8")


def test_row_insert_takes_its_tenancy_from_the_units_scope(state_db: Any) -> None:
    """The row's `client_id` and `tenant_id` are the unit of work's scope, never a constant: a row made
    in another client's and tenant's scope is stored as that client's and tenant's."""
    other = Scope(client_id="c2", tenant_id="t2")
    _, row = _inserted(state_db, other)
    assert (row.client_id, row.tenant_id) == ("c2", "t2")
    [stored] = state_db.execute(
        "SELECT client_id, tenant_id FROM artifacts WHERE artifact_id = :a", {"a": row.artifact_id}
    )
    assert tuple(stored) == ("c2", "t2")
