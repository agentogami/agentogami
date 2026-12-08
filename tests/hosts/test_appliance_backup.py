"""The appliance's backups and restores (`hosts/appliance_backup.py`; Docker feature step 8).

PostgreSQL is stood in for here (the real `pg_dump` and `pg_restore` run in `deploy/appliance/check.sh`), so these
tests are about the rules: what is a backup and what is not, what a failed restore leaves behind, and what a person is
told. Each refusal of the step's "proves" column is a case: a name with a path in it is never looked up, a partial file
is never a backup, a restore that fails leaves the agent's own database untouched, and a request is answered once.
"""

from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agentogami.hosts import appliance_backup
from agentogami.hosts.appliance_backup import (BackupError, ask_restore, backups, last_restore, make_backup, named,
                                             prune_owner_backups, restore, restore_asked)

NOW = datetime(2026, 10, 26, 18, 0, 0, tzinfo=timezone.utc)


def volume(tmp_path: Path) -> Path:
    (tmp_path / "backups").mkdir(parents=True, exist_ok=True)
    (tmp_path / "config").mkdir(parents=True, exist_ok=True)
    return tmp_path


def dump(tmp_path: Path, name: str, size: int = 100) -> Path:
    path = tmp_path / "backups" / name
    path.write_bytes(b"PGDMP" + b"x" * (size - 5))
    return path


class Pg:
    """`pg_dump` and `pg_restore` as this test runs them: it records the arguments and answers what it was told."""

    def __init__(self, code: int = 0, problem: str = "", writes: bytes | None = b"PGDMP-dump") -> None:
        self.calls: list[list[str]] = []
        self.code, self.problem, self.writes = code, problem, writes

    def __call__(self, args, timeout=None) -> tuple[int, str]:
        args = list(args)
        self.calls.append(args)
        target = next((a.split("=", 1)[1] for a in args if a.startswith("--file=")), None)
        if target and self.writes is not None:
            Path(target).write_bytes(self.writes)
        return self.code, self.problem


class Psql:
    """`psql` as the supervisor runs it: it keeps a database list, answers the questions `restore` asks, and can refuse
    one statement — which is what PostgreSQL does when something is still connected (`55006`), and what the supervisor
    turns into `SafeMode` (`appliance.py:_psql`)."""

    def __init__(self, fails_on: str | None = None, databases: tuple[str, ...] = ("agentogami",)) -> None:
        self.statements: list[tuple[str, str]] = []
        self.fails_on = fails_on
        self.databases = list(databases)

    def __call__(self, sql: str, database: str) -> str:
        self.statements.append((sql, database))
        if self.fails_on is not None and self.fails_on in sql:
            raise RuntimeError("database is being accessed by other users")  # what _psql raises SafeMode for
        if sql.startswith("CREATE DATABASE"):
            self.databases.append(sql.split('"')[1])
        if sql.startswith("DROP DATABASE IF EXISTS"):
            name = sql.split('"')[1]
            self.databases = [item for item in self.databases if item != name]
        if sql.startswith("ALTER DATABASE"):
            parts = sql.split('"')
            self.databases = [parts[3] if item == parts[1] else item for item in self.databases]
        if sql.startswith("SELECT 1 FROM pg_database"):
            return "1" if sql.split("'")[1] in self.databases else ""
        if sql.startswith("SELECT datname FROM pg_database"):
            return "\n".join(sorted((item for item in self.databases if "_before_" in item), reverse=True))
        return ""


def test_a_backup_is_written_whole_and_named_for_its_time(tmp_path) -> None:
    data = volume(tmp_path)
    pg = Pg()
    made = make_backup(data, Path("/run/agentogami"), run=pg, now=NOW)

    assert made.name == "20261026T180000Z-backup.dump" and made.kind == "owner"
    assert made.bytes == len(b"PGDMP-dump") and (data / "backups" / made.name).exists()
    assert list((data / "backups").glob("*.partial")) == []     # written to a partial file, then put in place
    args = " ".join(pg.calls[0])
    assert "pg_dump" in args and "--format=custom" in args and "-h /run/agentogami" in args
    assert backups(data)[0].name == made.name


