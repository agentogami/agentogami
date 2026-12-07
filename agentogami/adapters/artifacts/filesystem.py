"""The filesystem artifact store (work item 02.12; contracts `ArtifactStore`; design section 10.1 L1003,
section 4.4 L330 and section 12.1 L1145: artifact storage is an adapter; state-events.md L40; as
amended by ).

The bytes of spilled results and files live in one flat directory, `<root>/<name>`, one file per
`put`. The rules:

1. Bytes first. `put` writes a temp file beside the target, fsyncs it, renames it to a new random name
   and returns the `BlobRef` (name, sha256, size). Dispatch inserts the `artifacts` row after, in its
   own unit of work, and the insert takes only a `BlobRef` (`agentogami.kernel.dispatch.artifacts`).
2. A random name, never a content-hash name: the same bytes stored twice are two files, so a
   row's file is never shared with another row, nor removed because another row went away.
3. `open(ref)` returns the exact bytes the ref names, or raises `ArtifactMissing`, a repairable error:
   `missing` when the file is gone, `hash_mismatch` when its size or sha256 no longer match. It never
   returns part of a file.
4. A crash between the bytes and the row leaves a file no row names. `collect_unreferenced(older_than)`
   removes the store's own files that no row names and that were last modified before `older_than`,
   temp files from an interrupted `put` included, and never a file a row names. The caller (the
   scanner) picks the grace period: it must outlast the longest wait between a `put` and its row's
   commit.
5. The sweep touches only the store's own names: the final names it writes (a `uuid4` hex) and its temp
   files. Any other file in `root` (a note, a `.gitkeep`, another tool's file) is never listed, asked
   about or removed, however old: a host may point `root` at a directory it shares.

Names fit the contract's `_BlobName` (`^[A-Za-z0-9][A-Za-z0-9._-]*$`): a `uuid4` hex, so a name has no
separator and never leaves the directory. Temp files start with a dot, which no `_BlobName` can, so
`open` never returns one and no row can name one. Every method is `async`, with the blocking file I/O
in a worker thread (`asyncio.to_thread`).

A store holds one client's bytes (one deployment per client in v1, design section 16 A3), so `put`
refuses another client's scope. It does not know the database: the host hands it `referenced`, an
`async (names) -> set` of the names that rows of that client (across its tenants) still hold, which the
state component builds (`agentogami.kernel.state.artifact_names`, under `Scope.system(client_id)`) and
`hosts` wires in (design section 4.5: the kernel never imports an adapter). This module imports only
the standard library and `agentogami.contracts`. There is no object-store adapter yet.

(item 10 S3) adds a private owned write port beside the public contract, which is unchanged:
`_plan_owned` allocates the final and temporary names and the expected sha256/size WITHOUT touching the
filesystem, so dispatch can commit its `artifact_write_intents` row before the first byte; `_write_owned`
then performs exactly that plan, synchronously, inside the trusted host's workspace writer. It creates the
planned temp exclusively, never overwrites another final identity, and an exact replay of the same plan is
idempotent. Only the native host wiring calls them (`hosts.task_artifacts.OwnedArtifactWrites`).
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import stat
import tempfile
import uuid
from collections.abc import Awaitable, Callable, Set
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from agentogami.contracts import ArtifactMissing, BlobRef, Scope

# A temp file's name: the dot keeps it out of every `BlobRef`. Hermes's defaults
# (hermes-agent@0a374d167 utils.py:atomic_write_bytes, `tmp_prefix=".tmp_"`, and _atomic_write, `suffix=".tmp"`).
TEMP_PREFIX = ".tmp_"
TEMP_SUFFIX = ".tmp"

# The names the store writes, and so the only names its sweep collects. Pattern from
# opencode@aec0b9a packages/opencode/src/tool/truncate.ts:cleanup (L53-66), which sweeps only the names
# that start with `tool_` (L56) and leaves everything else in its directory alone, with changes: ours
# are matched whole. A final name is the `uuid4().hex` of `_write`; a temp file is `tempfile.mkstemp`'s
# `<prefix><random of a-z, 0-9, _><suffix>`.
_OWN_NAME = re.compile(rf"[0-9a-f]{{32}}|{re.escape(TEMP_PREFIX)}[a-z0-9_]+{re.escape(TEMP_SUFFIX)}")

# The rows' side of the sweep: of these names, the ones some row of this store's client holds.
Referenced = Callable[[list[str]], Awaitable[Set[str]]]

# The names an owned plan may use, a strict subset of `_OWN_NAME` (so the sweep still sees them).
_PLANNED_FINAL = re.compile(r"[0-9a-f]{32}")
_PLANNED_TEMP = re.compile(rf"{re.escape(TEMP_PREFIX)}[0-9a-f]{{32}}{re.escape(TEMP_SUFFIX)}")
_SHA256 = re.compile(r"[0-9a-f]{64}")

# Pattern from the stdlib's tempfile._mkstemp_inner (the flags mkstemp opens with), with changes: the name
# is the plan's, allocated before the intent commits, instead of a fresh random one per attempt.
_EXCLUSIVE = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
              | getattr(os, "O_BINARY", 0) | getattr(os, "O_CLOEXEC", 0))


@dataclass(frozen=True, slots=True)
class PlannedBlob:
    """An allocation-only plan: the final and temporary names and the exact content they will hold."""

    blob_name: str
    temporary_name: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        if (not isinstance(self.blob_name, str) or _PLANNED_FINAL.fullmatch(self.blob_name) is None
                or not isinstance(self.temporary_name, str) or _PLANNED_TEMP.fullmatch(self.temporary_name) is None
                or not isinstance(self.sha256, str) or _SHA256.fullmatch(self.sha256) is None
                or type(self.size) is not int or self.size < 0):
            raise ValueError("an owned write plan names only this store's planned names and exact content")


# Ported from hermes-agent@0a374d167 utils.py:fsync_directory (L234-251), verbatim.
def fsync_directory(path: str | Path) -> None:
    """Best-effort fsync of a directory entry so a just-renamed file survives power loss.

    No-op on Windows (directories can't be opened with ``os.open``; the file fsync still applies)
    and on any OSError — durability of the directory entry is never worth failing a write that
    has already been replaced into place.
    """
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        with suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


class FilesystemArtifactStore:
    """`ArtifactStore` on a local directory, for one client (contracts `ArtifactStore`)."""

    def __init__(self, root: str | Path, *, client_id: str, referenced: Referenced) -> None:
        """`referenced(names)` returns which of `names` some row of `client_id` (any tenant) names; the
        sweep keeps those files. It is awaited only when the sweep finds old files of the store's own."""
        if not callable(referenced):
            raise TypeError(f"referenced is an async (names) -> set callable, not {type(referenced).__name__}")
        self.root = Path(root)
        self.client_id = Scope.system(client_id).client_id  # validated as a scope's client
        self._referenced = referenced

    async def put(self, scope: Scope, data: bytes, media_type: str) -> BlobRef:
        """Store `data` under a new random name and return its `BlobRef`; the caller commits the row
        after. `media_type` is the row's: the file carries only the bytes."""
        if not isinstance(scope, Scope):
            raise TypeError(f"put takes the caller's Scope, not {type(scope).__name__}")
        if scope.client_id != self.client_id:
            raise ValueError(f"this store holds client {self.client_id!r}'s bytes, not {scope.client_id!r}'s")
        if not isinstance(data, bytes):
            raise TypeError(f"put stores bytes, not {type(data).__name__}")
        name, sha256 = await asyncio.to_thread(self._write, data)
        return BlobRef(name=name, sha256=sha256, size=len(data))

    async def open(self, ref: BlobRef) -> bytes:
        """The exact bytes `ref` names. Raises `ArtifactMissing` when the file is gone (`missing`) or no
        longer has the ref's size and sha256 (`hash_mismatch`)."""
        if not isinstance(ref, BlobRef):
            raise TypeError(f"open takes the BlobRef the store returned, not {type(ref).__name__}")
        ref = BlobRef.model_validate(ref)  # revalidated: a ref built without validation is checked here
        try:
            data, sha256 = await asyncio.to_thread(self._read, ref.name)
        except FileNotFoundError:
            raise ArtifactMissing(ref.name, "missing") from None
        if len(data) != ref.size or sha256 != ref.sha256:
            raise ArtifactMissing(ref.name, "hash_mismatch")
        return data

    async def collect_unreferenced(self, older_than: datetime) -> int:
        """Remove the store's own files (its final names and its temp files) last modified before
        `older_than` that no row of this client names, and return how many were removed. A file a row
        names is kept whatever its age, and so is every file that is not the store's own."""
        if not isinstance(older_than, datetime):
            raise TypeError(f"older_than is an aware datetime, not {type(older_than).__name__}")
        if older_than.utcoffset() is None:
            raise ValueError("older_than is an aware datetime: a naive one has no single instant")
        old = await asyncio.to_thread(self._older_than, older_than.timestamp())
        if not old:
            return 0
        named = await self._referenced(old)
        return await asyncio.to_thread(self._remove, [name for name in old if name not in named])

    async def erase_names(self, names) -> dict:
        """item 10 S9: remove the EXACT frozen names of an erased workspace, verify they are gone.

        Each name must be one of the store's own (a final or a temporary name, `_OWN_NAME`); anything else raises
        `ValueError` and nothing is removed. A name some row of this client still names (a kept shared row; the
        custodians' rows are gone by now) is KEPT and reported, never removed. A name already absent counts as
        absent (a replay, or a write that never reached the disk). A name that is not a regular file or a link
        raises and removes nothing further. Returns `{"removed": n, "absent": n, "kept": [names]}`."""
        clean = sorted({*names})
        for name in clean:
            if not isinstance(name, str) or _OWN_NAME.fullmatch(name) is None:
                raise ValueError("a frozen name is not one of this store's own")
        if not clean:
            return {"removed": 0, "absent": 0, "kept": []}
        named = await self._referenced(clean)
        todo = [name for name in clean if name not in named]
        removed, absent = await asyncio.to_thread(self._erase, todo)
        return {"removed": removed, "absent": absent, "kept": sorted(set(named) & set(clean))}

    def _erase(self, names: list[str]) -> tuple[int, int]:
        removed = absent = 0
        for name in names:
            path = self.root / name
            try:
                info = path.lstat()
            except FileNotFoundError:
                absent += 1
                continue
            if not (stat.S_ISREG(info.st_mode) or stat.S_ISLNK(info.st_mode)):
                raise OSError("a frozen name is not a file")
            path.unlink()
            removed += 1
        if removed:
            fsync_directory(self.root)
        for name in names:
            if os.path.lexists(self.root / name):
                raise OSError("a frozen name is still present after its removal")
        return removed, absent

    # Ported from hermes-agent@0a374d167 utils.py:_atomic_write (L289-329: mkstemp beside the target,
    # write, flush, fsync, replace, fsync the directory; the temp file is removed on any failure,
    # BaseException on purpose), with changes: the target is a new random name (the uuid4 name of
    # gateway/platforms/base.py:_write_cache_file, L656-675, in full), so there is no owner, mode or
    # symlink to carry over, and the directory is created 0700 (_secure_media_cache_dir).
    def _write(self, data: bytes) -> tuple[str, str]:
        sha256 = hashlib.sha256(data).hexdigest()  # here, off the event loop: hashing a large file blocks
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        name = uuid.uuid4().hex
        fd, tmp_path = tempfile.mkstemp(dir=self.root, prefix=TEMP_PREFIX, suffix=TEMP_SUFFIX)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, self.root / name)
            fsync_directory(self.root)
        except BaseException:
            with suppress(OSError):
                os.unlink(tmp_path)
            raise
        return name, sha256

    async def _plan_owned(self, scope: Scope, data: bytes) -> PlannedBlob:
        """allocation only: two new random names and the expected sha256/size; no file, no directory.
        The caller commits its write intent with these exact values before `_write_owned` runs."""
        if not isinstance(scope, Scope):
            raise TypeError(f"an owned plan takes the caller's Scope, not {type(scope).__name__}")
        if scope.client_id != self.client_id:
            raise ValueError(f"this store holds client {self.client_id!r}'s bytes, not {scope.client_id!r}'s")
        if not isinstance(data, bytes):
            raise TypeError(f"an owned plan stores bytes, not {type(data).__name__}")
        sha256 = await asyncio.to_thread(lambda: hashlib.sha256(data).hexdigest())  # off the event loop
        return PlannedBlob(blob_name=uuid.uuid4().hex, temporary_name=f"{TEMP_PREFIX}{uuid.uuid4().hex}{TEMP_SUFFIX}",
                           sha256=sha256, size=len(data))

    # Ported from hermes-agent@0a374d167 utils.py:_atomic_write (L289-329: temp beside the target, write, flush,
    # fsync, publish, fsync the directory; the temp is removed on any failure, BaseException on purpose), with
    # changes from deepagents@4394bcd libs/code/deepagents_code/auth_store.py:save (O_EXCL|0600 temp; a stale
    # leftover of the same temp path is the only exclusive-create conflict, removed first) and
    # libs/talon/deepagents_talon/tool_approvals.py:ApprovalStore._write (os.link publishes a new name without
    # replacing one; the temp is unlinked in `finally`). The names are the committed plan's, never fresh ones.
    def _write_owned(self, plan: PlannedBlob, data: bytes) -> BlobRef:
        """Write exactly `plan` (synchronous; the caller holds the workspace writer and runs this in
        one worker thread). Refuses bytes that differ from the plan before creating anything, never
        replaces an existing final name with other content, and an exact replay returns the same ref."""
        if not isinstance(plan, PlannedBlob):
            raise TypeError(f"an owned write takes its PlannedBlob, not {type(plan).__name__}")
        plan = PlannedBlob(plan.blob_name, plan.temporary_name, plan.sha256, plan.size)  # revalidated
        if not isinstance(data, bytes) or len(data) != plan.size or hashlib.sha256(data).hexdigest() != plan.sha256:
            raise ValueError("the bytes differ from the committed write plan")
        ref = BlobRef(name=plan.blob_name, sha256=plan.sha256, size=plan.size)
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        final, temp = self.root / plan.blob_name, self.root / plan.temporary_name
        if self._holds(final, plan):  # an exact replay: the plan's bytes are already published
            self._drop_own_temp(temp)
            fsync_directory(self.root)
            return ref
        self._drop_own_temp(temp)  # a leftover of THIS plan's interrupted attempt; its name is reserved to it
        fd = os.open(temp, _EXCLUSIVE, 0o600)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(data)
                f.flush()
                os.fsync(f.fileno())
            os.link(temp, final)  # FileExistsError: never replace another identity's final name
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temp)
        fsync_directory(self.root)
        return ref

    @staticmethod
    def _holds(final: Path, plan: PlannedBlob) -> bool:
        try:
            info = final.lstat()
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(info.st_mode) or info.st_size != plan.size:
            raise FileExistsError("the planned final name holds another identity")
        if hashlib.sha256(final.read_bytes()).hexdigest() != plan.sha256:
            raise FileExistsError("the planned final name holds another identity")
        return True

    @staticmethod
    def _drop_own_temp(temp: Path) -> None:
        try:
            info = temp.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISREG(info.st_mode):
            raise FileExistsError("the planned temporary name is not this store's file")
        temp.unlink()

    def _read(self, name: str) -> tuple[bytes, str]:
        data = (self.root / name).read_bytes()
        return data, hashlib.sha256(data).hexdigest()

    # Ported from hermes-agent@0a374d167 gateway/platforms/base.py:_cleanup_cache_dir (L730-740: files
    # whose mtime is before the cutoff), with changes: a file that vanishes or cannot be read is skipped
    # (opencode@aec0b9a packages/opencode/src/tool/truncate.ts:cleanup, L53-66: a failed stat is skipped),
    # and the names go through the rows before anything is removed. Only the store's own names are
    # collected (`_OWN_NAME`, after the same function's `startsWith("tool_")`, L56): a file the store did
    # not write is never listed, so it is never removed, whatever its age.
    def _older_than(self, cutoff: float) -> list[str]:
        old: list[str] = []
        try:
            entries = list(os.scandir(self.root))
        except FileNotFoundError:
            return old  # nothing was ever stored
        for entry in entries:
            if _OWN_NAME.fullmatch(entry.name) is None:
                continue
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    old.append(entry.name)
            except OSError:
                continue
        return old

    def _remove(self, names: list[str]) -> int:
        removed = 0
        for name in names:
            with suppress(OSError):
                (self.root / name).unlink()
                removed += 1
        return removed
