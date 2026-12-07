"""The appliance's backups and restores (Docker feature step 8).

A backup is one file in the volume's `backups/`: `pg_dump --format=custom` of the agent's database — the conversations,
the knowledge index and the records the console reads. Two kinds, told apart by their names, because they are made for
different reasons and pruned by different rules:

| Name | Made by | Why |
|---|---|---|
| `<stamp>-from-<revisions>-to-<revision>.dump` | the supervisor, before it changes the database for a newer image | so an upgrade can be undone (`appliance.py`) |
| `<stamp>-backup.dump` | the owner, from the console or `agentogami appliance backup` | so they can keep a copy of what the agent has recorded |

**What a backup is not.** It is not the volume. The owner's passphrase and API keys (`secrets/owner-access.json`), the
sealed provider keys and their sealing key (`secrets/provider-keys.json`, `provider-keys.key`), the model settings
(`config/model-overlay.json`), the widget's keys and the artifacts folder all live beside the database and are not in
it — which is also why a downloaded backup carries no key of the owner's. Moving an agent to another server is the
volume plus the image, and the runbook says so; a backup alone puts the conversations back into an agent that is
already set up (`handoff/2026-10-26-appliance-step8.md`, the step 8 review's major 6).

**A restore never happens while the agent serves.** The console writes `config/restore.json` and the host stops with
`EXIT_RESTART`; the supervisor reads that file between the two hosts — or at its next start — when the database has no
other connection, and puts the backup back before the agent starts. A request whose restart never came is refused once
it is `REQUEST_TTL_S` old: a restore of today's conversations is not what the owner asked for yesterday. The same
restore from the command line is one container of its own:

    docker run --rm -v <volume>:/data <image> python -m agentogami.hosts.appliance restore <name>

**A restore that fails leaves the agent as it was.** The dump goes into a database of its own; only when `pg_restore`
has finished is the live database renamed away and the restored one renamed into its place. A failure drops the
half-restored copy, says so in `config/last-restore.json`, and the agent starts on the database it already had. The
swap itself is guarded too: a rename that is refused (something still connected, or the container stopping) puts the
agent's own database back under its own name, and a container killed between the two renames is picked up at the next
start (`adopt_interrupted_restore`, which `appliance.py` calls before it would make an empty database). A restore that
worked drops the database it replaced, so a mis-click is not undone by another restore — the console says so before it
asks, and the owner can take a backup first.

**The restored database belongs to the agent.** The staging database is made and the extension installed by the
container's own superuser role, but `pg_restore` runs as the agent's role, so every restored table belongs to it. The
agent connects as that role alone: tables owned by anybody else would be a database it cannot read (found by the image
check's `backup` case, which went into safe mode on `permission denied for table alembic_version`). Restoring as that
role also skips the dump's comments (`--no-comments`): a dump carries PostgreSQL's own comment on the `vector`
extension, which only the extension's owner — the superuser that installed it — may write, and our schema has no
comments of its own (the same case, on `must be owner of extension vector`).

**What a backup does not hold.** The image (the client has the archive it loaded) and the agent bundle inside it, the
artifacts folder (files the agent made, which the console names but does not keep), and nothing of this server beyond
the agent's own data.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

BACKUPS = "backups"
CONFIG = "config"
REQUEST_FILE = "restore.json"
OUTCOME_FILE = "last-restore.json"
LOCK_FILE = ".backup.lock"
OWNER_NAME = re.compile(r"^(\d{8}T\d{6}Z)-backup\.dump$")
UPGRADE_NAME = re.compile(r"^(\d{8}T\d{6}Z)-from-(.+)-to-(.+)\.dump$")   # appliance.py _BACKUP_NAME, kept equal by a test
OWNER_KEPT = 5          # the owner's own backups kept on the volume; the rest are theirs to keep elsewhere
DUMP_TIMEOUT_S = 1800
RESTORE_TIMEOUT_S = 3600
REQUEST_TTL_S = 3600    # a restore is asked for and happens at the next start; an older request is not what is wanted
RENAME_RETRY_S = 0.5    # a rename refused because a backend was still closing: one more try, a moment later
FREE_MARGIN = 256_000_000   # room a dump needs beyond the database's own size, for the cluster's own writes meanwhile
# Every extension the agent's database needs, made in the staging database before the dump goes into it: `pg_restore`
# runs as the agent's role, which may not create one. A test keeps this equal to the supervisor's own list.
EXTENSIONS = ("vector",)


class BackupError(Exception):
    """A refusal with one line for the person."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class BackupNoRoom(BackupError):
    """The volume has no room for the dump. Its own kind, because the owner can act on it: download a backup and
    remove it, or give the agent a bigger volume."""