def test_a_backup_that_fails_leaves_nothing_behind(tmp_path) -> None:
    data = volume(tmp_path)
    with pytest.raises(BackupError) as refused:
        make_backup(data, Path("/run/agentogami"), run=Pg(code=1, problem="No space left on device"), now=NOW)
    assert "could not be made" in refused.value.message
    assert list((data / "backups").iterdir()) == []             # not even the half-written file


def test_only_the_newest_of_the_owners_backups_are_kept_and_the_supervisors_are_never_touched(tmp_path) -> None:
    data = volume(tmp_path)
    for day in range(1, 8):
        dump(data, f"202610{day:02d}T120000Z-backup.dump")
    dump(data, "20261001T000000Z-from-0040-to-0041.dump")
    dump(data, "notes.txt")

    removed = prune_owner_backups(data, keep=5)
    kept = sorted(path.name for path in (data / "backups").iterdir())
    assert len(removed) == 2 and removed[0].startswith("202610")
    assert "20261001T000000Z-from-0040-to-0041.dump" in kept   # the supervisor's, not ours to prune
    assert "notes.txt" in kept                                  # nor anybody else's file
    assert len([name for name in kept if name.endswith("-backup.dump")]) == 5


def test_a_name_with_a_path_in_it_is_never_looked_up(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    (tmp_path / "secret.dump").write_bytes(b"PGDMP")
    for name in ("../secret.dump", "/etc/passwd", "backups/20261026T120000Z-backup.dump", "notes.txt", ""):
        with pytest.raises(BackupError):
            named(data, name)
    assert named(data, "20261026T120000Z-backup.dump").name == "20261026T120000Z-backup.dump"


def test_a_partial_file_is_not_a_backup(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump.partial")
    assert backups(data) == []
    with pytest.raises(BackupError):
        named(data, "20261026T120000Z-backup.dump.partial")


def test_asking_for_a_restore_names_a_backup_this_volume_has(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    with pytest.raises(BackupError):
        ask_restore(data, "20261026T999999Z-backup.dump")
    assert restore_asked(data) is None

    asked = ask_restore(data, "20261026T120000Z-backup.dump", now=NOW)
    assert asked["backup"] == "20261026T120000Z-backup.dump" and asked["asked_by"] == "owner"
    assert restore_asked(data)["backup"] == asked["backup"]


def test_a_restore_renames_the_new_database_into_place_only_when_it_worked(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    pg, psql, said = Pg(), Psql(), []

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=pg, psql=psql,
                      log=said.append, now=NOW)

    assert outcome["ok"] is True and outcome["backup"] == "20261026T120000Z-backup.dump"
    statements = [sql for sql, _db in psql.statements]
    assert "pg_terminate_backend" in statements[0]      # first of all: nothing of ours may be connected
    made = statements.index('CREATE DATABASE "agentogami_restoring" OWNER agentogami')
    assert statements.index('DROP DATABASE IF EXISTS "agentogami_restoring"') < made
    # The dump goes into its own database; the live one is renamed away only after `pg_restore` finished.
    restored = " ".join(pg.calls[0])
    assert "pg_restore" in restored and "-d agentogami_restoring" in restored and "--exit-on-error" in restored
    # As the agent's own role: `--no-owner` gives every restored table to the role that restores it, and the agent
    # connects as that role alone (the image check's `backup` case: safe mode on "permission denied").
    assert "-U agentogami" in restored and "--no-owner" in restored
    # And without the dump's comments: PostgreSQL's own comment on the `vector` extension is the extension owner's to
    # write, and our schema has no comments (the same case, on "must be owner of extension vector").
    assert "--no-comments" in restored
    assert statements.index('ALTER DATABASE "agentogami" RENAME TO "agentogami_before_20261026T180000Z"') > 2
    assert 'ALTER DATABASE "agentogami_restoring" RENAME TO "agentogami"' in statements
    # Asked and answered: the request is gone, so a restart never restores twice by itself.
    assert restore_asked(data) is None and last_restore(data)["ok"] is True


def test_a_restore_that_fails_leaves_the_agents_own_database_alone(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    pg, psql, said = Pg(code=1, problem="unsupported version"), Psql(), []

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=pg, psql=psql,
                      log=said.append, now=NOW)

    assert outcome["ok"] is False and "kept the database it had" in outcome["reason"]
    statements = [sql for sql, _db in psql.statements]
    assert not any("RENAME TO" in sql for sql in statements)              # the agent's database is as it was
    assert statements[-1].startswith('DROP DATABASE IF EXISTS "agentogami_restoring"')
    assert restore_asked(data) is None                                     # and it is not tried again by itself
    assert last_restore(data)["ok"] is False


def test_a_restore_of_a_backup_that_is_gone_says_so_and_changes_nothing(tmp_path) -> None:
    data = volume(tmp_path)
    psql, said = Psql(), []
    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=said.append, now=NOW)
    assert outcome["ok"] is False and "no backup by that name" in outcome["reason"]
    assert psql.statements == []


def test_the_outcome_is_written_where_the_console_reads_it(tmp_path) -> None:
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=Psql(), log=lambda _l: None,
            now=NOW)
    written = json.loads((data / "config" / "last-restore.json").read_text(encoding="utf-8"))
    assert written["backup"] == "20261026T120000Z-backup.dump" and written["ok"] is True
    assert written["at"].startswith("2026-10-26T18:00:00")


def test_the_two_names_are_the_ones_the_supervisor_and_the_console_use() -> None:
    from agentogami.hosts import appliance, console

    assert appliance_backup.UPGRADE_NAME.pattern == appliance._BACKUP_NAME.pattern == console.BACKUP_NAME
    assert appliance_backup.OWNER_NAME.match("20261026T120000Z-backup.dump")
    assert not appliance_backup.OWNER_NAME.match("20261026T120000Z-backup.dump.partial")


def test_a_dump_that_says_it_worked_and_wrote_nothing_is_not_a_backup(tmp_path) -> None:
    """`pg_dump` exiting 0 with no file, or an empty one, is not a backup: an empty file would be listed as one and
    offered for a restore that could only fail."""
    data = volume(tmp_path)
    for writes in (None, b""):
        with pytest.raises(BackupError) as refused:
            make_backup(data, Path("/run/agentogami"), run=Pg(writes=writes), now=NOW)
        assert "empty" in refused.value.message
        assert list((data / "backups").iterdir()) == []
    assert backups(data) == []


def test_a_second_backup_in_the_same_second_waits_rather_than_failing(tmp_path) -> None:
    """Its own kind of refusal (`BackupBusy`), so the host answers "a backup is being made" (409) and not "the backup
    failed" (500): the caller never reads the message to tell the two apart."""
    data = volume(tmp_path)
    (data / "backups" / f"{NOW.strftime('%Y%m%dT%H%M%SZ')}-backup.dump.partial").write_bytes(b"PGDMP-half")
    pg = Pg()
    with pytest.raises(appliance_backup.BackupBusy):
        make_backup(data, Path("/run/agentogami"), run=pg, now=NOW)
    assert pg.calls == []                                   # no second `pg_dump` over the first one's file
    dump(data, f"{NOW.strftime('%Y%m%dT%H%M%SZ')}-backup.dump")
    with pytest.raises(appliance_backup.BackupBusy):
        make_backup(data, Path("/run/agentogami"), run=pg, now=NOW)
    assert issubclass(appliance_backup.BackupBusy, BackupError)   # a caller that catches BackupError still catches it


# --- the ways a restore can stop half-way (the step 8 review, blocker 1 and majors 2 to 5) --------------------------


def test_a_rename_that_fails_puts_the_agents_own_database_back_and_says_so(tmp_path) -> None:
    """The swap is two renames. If the second one is refused — something is still connected, or the container is
    stopping — the agent's own database has already been renamed away, and an empty one in its place would be the loss
    the staging order exists to prevent. It goes back under its own name, and the outcome says the agent kept it."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    psql, said = Psql(fails_on='ALTER DATABASE "agentogami_restoring" RENAME'), []

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=said.append, now=NOW)

    assert outcome["ok"] is False and "kept the database it had" in outcome["reason"]
    assert "agentogami" in psql.databases                      # back under its own name
    assert [sql for sql, _db in psql.statements if sql.startswith('ALTER DATABASE "agentogami_before_')]
    assert restore_asked(data) is None and last_restore(data)["ok"] is False
    assert any("stopped in its last step" in line for line in said)


def test_a_rename_that_fails_first_leaves_everything_where_it_was(tmp_path) -> None:
    """The first rename refused: nothing has moved, so the agent starts on its own database and the dump is dropped."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    psql = Psql(fails_on='ALTER DATABASE "agentogami" RENAME')

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=lambda _line: None, now=NOW)

    assert outcome["ok"] is False and last_restore(data)["ok"] is False
    assert psql.databases.count("agentogami") == 1 and restore_asked(data) is None


