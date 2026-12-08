"""T02.12 and the regression, the store side: the filesystem `ArtifactStore` (work item 02.12;
state-events.md section 4 row `artifacts` and section 6; design section 4.4 L330, section 10.1 L1003 and
section 12.1 L1145; as amended by ).

- The bytes come first: `ArtifactStore.put` writes a temp file, fsyncs it, renames it to a new random
  name (never a content-hash name), and returns a `BlobRef`. The row insert (dispatch, its writer) takes
  only a `BlobRef`, so no row can come before its bytes.
- `open(ref)` returns the exact bytes, or a repairable `ArtifactMissing`: `missing` when the file is
  gone, `hash_mismatch` when it no longer hashes to the row's sha256. Never a crash, never part of a
  file.
- A process killed between the bytes and the row leaves an orphan file and no row; the sweep
  (`collect_unreferenced`) removes the store's own files no row names once they are older than the grace
  period, and never a file a row names, nor a file the store did not write.

The store is an adapter: it knows no database. The tests that need rows wire the state component's
`artifact_names` into it, as the host does (02.40). The table and the row insert are tested in
`tests/kernel/state/test_artifacts.py`.
"""

from __future__ import annotations

import hashlib
import os
import stat
import tempfile
from collections.abc import Awaitable, Callable, Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, TypeVar
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.adapters.artifacts.filesystem import TEMP_PREFIX, TEMP_SUFFIX
from agentogami.contracts import Artifact, ArtifactMissing, ArtifactStore, BlobRef, Scope
from agentogami.kernel.dispatch.artifacts import insert_artifact
from agentogami.kernel.state import SqlUnitOfWorkFactory, artifact_names
from agentogami.kernel.state.migrate import upgrade
from agentogami.testing.db import PgSchema, isolated_schema, run_async
from agentogami.testing.faults import kill_at_barrier, spawn_child

T = TypeVar("T")

SCOPE = Scope(client_id="c1", tenant_id="t1")
# The FIPS 180-2 test vector: sha256(b"abc").
ABC = b"abc"
ABC_SHA256 = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
ROW = {"media_type": "text/plain", "data_class": "tool_result", "owner": "u1", "tool_call_id": "call-1"}
LONG_AGO = datetime(2001, 1, 1, tzinfo=timezone.utc).timestamp()


def _new_id(prefix: str) -> str:
    return f"{prefix}-{uuid4().hex[:12]}"


# --- stores and the database ----------------------------------------------------------------------


async def _no_rows_asked(names: list[str]) -> set[str]:
    raise AssertionError(f"this store has no rows, yet its sweep asked about {names}")


def _offline_store(root: Path) -> FilesystemArtifactStore:
    """A store for put and open, which touch only files: its sweep fails loudly if it asks for rows."""
    return FilesystemArtifactStore(root, client_id="c1", referenced=_no_rows_asked)


def _db_store(root: Path, engine: AsyncEngine) -> FilesystemArtifactStore:
    """A store wired to the rows as the host wires it: the real `artifact_names` for client c1."""
    return FilesystemArtifactStore(root, client_id="c1", referenced=artifact_names(SqlUnitOfWorkFactory(engine), "c1"))


@pytest.fixture(scope="module")
def artifacts_db(pg_schema: PgSchema) -> Iterator[PgSchema]:
    """A schema of its own for this test module, migrated to head. Tests share it by using new ids."""
    with isolated_schema(pg_schema.url) as schema:

        async def migrate() -> None:
            engine = schema.engine()
            try:
                await upgrade(engine, contract=True)
            finally:
                await engine.dispose()

        run_async(migrate())
        yield schema


def _run(schema: PgSchema, fn: Callable[[AsyncEngine], Awaitable[T]]) -> T:
    """`fn(engine)` on a fresh selector loop (rule 5), with an engine made for it and disposed after."""

    async def go() -> T:
        engine = schema.engine()
        try:
            return await fn(engine)
        finally:
            await engine.dispose()

    return run_async(go())


def _query(schema: PgSchema, sql: str, **params: Any) -> list[tuple[Any, ...]]:
    async def go(engine: AsyncEngine) -> list[tuple[Any, ...]]:
        async with engine.connect() as conn:
            return [tuple(row) for row in (await conn.execute(text(sql), params)).all()]

    return _run(schema, go)