class BackupBusy(BackupError):
    """A second ask while one backup is being written. Nothing is wrong: the first one is still going, so the caller
    waits rather than being told the backup failed (its own kind, so a caller never reads the message to tell them
    apart)."""


@dataclass(frozen=True)
class Backup:
    name: str
    bytes: int
    taken_at: str                 # `YYYYmmddTHHMMSSZ`, as the file name carries it
    kind: str                     # "owner" or "upgrade"
    from_revision: str | None
    to_revision: str | None

    def as_json(self) -> dict:
        return {"name": self.name, "bytes": self.bytes, "taken_at": self.taken_at, "kind": self.kind,
                "from_revision": self.from_revision, "to_revision": self.to_revision}


Run = Callable[..., Any]


def _stamp(now: datetime | None = None) -> str:
    return (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")


def backup_of(path: Path) -> Backup | None:
    """One file as a backup, or None when it is not one of ours."""
    owner, upgrade = OWNER_NAME.match(path.name), UPGRADE_NAME.match(path.name)
    if not (owner or upgrade) or not path.is_file():
        return None
    size = path.stat().st_size
    if owner:
        return Backup(path.name, size, owner.group(1), "owner", None, None)
    return Backup(path.name, size, upgrade.group(1), "upgrade", upgrade.group(2), upgrade.group(3))


def backups(data: Path) -> list[Backup]:
    """Every backup on the volume, the newest first."""
    folder = Path(data) / BACKUPS
    if not folder.is_dir():
        return []
    found = [backup_of(path) for path in folder.iterdir()]
    return sorted((item for item in found if item is not None), key=lambda item: item.taken_at, reverse=True)


def named(data: Path, name: str) -> Path:
    """The file of a backup this volume holds. A name is a name: nothing with a path in it is looked up."""
    folder = (Path(data) / BACKUPS).resolve()
    if name != Path(name).name or not (OWNER_NAME.match(name) or UPGRADE_NAME.match(name)):
        raise BackupError("that is not the name of a backup")
    path = folder / name
    if not path.is_file() or path.resolve().parent != folder:
        raise BackupError("there is no backup by that name on this server")
    return path


def _sync(path: Path) -> None:
    """`path`'s own bytes (or, for a folder, its entries) on the disk. A rename is not durable by itself: without this
    a power cut can leave a name with no data behind it, which would be listed as a backup and is not one."""
    handle = os.open(path, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def sweep_partials(data: Path) -> list[str]:
    """Half-written dumps left by a container that stopped mid-backup. One container holds a volume at a time
    (`appliance.py` `lock_volume`), so at a start every `.partial` is dead weight of the size of a database."""
    folder = Path(data) / BACKUPS
    gone = []
    for stale in sorted(folder.glob("*.dump.partial")) if folder.is_dir() else []:
        try:
            stale.unlink()
            gone.append(stale.name)
        except OSError:
            pass
    return gone


def make_backup(data: Path, socket_dir: Path, *, run: Run, database: str = "agentogami",
                now: datetime | None = None, keep: int = OWNER_KEPT, database_bytes: int = 0) -> Backup:
    """One `pg_dump` of the agent's database into `backups/`, written whole: a partial file is never a backup. `run`
    is how this process runs a command (the host's thread runner, or the supervisor's step).

    `database_bytes`, when the caller has measured it, is the room the dump may need: a volume that fills takes
    PostgreSQL down with it, so a backup that would not fit is refused before it is started. A custom-format dump is
    compressed, so the database's own size is the safe over-estimate."""
    folder = Path(data) / BACKUPS
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / f"{_stamp(now)}-backup.dump"
    if final.exists() or final.with_name(final.name + ".partial").exists():
        raise BackupBusy("a backup of this second is already being written")
    if database_bytes:
        free = shutil.disk_usage(folder).free
        if free < database_bytes + FREE_MARGIN:
            raise BackupNoRoom("there is not enough room left on the volume for a backup; download and remove one, "
                               "or give the agent a bigger volume")
    partial = final.with_name(final.name + ".partial")
    code, problem = run(["pg_dump", "-h", str(socket_dir), "-d", database, "--format=custom", f"--file={partial}"],
                        timeout=DUMP_TIMEOUT_S)
    if code != 0:
        partial.unlink(missing_ok=True)
        raise BackupError(f"the backup could not be made (the server's log has the reason, often a full disk): {problem}")
    if not partial.is_file() or partial.stat().st_size == 0:
        # A command that said it worked and wrote nothing: an empty file is not a backup, and must never be listed as one.
        partial.unlink(missing_ok=True)
        raise BackupError("the backup was empty, so it was not kept")
    _sync(partial)                        # the dump's own bytes, before the name that promises them
    os.replace(partial, final)
    _sync(folder)
    made = backup_of(final)
    if made is None:                      # unreachable: the name is ours
        raise BackupError("the backup was written under a name this server does not know")
    prune_owner_backups(data, keep)
    return made


def prune_owner_backups(data: Path, keep: int = OWNER_KEPT) -> list[str]:
    """Keep the newest `keep` of the owner's own backups. An upgrade's backup is the supervisor's and is never touched
    here, and neither is any other file in the folder, nor the one a waiting restore names."""
    folder = Path(data) / BACKUPS
    asked = (restore_asked(data) or {}).get("backup")
    mine = [item for item in backups(data) if item.kind == "owner" and item.name != asked]
    removed = []
    for item in mine[keep:]:
        try:
            (folder / item.name).unlink()
            removed.append(item.name)
        except OSError:
            pass
    return removed


# --- the restore a person asks for ---------------------------------------------------------------------------------


def ask_restore(data: Path, name: str, *, asked_by: str = "owner", now: datetime | None = None) -> dict:
    """Write the request the supervisor reads at its next start. The backup must be on this volume now, so a person is
    told at once when it is not."""
    named(data, name)
    folder = Path(data) / CONFIG
    folder.mkdir(parents=True, exist_ok=True)
    asked = {"schema": 1, "backup": name, "asked_by": asked_by, "asked_at": (now or datetime.now(timezone.utc)).isoformat()}
    _write_whole(folder / REQUEST_FILE, json.dumps(asked, indent=1) + "\n")
    return asked


def restore_asked(data: Path) -> dict | None:
    return _read_json(Path(data) / CONFIG / REQUEST_FILE)


def _too_old(asked: dict, now: datetime | None = None) -> bool:
    """A restore happens at the next start, which follows the ask by seconds. A request still here hours later is one
    whose restart never came, so it is not what the owner wants done to today's conversations: it is refused and
    recorded, and the owner can ask again from the console."""
    try:
        when = datetime.fromisoformat(str(asked.get("asked_at")))
    except (TypeError, ValueError):
        return True
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return ((now or datetime.now(timezone.utc)) - when).total_seconds() > REQUEST_TTL_S


def last_restore(data: Path) -> dict | None:
    return _read_json(Path(data) / CONFIG / OUTCOME_FILE)


def _read_json(path: Path) -> dict | None:
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return found if isinstance(found, dict) else None


def _write_whole(path: Path, text: str) -> None:
    partial = path.with_name(path.name + ".partial")
    partial.write_text(text, encoding="utf-8")
    _sync(partial)
    os.replace(partial, path)
    _sync(path.parent)


def restore(data: Path, socket_dir: Path, name: str, *, run: Run, database: str = "agentogami", role: str = "agentogami",
            psql: Callable[[str, str], Any], log: Callable[[str], None], now: datetime | None = None,
            from_request: bool = False, stop_types: tuple[type[BaseException], ...] = (),
            probe: Callable[[str, str], Any] | None = None) -> dict:
    """Put a backup back, with no other connection to the database (the supervisor, before the agent starts).

    The dump is restored into a database of its own and only then renamed into place, so a restore that fails leaves
    the agent's own database exactly as it was. Every way out writes the outcome to `config/last-restore.json` and
    answers the request, including a swap that fails half-way: the agent's own database is put back under its name and
    the agent starts on it. Returns the outcome, which the console shows.

    `from_request` says this call answers `config/restore.json` (the supervisor), so a request whose restart never came
    is refused; a name given at the command line is the owner at the keyboard now. `stop_types` are the kinds of stop
    the caller wants re-raised once the outcome is written: the supervisor's `Stopped`, which is an ordinary
    `Exception` and would otherwise be swallowed here. `probe` is a reader that answers even then — the supervisor's
    `_psql` refuses every statement once the stop flag is set, and what is recorded here has to be read from the
    cluster, not guessed (`appliance.py` passes one that does not look at that flag).
    """
    stamp = _stamp(now)
    outcome: dict[str, Any] = {"schema": 1, "backup": name, "at": (now or datetime.now(timezone.utc)).isoformat()}
    # Only a request this call is answering can be stale. A restore named at the command line is the owner at the
    # keyboard now, whatever file is lying on the volume.
    asked = (restore_asked(data) or {}) if from_request else {}
    if asked and _too_old(asked, now):
        log(f"the restore of {name} was asked for at {asked.get('asked_at')} and the restart never came; it is not "
            "done now, and the owner can ask again")
        return _done(data, {**outcome, "ok": False,
                            "reason": "the restart that was to put this backup back never came, so it was not put "
                                      "back; ask again if you still want it"})
    try:
        path = named(data, name)
    except BackupError as refused:
        return _done(data, {**outcome, "ok": False, "reason": refused.message})
    staging = f"{database}_restoring"
    kept = f"{database}_before_{stamp}"
    log(f"restoring the backup {name}")
    probe = probe or psql          # the reads that decide what is recorded; they must answer during a stop too

    def finished() -> dict:
        """The restore worked: this bundle's knowledge is loaded again into the database that is now the agent's, and
        the outcome says so. It touches no database, so it still works when every statement is refused."""
        forget_knowledge_markers(data, log)
        return _done(data, {**outcome, "ok": True})

    def kept_it(why: str, broke: BaseException | None = None) -> dict:
        """The agent kept the database it had. Recorded before anything else, so no way out of this function is
        silent; a stop is re-raised once that is written."""
        answer = _done(data, {**outcome, "ok": False, "reason": why})
        if broke is not None and _is_stop(broke, stop_types):
            raise broke
        return answer

    try:
        # Before anything else: a backend of the host that has just stopped can still be closing, and it blocks the
        # drop, the create and both renames alike.
        psql(f"SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname IN ('{database}', '{staging}') "
             "AND pid <> pg_backend_pid()", "postgres")
        _drop(psql, staging, log, stop_types=stop_types, must=True)
        psql(f'CREATE DATABASE "{staging}" OWNER {role}', "postgres")
        for extension in EXTENSIONS:
            psql(f'CREATE EXTENSION IF NOT EXISTS {extension} WITH SCHEMA public', staging)
    except BaseException as broke:      # noqa: BLE001 - every way out of a restore is recorded
        log(f"the database for the restore could not be made ({type(broke).__name__}); the agent keeps its own")
        return kept_it("the backup could not be put back, so the agent kept the database it had", broke)
    # As the agent's own role, so the restored tables belong to it exactly as the migrations' do: `--no-owner` makes
    # every object belong to the role that restores it, and the agent connects as `role` and nothing else.
    code, problem = run(["pg_restore", "-h", str(socket_dir), "-U", role, "-d", staging, "--no-owner",
                         "--no-privileges", "--no-comments", "--exit-on-error", str(path)],
                        timeout=RESTORE_TIMEOUT_S)
    if code != 0:
        log(f"the restore failed; the agent keeps the database it had: {problem}")
        answer = kept_it("the backup could not be put back, so the agent kept the database it had")
        _drop(psql, staging, log, stop_types=stop_types)   # the half-restored copy, after the answer is written
        return answer
    try:
        _rename(psql, database, kept, stop_types=stop_types)
        _rename(psql, staging, database, stop_types=stop_types)
    except BaseException as broke:      # noqa: BLE001 - every way out of the swap is answered, a stop included
        where = _where_the_swap_stopped(probe, database, staging, kept, log)
        log(f"the restore stopped in its last step: {type(broke).__name__}; {where}")
        if where == SWAP_DONE:
            # The databases were swapped and only the tidying up was missed: the agent has the restored database, so
            # this restore worked, and recording it as failed would be the one lie that matters here.
            answer = finished()
            if _is_stop(broke, stop_types):
                raise
            return answer
        return kept_it("the backup could not be put in place, so the agent kept the database it had"
                       if where in (SWAP_UNCHANGED, SWAP_PUT_BACK) else
                       "the restore stopped half-way; the container log says what to do", broke)
    log(f"the backup {name} is now the agent's database")
    answer = finished()                 # recorded before the tidying up, which cannot unmake it
    _drop(psql, kept, log, stop_types=stop_types)
    return answer


def _is_stop(broke: BaseException, stop_types: tuple[type[BaseException], ...]) -> bool:
    """Whether this is a stop, which is re-raised once the outcome is written: the caller's own kinds, and always
    anything that is not an ordinary `Exception` (a signal, an exit)."""
    return isinstance(broke, stop_types) or not isinstance(broke, Exception)


def _drop(psql: Callable[[str, str], Any], database: str, log: Callable[[str], None], *,
          stop_types: tuple[type[BaseException], ...] = (), must: bool = False) -> bool:
    """Drop a database of ours, with a second try (a backend that is still closing refuses it). `must` is for the one
    place a refusal has to stop the restore — the staging database that is about to be made; everywhere else this is
    the tidying up after an answer that is already written, so it says so and returns."""
    try:
        psql(f'DROP DATABASE IF EXISTS "{database}"', "postgres")
        return True
    except BaseException as broke:
        if _is_stop(broke, stop_types) or must:
            raise
        time.sleep(RENAME_RETRY_S)
    try:
        psql(f'DROP DATABASE IF EXISTS "{database}"', "postgres")
        return True
    except BaseException as broke:
        if _is_stop(broke, stop_types):
            raise
        log(f"the database {database} could not be dropped ({type(broke).__name__}); it is still on this volume and "
            "holds the room of a whole database")
        return False


def _rename(psql: Callable[[str, str], Any], frm: str, to: str, *, pause: float = RENAME_RETRY_S,
            stop_types: tuple[type[BaseException], ...] = ()) -> None:
    """One rename, with a second try. `pg_terminate_backend` only asks a backend to go, so a rename straight after it
    can still be refused while the last one closes; a moment later it goes through. A stop is never retried: the
    container is going down, and this must not wait."""
    try:
        psql(f'ALTER DATABASE "{frm}" RENAME TO "{to}"', "postgres")
    except BaseException as broke:
        if _is_stop(broke, stop_types):
            raise
        time.sleep(pause)
        psql(f'ALTER DATABASE "{frm}" RENAME TO "{to}"', "postgres")


SWAP_DONE = "the databases were swapped; only the tidying up was missed"
SWAP_UNCHANGED = "nothing was moved, so the agent has the database it had"
SWAP_PUT_BACK = "the agent's own database is back under its own name"


def _where_the_swap_stopped(psql: Callable[[str, str], Any], database: str, staging: str, kept: str,
                            log: Callable[[str], None]) -> str:
    """What the two renames actually did, read from the cluster rather than guessed, and the agent's own database put
    back under its own name when the first rename is what went through. Nothing is dropped here — a database with the
    client's data in it is never removed to tidy up."""
    try:
        here = _exists(psql, database)
        if here and not _exists(psql, staging) and _exists(psql, kept):
            return SWAP_DONE
        if here:
            return SWAP_UNCHANGED
        if not _exists(psql, kept):
            return f"the agent's database is neither under its own name nor under {kept}; the log has the steps"
        _rename(psql, kept, database)
        return SWAP_PUT_BACK
    except BaseException:                # noqa: BLE001 - the first failure is what is reported, never this one
        log(f"the agent's database could not be put back under its own name; it is {kept}")
        return f"the agent's database is still {kept}"


def _exists(psql: Callable[[str, str], Any], database: str) -> bool:
    return str(psql(f"SELECT 1 FROM pg_database WHERE datname = '{database}'", "postgres") or "").strip() == "1"


def renamed_away(psql: Callable[[str, str], Any], database: str) -> list[str]:
    """The copies a restore renamed away and never came back to drop, newest first (`<database>_before_<stamp>`)."""
    like = database.replace("_", r"\_")      # `_` is a wildcard in LIKE, and the name has two of them
    rows = str(psql(f"SELECT datname FROM pg_database WHERE datname LIKE '{like}\\_before\\_%' ORDER BY datname "
                    "DESC", "postgres") or "")
    return [line.strip() for line in rows.splitlines() if line.strip()]


def left_over_databases(psql: Callable[[str, str], Any], database: str) -> list[str]:
    """Every database of ours that is not the agent's own: the copies a restore renamed away, and a staging database a
    restore did not get to drop. Each holds the room of a whole database, and none of them is removed by itself."""
    staging = f"{database}_restoring"
    return renamed_away(psql, database) + ([staging] if _exists(psql, staging) else [])


def adopt_interrupted_restore(psql: Callable[[str, str], Any], database: str, log: Callable[[str], None]) -> str | None:
    """The database a restore renamed away and never renamed back, when `database` itself is gone: a container killed
    between the two renames of `restore()`. The newest one is the agent's own data, and an empty new database in its
    place would be a silent loss. Returns the name adopted, or None when there is nothing to adopt."""
    orphan = next(iter(renamed_away(psql, database)), None)
    if orphan is None:
        return None
    log(f"a restore was interrupted: {orphan} is the agent's own database and is put back under its own name")
    _rename(psql, orphan, database)
    return orphan


def forget_knowledge_markers(data: Path, log: Callable[[str], None] = lambda _line: None) -> list[str]:
    """The "knowledge loaded" markers of the database that has just been replaced (`appliance.py` `_load_knowledge`
    writes one per bundle). The restored dump can be from before this bundle's knowledge was loaded, and the loader
    replaces a source whole, so loading it again is a refresh, never a duplicate."""
    gone = []
    for marker in sorted((Path(data) / CONFIG).glob("knowledge-*.loaded")):
        try:
            marker.unlink()
            gone.append(marker.name)
        except OSError:
            pass
    if gone:
        log("the knowledge is loaded again for this bundle: the database it was loaded into has been replaced")
    return gone


def _done(data: Path, outcome: dict) -> dict:
    folder = Path(data) / CONFIG
    folder.mkdir(parents=True, exist_ok=True)
    _write_whole(folder / OUTCOME_FILE, json.dumps(outcome, indent=1) + "\n")
    (folder / REQUEST_FILE).unlink(missing_ok=True)   # asked and answered: a restore never happens twice by itself
    return outcome


def copy_out(data: Path, name: str, target: Path) -> Path:
    """A backup copied to `target` (the command line's way of taking one off the volume)."""
    source = named(data, name)
    target = Path(target)
    destination = target / name if target.is_dir() else target
    shutil.copyfile(source, destination)
    return destination


__all__ = ["BACKUPS", "Backup", "BackupBusy", "BackupError", "BackupNoRoom", "EXTENSIONS", "OWNER_KEPT", "OWNER_NAME",
           "REQUEST_TTL_S", "UPGRADE_NAME", "adopt_interrupted_restore", "ask_restore", "backup_of", "backups",
           "copy_out", "forget_knowledge_markers", "last_restore", "make_backup", "named", "prune_owner_backups",
           "left_over_databases", "renamed_away", "RENAME_RETRY_S",
           "restore", "restore_asked", "sweep_partials"]