def test_a_stop_during_the_swap_is_recorded_and_still_stops(tmp_path) -> None:
    """A stop is not an error to swallow: the container is going down. The outcome is written first, so the owner is
    told what happened, and then the stop goes on being a stop — with the supervisor's own `Stopped`, which is an
    ordinary `Exception` and is re-raised because the caller names it (the recheck's residual R2)."""
    from agentogami.hosts.appliance import Stopped

    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    (data / "config" / "knowledge-abc123.loaded").write_text('{"loaded": 1}\n')

    class Stopping(Psql):
        """`Supervisor._psql` as it really behaves: the statement runs, and from the moment the stop flag is set
        *every* statement of ours is refused — including the reads that would say what the renames did."""

        def __init__(self) -> None:
            super().__init__()
            self.stopping = False

        def __call__(self, sql: str, database: str) -> str:
            answer = super().__call__(sql, database)    # PostgreSQL ran it, and then the stop arrived
            if 'ALTER DATABASE "agentogami_restoring" RENAME' in sql:
                self.stopping = True
            if self.stopping:
                raise Stopped()
            return answer

    psql = Stopping()
    assert issubclass(Stopped, Exception)              # so it is swallowed unless the caller names it
    with pytest.raises(Stopped):
        restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                log=lambda _line: None, now=NOW, from_request=True, stop_types=(Stopped,),
                # the supervisor's reader that the stop flag does not refuse (`appliance._psql(while_stopping=True)`)
                probe=lambda sql, database: Psql.__call__(psql, sql, database))
    # The statement did go through before the stop, so this restore worked and is recorded as what it is — and the
    # rename was not retried, because a container that is going down must not wait.
    assert last_restore(data)["ok"] is True and restore_asked(data) is None
    assert list((data / "config").glob("knowledge-*.loaded")) == []