def _put(store: FilesystemArtifactStore, data: bytes, scope: Scope = SCOPE) -> BlobRef:
    return run_async(store.put(scope, data, "text/plain"))


def _stored(
    schema: PgSchema, root: Path, data: bytes, scope: Scope = SCOPE, **fields: Any
) -> tuple[BlobRef, Artifact]:
    """'s order: the bytes, then the row in its own unit of work."""

    async def go(engine: AsyncEngine) -> tuple[BlobRef, Artifact]:
        store = _db_store(root, engine)
        ref = await store.put(scope, data, "text/plain")
        async with SqlUnitOfWorkFactory(engine)(scope) as uow:
            row = await insert_artifact(uow, ref, **{**ROW, "run_id": _new_id("run"), **fields})
        return ref, row

    return _run(schema, go)


def _open(root: Path, ref: Any) -> bytes:
    return run_async(_offline_store(root).open(ref))


def _collect(schema: PgSchema, root: Path, older_than: Any) -> int:
    return _run(schema, lambda engine: _db_store(root, engine).collect_unreferenced(older_than))


def _just(when: float) -> tuple[datetime, datetime]:
    """Cutoffs a second before and a second after the instant `when` (a file's mtime)."""
    return datetime.fromtimestamp(when - 1, timezone.utc), datetime.fromtimestamp(when + 1, timezone.utc)


# --- T02.12: the bytes ----------------------------------------------------------------------------


def test_names_are_random_not_content_hash(tmp_path: Path) -> None:
    """Each put renames its temp file to a new random name, never a content-hash name. The same
    bytes stored twice are two files under two names, with the same sha256 and size."""
    store = _offline_store(tmp_path)
    assert isinstance(store, ArtifactStore)
    first, second = _put(store, ABC), _put(store, ABC)
    assert first.name != second.name
    assert (first.sha256, first.size) == (second.sha256, second.size) == (ABC_SHA256, 3)
    for ref in (first, second):
        assert ABC_SHA256 not in ref.name and ABC_SHA256[:12] not in ref.name, ref.name
        assert run_async(store.open(ref)) == ABC
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([first.name, second.name])
    third = _put(store, b"other bytes")
    assert third.name not in (first.name, second.name)


def test_open_returns_the_exact_bytes_for_a_good_ref(tmp_path: Path) -> None:
    """`open` returns exactly the bytes `put` stored: empty, binary or text. A name that would leave the
    store's directory, or name a temp file, is never opened: `BlobRef` refuses it, and `open` checks a
    ref built without validation again."""
    store = _offline_store(tmp_path / "store")
    for data in (b"", bytes(range(256)) * 4096, "naive, naïve\r\n".encode()):
        ref = _put(store, data)
        assert ref.size == len(data)
        assert run_async(store.open(ref)) == data
    for name in ("../escape", "..", ".tmp_x.tmp", "a/b", "a\\b", ""):
        with pytest.raises(ValueError):
            BlobRef(name=name, sha256=ABC_SHA256, size=3)
    (tmp_path / "escape").write_bytes(ABC)
    forged = BlobRef.model_construct(name="../escape", sha256=ABC_SHA256, size=3)
    with pytest.raises(ValueError):
        run_async(store.open(forged))


def test_d011_missing_bytes_is_repairable_error(artifacts_db: PgSchema, tmp_path: Path) -> None:
    """Bytes deleted under an existing row are `ArtifactMissing(name, "missing")`, never a crash.
    The row stays as it was, so the bytes can be put back and read again."""
    ref, row = _stored(artifacts_db, tmp_path, ABC)
    (tmp_path / ref.name).unlink()
    with pytest.raises(ArtifactMissing) as caught:
        _open(tmp_path, ref)
    assert (caught.value.name, caught.value.reason) == (ref.name, "missing")
    assert _query(artifacts_db, "SELECT count(*) FROM artifacts WHERE artifact_id = :a", a=row.artifact_id) == [(1,)]
    (tmp_path / ref.name).write_bytes(ABC)  # the repair
    assert _open(tmp_path, ref) == ABC