def test_the_backends_of_the_host_that_stopped_are_ended_before_the_swap(tmp_path) -> None:
    """A rename is refused while anything is connected. The agent is down by contract, but a backend of the host that
    has just stopped can still be closing, and nothing of ours may be connected at this point."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    psql = Psql()
    restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql, log=lambda _l: None,
            now=NOW)
    statements = [sql for sql, _db in psql.statements]
    ended = next(index for index, sql in enumerate(statements) if "pg_terminate_backend" in sql)
    assert ended < statements.index('ALTER DATABASE "agentogami" RENAME TO "agentogami_before_20261026T180000Z"')
    assert "pid <> pg_backend_pid()" in statements[ended]     # never this connection


def test_a_restore_whose_restart_never_came_is_refused_rather_than_done_later(tmp_path) -> None:
    """A restore happens at the next start, seconds after the ask. A request still here hours later belongs to a
    restart that never came: doing it then would replace conversations the owner has had since, so it is refused and
    recorded, and the console shows why."""
    from datetime import timedelta

    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump", now=NOW)
    psql = Psql()

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=lambda _line: None, now=NOW + timedelta(seconds=appliance_backup.REQUEST_TTL_S + 1),
                      from_request=True)

    assert outcome["ok"] is False and "never came" in outcome["reason"]
    assert psql.statements == [] and restore_asked(data) is None     # nothing touched, and not tried again either
    # Inside the window it is done, because that is the restart the owner asked for.
    ask_restore(data, "20261026T120000Z-backup.dump", now=NOW)
    done = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=Psql(),
                   log=lambda _line: None, now=NOW + timedelta(seconds=appliance_backup.REQUEST_TTL_S - 1),
                   from_request=True)
    assert done["ok"] is True


def test_a_restore_from_the_command_line_is_done_whatever_file_lies_on_the_volume(tmp_path) -> None:
    """`agentogami appliance restore NAME` is the owner at the keyboard now. A stale request from the console does not
    make it fail, and it is not what is being answered either (the recheck's nit N1)."""
    from datetime import timedelta

    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    dump(data, "20261025T120000Z-backup.dump")
    ask_restore(data, "20261025T120000Z-backup.dump", now=NOW)          # the console, hours ago
    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=Psql(),
                      log=lambda _line: None, now=NOW + timedelta(seconds=appliance_backup.REQUEST_TTL_S + 1))
    assert outcome["ok"] is True and outcome["backup"] == "20261026T120000Z-backup.dump"


def test_the_knowledge_markers_of_the_replaced_database_are_dropped_by_every_caller(tmp_path) -> None:
    """The marker says this bundle's knowledge is in the database — the one that has just been replaced. It is
    `restore`'s own step, so the console's restore and `agentogami appliance restore` both get it."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    (data / "config" / "knowledge-abc123.loaded").write_text('{"loaded": 1}\n')
    (data / "config" / "owner-settings.json").write_text("{}")

    restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=Psql(),
            log=lambda _line: None, now=NOW)

    assert list((data / "config").glob("knowledge-*.loaded")) == []
    assert (data / "config" / "owner-settings.json").exists()    # and nothing else in the folder


def test_a_failed_restore_keeps_the_knowledge_markers(tmp_path) -> None:
    """The database was not replaced, so what the markers say is still true."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    (data / "config" / "knowledge-abc123.loaded").write_text('{"loaded": 1}\n')
    restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(code=1, problem="bad dump"),
            psql=Psql(), log=lambda _line: None, now=NOW)
    assert (data / "config" / "knowledge-abc123.loaded").exists()


def test_a_database_a_killed_restore_renamed_away_is_adopted_not_replaced(tmp_path) -> None:
    """A container killed between the two renames leaves no `agentogami` and an `agentogami_before_<stamp>` holding the
    client's data. The next start adopts it; a new empty database in its place would be the silent loss."""
    psql = Psql(databases=("agentogami_before_20261026T180000Z",))
    adopted = appliance_backup.adopt_interrupted_restore(psql, "agentogami", lambda _line: None)
    assert adopted == "agentogami_before_20261026T180000Z" and "agentogami" in psql.databases
    assert appliance_backup.adopt_interrupted_restore(Psql(), "agentogami", lambda _line: None) is None


def test_a_backup_that_would_not_fit_is_refused_before_it_is_started(tmp_path) -> None:
    """A volume that fills takes PostgreSQL down with it, so a dump the volume has no room for is never begun. It is
    its own refusal, because the owner can act on it."""
    data = volume(tmp_path)
    free = shutil.disk_usage(data / "backups").free
    pg = Pg()
    with pytest.raises(appliance_backup.BackupNoRoom):
        make_backup(data, Path("/run/agentogami"), run=pg, now=NOW, database_bytes=free)
    assert pg.calls == [] and list((data / "backups").iterdir()) == []
    made = make_backup(data, Path("/run/agentogami"), run=pg, now=NOW, database_bytes=1)
    assert made.bytes > 0