def test_hash_mismatch_is_repairable_error(artifacts_db: PgSchema, tmp_path: Path) -> None:
    """Bytes changed under an existing row, whether rewritten, cut short or grown, are
    `ArtifactMissing(name, "hash_mismatch")`: `open` never returns bytes that are not the ones the row
    recorded, nor part of them. Restoring the bytes repairs it."""
    data = b"the original bytes"
    ref, _ = _stored(artifacts_db, tmp_path, data)
    path = tmp_path / ref.name
    for changed in (b"the 0riginal bytes", data[:7], data + b"!"):
        path.write_bytes(changed)
        with pytest.raises(ArtifactMissing) as caught:
            _open(tmp_path, ref)
        assert (caught.value.name, caught.value.reason) == (ref.name, "hash_mismatch")
    path.write_bytes(data)
    assert _open(tmp_path, ref) == data


def test_a_failed_put_leaves_no_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A put that fails before its rename removes its temp file and raises: no half-written file is left
    behind under any name (hermes-agent `utils.py:_atomic_write`: "The temp file is removed on any
    failure")."""
    store = _offline_store(tmp_path)

    def no_rename(src: str, dst: str) -> None:
        raise OSError("the disk went away")

    monkeypatch.setattr("os.replace", no_rename)
    with pytest.raises(OSError, match="the disk went away"):
        _put(store, ABC)
    assert list(tmp_path.iterdir()) == []


def test_put_fsyncs_the_file_before_the_rename_and_the_directory_after(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Durability, in order: the temp file's bytes are fsynced before the rename gives them their name,
    and the directory is fsynced after it, so a crash never leaves a name without its bytes. A spy
    on `os.fsync` and `os.replace` records the order (the tracking spy of hermes-agent@0a374d167
    tests/hermes_cli/test_skin_cmd.py L82-93, which only asserts that an fsync happened). On Windows
    `fsync_directory` is a no-op, so only the first two steps are asserted there."""
    events: list[str] = []
    real_fsync, real_replace = os.fsync, os.replace

    def tracking_fsync(fd: int) -> None:
        events.append("fsync_directory" if stat.S_ISDIR(os.fstat(fd).st_mode) else "fsync_file")
        real_fsync(fd)

    def tracking_replace(src: Any, dst: Any) -> None:
        events.append("replace")
        real_replace(src, dst)

    monkeypatch.setattr(os, "fsync", tracking_fsync)
    monkeypatch.setattr(os, "replace", tracking_replace)
    store = _offline_store(tmp_path)
    ref = _put(store, ABC)

    assert events == ["fsync_file", "replace"] + ([] if os.name == "nt" else ["fsync_directory"])
    assert run_async(store.open(ref)) == ABC


def test_a_store_serves_one_client(tmp_path: Path) -> None:
    """A store holds one client's bytes (one deployment per client in v1, design section 16 A3): its
    sweep reads that client's rows only, so another client's bytes would look unreferenced. A put for
    another client, or without a `Scope`, is refused before anything is written."""
    store = _offline_store(tmp_path)
    with pytest.raises(ValueError, match="c1"):
        _put(store, ABC, Scope(client_id="c2", tenant_id="t1"))
    with pytest.raises(TypeError, match="Scope"):
        run_async(store.put("c1", ABC, "text/plain"))  # type: ignore[arg-type]
    assert list(tmp_path.iterdir()) == []


# --- T02.12: the sweep and the crash between the bytes and the row --------------------------------


def test_a_row_named_file_is_never_collected(artifacts_db: PgSchema, tmp_path: Path) -> None:
    """The sweep removes the files no row names once they are older than the cutoff, and never
    a file a row names, however old: it reads the names under the client's system scope, so a file
    another tenant's row names is kept too. It counts what it removed, and a second sweep finds
    nothing left to remove."""
    first, _ = _stored(artifacts_db, tmp_path, b"tenant t1's bytes")
    tenant_2 = Scope(client_id="c1", tenant_id="t2")
    second, second_row = _stored(artifacts_db, tmp_path, b"tenant t2's bytes", tenant_2)
    # The second row is tenant t2's because its unit of work was: tenancy comes from the scope.
    assert (second_row.client_id, second_row.tenant_id) == (tenant_2.client_id, tenant_2.tenant_id)
    stored = _query(
        artifacts_db, "SELECT client_id, tenant_id FROM artifacts WHERE artifact_id = :a", a=second_row.artifact_id
    )
    assert stored == [("c1", "t2")]
    orphan = _put(_offline_store(tmp_path), b"bytes whose row never came")
    young_orphan = _put(_offline_store(tmp_path), b"bytes whose row may still come")
    for ref in (first, second, orphan):
        os.utime(tmp_path / ref.name, (LONG_AGO, LONG_AGO))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)  # the young orphan is in its grace period

    assert _collect(artifacts_db, tmp_path, cutoff) == 1
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([first.name, second.name, young_orphan.name])
    assert _collect(artifacts_db, tmp_path, cutoff) == 0
    assert _collect(artifacts_db, tmp_path, datetime.now(timezone.utc) + timedelta(days=1)) == 1  # the young one
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([first.name, second.name])
    for ref, data in ((first, b"tenant t1's bytes"), (second, b"tenant t2's bytes")):
        assert _open(tmp_path, ref) == data

    with pytest.raises(ValueError, match="aware"):
        _collect(artifacts_db, tmp_path, datetime(2001, 1, 1))
    with pytest.raises(TypeError, match="datetime"):
        _collect(artifacts_db, tmp_path, LONG_AGO)
    # A store that never stored anything has nothing to collect, and asks no rows.
    assert run_async(_offline_store(tmp_path / "never").collect_unreferenced(cutoff)) == 0


def test_the_sweep_collects_only_the_stores_own_names(tmp_path: Path) -> None:
    """The sweep removes the store's own orphans, final names and temp files, and nothing else: a host
    may point `root` at a directory it shares, and a file the store never wrote survives the grace
    period however old it is, is never listed, and is never even asked about (opencode@aec0b9a
    packages/opencode/src/tool/truncate.ts:cleanup sweeps only the names that start with `tool_`)."""
    asked: list[list[str]] = []

    async def no_row_names_anything(names: list[str]) -> set[str]:
        asked.append(sorted(names))
        return set()

    store = FilesystemArtifactStore(tmp_path, client_id="c1", referenced=no_row_names_anything)
    orphan = _put(store, b"bytes whose row never came")
    fd, interrupted = tempfile.mkstemp(dir=tmp_path, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)  # an interrupted put
    os.close(fd)
    foreign = [
        "notes.txt",
        ".gitkeep",
        "a" * 32 + ".bak",  # a store name with something added
        "A" * 32,  # the store writes lowercase hex
        "a" * 31,
        ".tmp_x.keep",
        "tool_1234",
    ]
    for name in foreign:
        (tmp_path / name).write_bytes(b"not the store's")
    for name in [orphan.name, Path(interrupted).name, *foreign]:
        os.utime(tmp_path / name, (LONG_AGO, LONG_AGO))
    cutoff = datetime.now(timezone.utc) - timedelta(hours=1)

    assert run_async(store.collect_unreferenced(cutoff)) == 2
    assert asked == [sorted([orphan.name, Path(interrupted).name])]
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(foreign)
    assert run_async(store.collect_unreferenced(datetime.now(timezone.utc) + timedelta(days=1))) == 0
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(foreign)  # a later cutoff changes nothing


# The crash point: the child stores the bytes inside its unit of work and is killed before it
# writes the row. Without the kill it would insert the row and commit after `park`.
KILL_BETWEEN_BYTES_AND_ROW = r"""
import os
from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.contracts import Scope
from agentogami.kernel.dispatch.artifacts import insert_artifact
from agentogami.kernel.state import SqlUnitOfWorkFactory, artifact_names, make_engine, run_async
from agentogami.testing.faults import park

async def main():
    engine = make_engine(os.environ["CHILD_DATABASE_URL"], pooled=False)
    units = SqlUnitOfWorkFactory(engine)
    store = FilesystemArtifactStore(
        os.environ["CHILD_STORE"], client_id="c1", referenced=artifact_names(units, "c1")
    )
    scope = Scope(client_id="c1", tenant_id="t1")
    async with units(scope) as uow:
        ref = await store.put(scope, os.environ["CHILD_DATA"].encode(), "text/plain")
        park(os.environ["CHILD_BARRIER"])
        await insert_artifact(
            uow, ref, media_type="text/plain", data_class="tool_result", owner="u1",
            run_id=os.environ["CHILD_RUN_ID"], tool_call_id="call-1",
        )
    await engine.dispose()

run_async(main())
"""


@pytest.mark.slow
def test_d011_kill_between_bytes_and_row_leaves_no_dangling_row(artifacts_db: PgSchema, tmp_path: Path) -> None:
    """regression: a process killed after `put` and before the row commits leaves no row, so no
    row names bytes that are not there. Its file is an orphan: the sweep keeps it while it is younger
    than the cutoff (its row might still be coming) and removes it once it is older."""
    store, barrier = tmp_path / "store", tmp_path / "barrier"
    data, run_id = "bytes the row never named", _new_id("run")
    child = spawn_child(
        KILL_BETWEEN_BYTES_AND_ROW,
        env={
            "CHILD_DATABASE_URL": artifacts_db.url.render_as_string(hide_password=False),
            "CHILD_STORE": str(store),
            "CHILD_BARRIER": str(barrier),
            "CHILD_DATA": data,
            "CHILD_RUN_ID": run_id,
        },
    )
    kill_at_barrier(child, barrier, what="the child between the bytes and the row")

    assert _query(artifacts_db, "SELECT count(*) FROM artifacts WHERE run_id = :r", r=run_id) == [(0,)]  # no dangling row
    [orphan] = list(store.iterdir())
    assert not orphan.name.startswith(".")  # renamed: the bytes were complete when it was killed
    assert hashlib.sha256(orphan.read_bytes()).hexdigest() == hashlib.sha256(data.encode()).hexdigest()
    before, after = _just(orphan.stat().st_mtime)
    assert _collect(artifacts_db, store, before) == 0
    assert orphan.exists()
    assert _collect(artifacts_db, store, after) == 1
    assert list(store.iterdir()) == []


# A put killed between its fsync and its rename: the child's rename parks instead.
KILL_INSIDE_PUT = r"""
import os
from agentogami.adapters.artifacts import FilesystemArtifactStore
from agentogami.contracts import Scope
from agentogami.kernel.state import run_async
from agentogami.testing.faults import park

async def no_rows_asked(names):
    raise AssertionError("a put asks no rows")

os.replace = lambda src, dst: park(os.environ["CHILD_BARRIER"])
store = FilesystemArtifactStore(os.environ["CHILD_STORE"], client_id="c1", referenced=no_rows_asked)
run_async(store.put(Scope(client_id="c1", tenant_id="t1"), b"bytes never renamed", "text/plain"))
"""


@pytest.mark.slow
def test_an_interrupted_put_leaves_only_a_temp_file_the_sweep_collects(artifacts_db: PgSchema, tmp_path: Path) -> None:
    """A put killed before its rename leaves a temp file. No `BlobRef` can name it, so `open` never
    returns it and no row can hold it; the sweep removes it once it is older than the cutoff."""
    store, barrier = tmp_path / "store", tmp_path / "barrier"
    child = spawn_child(KILL_INSIDE_PUT, env={"CHILD_STORE": str(store), "CHILD_BARRIER": str(barrier)})
    kill_at_barrier(child, barrier, what="the child inside its put")

    [temp] = list(store.iterdir())
    assert temp.name.startswith(TEMP_PREFIX)
    assert temp.read_bytes() == b"bytes never renamed"
    sha = hashlib.sha256(temp.read_bytes()).hexdigest()
    with pytest.raises(ValueError):
        BlobRef(name=temp.name, sha256=sha, size=temp.stat().st_size)
    with pytest.raises(ValueError):
        _open(store, BlobRef.model_construct(name=temp.name, sha256=sha, size=temp.stat().st_size))
    before, after = _just(temp.stat().st_mtime)
    assert _collect(artifacts_db, store, before) == 0
    assert temp.exists()
    assert _collect(artifacts_db, store, after) == 1
    assert list(store.iterdir()) == []