def test_a_half_written_dump_a_stopped_container_left_is_swept(tmp_path) -> None:
    """One container holds a volume at a time, so at a start every `.partial` is dead weight of the size of a
    database. Nothing else in the folder is touched."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump.partial")
    dump(data, "20261026T130000Z-backup.dump")
    (data / "backups" / "notes.txt").write_text("somebody else's")
    gone = appliance_backup.sweep_partials(data)
    assert gone == ["20261026T120000Z-backup.dump.partial"]
    assert sorted(path.name for path in (data / "backups").iterdir()) == ["20261026T130000Z-backup.dump", "notes.txt"]


def test_pruning_never_removes_the_backup_a_waiting_restore_names(tmp_path) -> None:
    """The restore would then fail for a reason the owner could not see coming."""
    data = volume(tmp_path)
    for day in range(1, 8):
        dump(data, f"202610{day:02d}T120000Z-backup.dump")
    ask_restore(data, "20261001T120000Z-backup.dump")      # the oldest, which pruning would take first
    removed = prune_owner_backups(data, keep=5)
    assert "20261001T120000Z-backup.dump" not in removed
    # It does not take one of the five places either: it is held for the restore that is waiting, and the owner's five
    # newest stay as they are.
    assert (data / "backups" / "20261001T120000Z-backup.dump").exists() and len(removed) == 1
    assert len(list((data / "backups").glob("*-backup.dump"))) == 6


@pytest.mark.parametrize("fails_at", ['ALTER DATABASE "agentogami_restoring" RENAME',
                                      'DROP DATABASE IF EXISTS "agentogami_before_'])
def test_a_swap_that_went_through_is_recorded_as_done_even_when_the_last_step_did_not(tmp_path, fails_at) -> None:
    """The databases are swapped and then the copy they replaced is dropped. A stop that lands after the swap — on the
    rename that has just gone through (`appliance._psql` runs the statement and then sees the stop flag), or on the
    drop — leaves the agent on the restored database: this restore worked, and recording it as failed would send the
    owner looking for data that is already back, and leave the knowledge markers of a database that is gone
    (the recheck's residual R1)."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    (data / "config" / "knowledge-abc123.loaded").write_text('{"loaded": 1}\n')

    class StopsAfterTheSwap(Psql):
        def __call__(self, sql: str, database: str) -> str:
            answer = super().__call__(sql, database)          # PostgreSQL ran it; the stop arrives after
            if sql.startswith(fails_at):
                raise RuntimeError("the container is stopping")
            return answer

    psql = StopsAfterTheSwap()
    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=lambda _line: None, now=NOW, from_request=True)

    assert outcome["ok"] is True and last_restore(data)["ok"] is True
    assert list((data / "config").glob("knowledge-*.loaded")) == []     # loaded again into the restored database
    assert "agentogami" in psql.databases and "agentogami_restoring" not in psql.databases
    assert restore_asked(data) is None


def test_a_rename_refused_once_goes_through_on_the_second_try(tmp_path) -> None:
    """`pg_terminate_backend` only asks a backend to go. A rename straight after can still be refused while the last
    one closes, and a moment later it goes through — so a recoverable race is a restore, not a refusal (nit N3)."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")

    class RefusesOnce(Psql):
        def __init__(self) -> None:
            super().__init__()
            self.refused = 0

        def __call__(self, sql: str, database: str) -> str:
            if sql.startswith('ALTER DATABASE "agentogami" RENAME') and self.refused == 0:
                self.refused += 1
                self.statements.append((sql, database))       # PostgreSQL logged it and refused it
                raise RuntimeError("database is being accessed by other users")
            return super().__call__(sql, database)

    psql = RefusesOnce()
    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=lambda _line: None, now=NOW)
    assert outcome["ok"] is True and psql.refused == 1
    assert len([sql for sql, _db in psql.statements if sql.startswith('ALTER DATABASE "agentogami" RENAME')]) == 2
    assert appliance_backup.RENAME_RETRY_S <= 2              # the pause is a moment, not a wait a start can feel


def test_the_copies_a_restore_left_behind_are_listed_and_never_removed_here(tmp_path) -> None:
    """A copy holds a whole database of the client's data, so nothing removes it to tidy up; the supervisor names it in
    the log at every start so the volume's free space has an explanation (nit N2)."""
    psql = Psql(databases=("agentogami", "agentogami_before_20261025T120000Z", "agentogami_before_20261026T180000Z"))
    assert appliance_backup.renamed_away(psql, "agentogami") == ["agentogami_before_20261026T180000Z",
                                                               "agentogami_before_20261025T120000Z"]
    assert not any(sql.startswith("DROP DATABASE") for sql, _db in psql.statements)
    assert appliance_backup.renamed_away(Psql(), "agentogami") == []


def test_the_database_the_restore_needs_cannot_be_made_and_it_says_so(tmp_path) -> None:
    """The staging database is made before the dump goes into it. A refusal there (a full volume, a template still in
    use) is an answer like any other: the agent keeps its own database, and nothing is left unrecorded with the
    request still armed (the third pass's finding 2)."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    ask_restore(data, "20261026T120000Z-backup.dump")
    pg = Pg()

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=pg,
                      psql=Psql(fails_on='CREATE DATABASE "agentogami_restoring"'), log=lambda _line: None, now=NOW,
                      from_request=True)

    assert outcome["ok"] is False and "kept the database it had" in outcome["reason"]
    assert pg.calls == []                                    # no `pg_restore` over a database that was not made
    assert restore_asked(data) is None and last_restore(data)["ok"] is False


def test_a_staging_database_that_will_not_drop_does_not_change_the_answer(tmp_path) -> None:
    """After a `pg_restore` that failed, the half-restored copy is dropped — and a drop refused while its backend
    closes is tried again, then said in the log. The answer the owner reads was written before any of it."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    said: list[str] = []

    class DropsOnlyBefore(Psql):
        """The first drop (before the staging database is made) works; the one after a failed `pg_restore` is refused
        while the backend that `pg_restore` left is still closing."""

        def __init__(self) -> None:
            super().__init__()
            self.restored = False

        def __call__(self, sql: str, database: str) -> str:
            if self.restored and sql.startswith('DROP DATABASE IF EXISTS "agentogami_restoring"'):
                self.statements.append((sql, database))
                raise RuntimeError("database is being accessed by other users")
            return super().__call__(sql, database)

    psql = DropsOnlyBefore()
    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump",
                      run=lambda *args, **kwargs: (setattr(psql, "restored", True), (1, "unsupported version"))[1],
                      psql=psql, log=said.append, now=NOW)

    assert outcome["ok"] is False and "kept the database it had" in outcome["reason"]
    assert last_restore(data)["ok"] is False                 # written before the tidying up, so it is there
    assert any("could not be dropped" in line for line in said)
    # one before the staging database was made, then the two tries after the dump would not go in
    assert len([sql for sql, _db in psql.statements if sql.startswith('DROP DATABASE IF EXISTS "agentogami_restoring"')]) == 3


def test_a_copy_the_restore_could_not_drop_leaves_the_restore_recorded_as_done(tmp_path) -> None:
    """The copy of the database that was replaced is dropped last, after the outcome is written: a refusal there is
    one line in the log and some disk, never a restore that reads as failed."""
    data = volume(tmp_path)
    dump(data, "20261026T120000Z-backup.dump")
    said: list[str] = []
    psql = Psql(fails_on='DROP DATABASE IF EXISTS "agentogami_before_')

    outcome = restore(data, Path("/run/agentogami"), "20261026T120000Z-backup.dump", run=Pg(), psql=psql,
                      log=said.append, now=NOW)

    assert outcome["ok"] is True and last_restore(data)["ok"] is True
    assert any("could not be dropped" in line for line in said)
    assert "agentogami" in psql.databases


def test_everything_a_restore_leaves_behind_is_listed(tmp_path) -> None:
    """A copy it renamed away and a staging database it did not get to drop are both a whole database of disk, so the
    supervisor names both at every start (the third pass's minor 5)."""
    psql = Psql(databases=("agentogami", "agentogami_before_20261026T180000Z", "agentogami_restoring"))
    assert appliance_backup.left_over_databases(psql, "agentogami") == ["agentogami_before_20261026T180000Z",
                                                                      "agentogami_restoring"]
    assert appliance_backup.left_over_databases(Psql(), "agentogami") == []
