"""The agent appliance's supervisor (`hosts/appliance.py`; Docker feature step 1, design doc "one container, one port,
one UI", section "Inside the container"; step 0: docs/refactor/handoff/2026-10-26-appliance-spike.md).

Every start step runs through a fake process table here, so no PostgreSQL, Docker or model is needed: the image's own
fault checks (`deploy/appliance/check.sh`) run the same cases against real processes. Each attack case asserts the
refusal and that nothing ran after it.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest
import yaml

from agentogami.hosts import appliance
from agentogami.hosts.appliance import (
    ApplianceRefused,
    ApplianceSettings,
    Finished,
    RealProcesses,
    SafeMode,
    Supervisor,
    claim_volume,
    lock_volume,
    prune_backups,
    read_agent,
    safe_mode_server,
)
from agentogami.hosts import refusals, settings as host_settings
from agentogami.kernel.state.migrate import alembic_config, head_revision

HEAD = head_revision()


def image_revisions() -> str:
    from alembic.script import ScriptDirectory

    scripts = ScriptDirectory.from_config(alembic_config())
    return json.dumps({"head": scripts.get_current_head(), "known": [r.revision for r in scripts.walk_revisions()]})


# --- fakes ---------------------------------------------------------------------------------------------------------


class FakeChild:
    """A long-running child (PostgreSQL, the host, the stand-in gateway). It keeps running until a signal in
    `exits_on` arrives or `kill()`, unless the script gives it an exit `code` at once."""

    def __init__(self, label: str, script: dict) -> None:
        self.label = label
        self.code: int | None = script.get("code")
        self.exits_on = script.get("exits_on", {signal.SIGTERM, signal.SIGINT})
        self.last_line = script.get("last_line", "")
        self.signals: list[int] = []
        self.waits: list[float] = []
        self.killed = False
        self.group_killed = 0

    def poll(self) -> int | None:
        return self.code

    def send_signal(self, sig: int) -> None:
        self.signals.append(sig)
        if sig in self.exits_on:
            self.code = -sig

    def wait(self, timeout: float) -> int:
        self.waits.append(timeout)
        if self.code is None:
            raise subprocess.TimeoutExpired(self.label, timeout)
        return self.code

    def kill(self) -> None:
        self.killed = True
        self.code = -signal.SIGKILL

    def kill_group(self) -> None:
        self.group_killed += 1

    def refusal(self) -> str:
        return self.last_line


class FakeProcesses:
    """Records every command and child. `results[label]` scripts a one-shot command (a `Finished` or a function of
    its args); `spawns[label]` scripts the children spawned under that label, in order."""

    def __init__(self, *, revision: str | None = None, results: dict | None = None,
                 spawns: dict | None = None) -> None:
        self.revision = revision
        self.results = dict(results or {})
        self.spawns = {label: list(scripts) for label, scripts in (spawns or {}).items()}
        self.calls: list[tuple[str, list[str]]] = []
        self.envs: dict[str, dict[str, str] | None] = {}
        self.timeouts: dict[str, float | None] = {}
        self.databases: set[str] = set()
        self.roles: set[str] = set()
        self.children: dict[str, list[FakeChild]] = {}

    @property
    def labels(self) -> list[str]:
        return [label for label, _ in self.calls if label not in ("psql", "pg_isready", "revisions")]

    def run(self, args, *, env=None, label: str, stopping: threading.Event, timeout: float | None = None) -> Finished:
        self.calls.append((label, list(args)))
        self.envs[label] = env
        self.timeouts[label] = timeout
        scripted = self.results.get(label)
        if callable(scripted):
            scripted = scripted(list(args))
        if scripted is not None:
            return scripted
        if label == "revisions":
            return Finished(0, image_revisions() + "\n", "")
        if label == "initdb":
            folder = Path(args[args.index("-D") + 1])
            folder.mkdir(parents=True)
            (folder / "PG_VERSION").write_text("16\n")
            (folder / "pg_hba.conf").write_text("host all all 0.0.0.0/0 trust\n")  # initdb's own, replaced
        if label == "psql":
            sql = args[-1]
            # The database list this cluster would have: what has been created and renamed here, so a start that
            # creates the agent's database, and a restore that renames one away, are each what they are.
            if sql.startswith("CREATE DATABASE"):
                self.databases.add(sql.split('"')[1] if '"' in sql else sql.split()[2])
            if sql.startswith("CREATE ROLE"):
                self.roles.add(sql.split()[2])
            if sql.startswith("DROP DATABASE IF EXISTS"):
                self.databases.discard(sql.split('"')[1])
            if sql.startswith("ALTER DATABASE") and "RENAME TO" in sql:
                parts = sql.split('"')
                self.databases.discard(parts[1])
                self.databases.add(parts[3])
            if sql.startswith("SELECT 1 FROM pg_database"):
                return Finished(0, "1\n" if sql.split("'")[1] in self.databases else "", "")
            if sql.startswith("SELECT 1 FROM pg_roles"):
                return Finished(0, "1\n" if sql.split("'")[1] in self.roles else "", "")
            if sql.startswith("SELECT datname FROM pg_database"):
                return Finished(0, "\n".join(sorted((name for name in self.databases if "_before_" in name),
                                                    reverse=True)), "")
            if sql.startswith("SELECT pg_database_size"):
                return Finished(0, "1048576\n", "")
            if "to_regclass" in sql:
                return Finished(0, "t\n" if self.revision is not None else "f\n", "")
            if "FROM alembic_version" in sql:
                return Finished(0, f"{self.revision}\n", "")
        if label == "pg_dump":
            Path(next(a for a in args if a.startswith("--file=")).split("=", 1)[1]).write_bytes(b"PGDMP")
        if label == "knowledge load":
            return Finished(0, '{"loaded": 1}\n', "")
        return Finished(0, "", "")

    def spawn(self, args, *, env=None, label: str, capture: bool = False, own_group: bool = False) -> FakeChild:
        self.calls.append((label, list(args)))
        self.envs[label] = env
        scripts = self.spawns.get(label) or []
        child = FakeChild(label, scripts.pop(0) if scripts else {})
        self.children.setdefault(label, []).append(child)
        return child


class Waits:
    """The supervisor's wait: records each delay and never sleeps; `stop_after` calls it reports a stop."""

    def __init__(self, stop_after: int | None = None) -> None:
        self.delays: list[float] = []
        self.stop_after = stop_after

    def __call__(self, seconds: float) -> bool:
        self.delays.append(seconds)
        return self.stop_after is not None and len(self.delays) >= self.stop_after


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


# --- helpers -------------------------------------------------------------------------------------------------------


def make_agent(folder: Path, *, name: str = "bakery-answers", day_budget: str | None = None,
               knowledge: bool = False, channels: tuple[str, ...] = (), dev_delivery: dict | None = None) -> Path:
    (folder / "deploy").mkdir(parents=True)
    spec = {"name": name, "version": "abc123", "budget": {"currency": "USD", "mode": "brake",
                                                          "per_deployment_day": day_budget, "per_run": "0.10"}}
    (folder / "agent.yaml").write_text(yaml.safe_dump(spec), encoding="utf-8")
    deploy = {"environment": "prod", "providers": {"main": {"wire": "anthropic", "api_key": {"secret": "main_key"}}},
              **({"channels": list(channels)} if channels else {})}
    (folder / "deploy" / "prod.yaml").write_text(yaml.safe_dump(deploy), encoding="utf-8")
    if dev_delivery is not None:
        (folder / "deploy" / "dev.delivery.yaml").write_text(yaml.safe_dump(dev_delivery), encoding="utf-8")
    if knowledge:
        (folder / "knowledge" / "client-knowledge").mkdir(parents=True)
        (folder / "knowledge" / "client-knowledge" / "chunks.jsonl").write_text('{"text": "open 8-18"}\n')
    return folder


def environ(tmp_path: Path, **extra: str) -> dict[str, str]:
    agent = tmp_path / "agent"
    if not agent.exists():
        make_agent(agent, day_budget="20.00")
    for folder in ("data", "run"):
        (tmp_path / folder).mkdir(exist_ok=True)
    return {"APPLIANCE_DATA": str(tmp_path / "data"), "APPLIANCE_RUN": str(tmp_path / "run"),
            "APPLIANCE_AGENT": str(agent), "AGENTOGAMI_ENV": "prod", "AGENTOGAMI_BIND": "127.0.0.1",
            "AGENTOGAMI_PORT": "8080", "PATH": "/usr/bin", **extra}


def supervisor(tmp_path: Path, processes: FakeProcesses, *, waits: Waits | None = None, clock: Clock | None = None,
               **extra: str) -> tuple[Supervisor, dict]:
    settings = ApplianceSettings.from_env(environ(tmp_path, **extra))
    record = claim_volume(settings.data, read_agent(settings.agent))
    return Supervisor(settings, processes, wait=waits or Waits(), clock=clock or Clock()), record


# --- the volume: one container, one agent --------------------------------------------------------------------------


def test_a_second_container_on_the_same_volume_is_refused_before_anything_runs(tmp_path, capsys) -> None:
    env = environ(tmp_path)
    held = lock_volume(Path(env["APPLIANCE_DATA"]))
    processes = FakeProcesses()
    try:
        assert appliance.main(env, processes=processes, wait=Waits(stop_after=3), clock=Clock()) == 2
    finally:
        held.close()
    assert processes.calls == []  # no database, no migration (contract or not), no host
    assert "another container is using this data volume" in capsys.readouterr().err
    assert not (tmp_path / "data" / "appliance.json").exists()


def test_a_volume_made_for_another_agent_is_refused_and_left_unchanged(tmp_path, capsys) -> None:
    env = environ(tmp_path)
    claim_volume(Path(env["APPLIANCE_DATA"]), appliance.AgentIdentity("someone-elses-agent", "v1"))
    before = (tmp_path / "data" / "appliance.json").read_bytes()
    processes = FakeProcesses()
    assert appliance.main(env, processes=processes, wait=Waits(stop_after=3), clock=Clock()) == 2
    assert processes.calls == []
    assert (tmp_path / "data" / "appliance.json").read_bytes() == before
    assert "belongs to another agent" in capsys.readouterr().err


def test_an_unreadable_volume_record_is_refused_never_overwritten(tmp_path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "appliance.json").write_text("{not json")
    with pytest.raises(ApplianceRefused, match="cannot be read"):
        claim_volume(data, appliance.AgentIdentity("bakery-answers", "v1"))
    assert (data / "appliance.json").read_text() == "{not json"


def test_a_volume_with_other_data_and_no_record_is_refused(tmp_path) -> None:
    data = tmp_path / "data"
    (data / "pg").mkdir(parents=True)  # a database folder this appliance did not make
    with pytest.raises(ApplianceRefused, match="not empty"):
        claim_volume(data, appliance.AgentIdentity("bakery-answers", "v1"))
    assert not (data / "appliance.json").exists()


def test_the_volume_record_is_written_whole_and_a_kill_mid_write_is_harmless(tmp_path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / ".appliance.json.tmp").write_text('{"agent": "half')  # a kill during the first claim's write
    (data / "lost+found").mkdir()  # a fresh file system's own folder
    record = claim_volume(data, appliance.AgentIdentity("Bakery Answers!", "v1"))
    assert record["agent"] == "Bakery Answers!" and record["client_id"] == "bakery-answers"
    assert json.loads((data / "appliance.json").read_text())["agent_version"] == "v1"
    assert not (data / ".appliance.json.tmp").exists()
    assert {p.name for p in data.iterdir()} >= {"artifacts", "backups", "config", "logs"}


def test_a_read_only_volume_is_refused_with_its_reason(tmp_path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    data.chmod(0o500)  # the tests never run as root, which could still write
    try:
        with pytest.raises(ApplianceRefused, match="not writable"):
            lock_volume(data)
    finally:
        data.chmod(0o700)
    assert list(data.iterdir()) == []


# --- the database: socket only, crash-safe first start -------------------------------------------------------------


def test_an_interrupted_first_start_rebuilds_the_database_folder(tmp_path) -> None:
    processes = FakeProcesses()
    sup, record = supervisor(tmp_path, processes)
    leftover = tmp_path / "data" / "pg.new"
    leftover.mkdir()
    (leftover / "PG_VERSION").write_text("16\n")  # initdb was killed after it wrote this
    sup.start(record)
    pg = tmp_path / "data" / "pg"
    assert (pg / "PG_VERSION").exists() and not leftover.exists()
    assert processes.labels[:2] == ["initdb", "postgres"]


def test_the_database_has_no_tcp_listener_no_password_and_no_jit(tmp_path) -> None:
    processes = FakeProcesses()
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    hba = (tmp_path / "data" / "pg" / "pg_hba.conf").read_text()
    assert [line for line in hba.splitlines() if line and not line.startswith("#")] == [
        "local all all peer map=appliance"]  # initdb's `host ... trust` line is gone
    postgres = next(a for label, a in processes.calls if label == "postgres")
    assert "listen_addresses=" in postgres and "jit=off" in postgres and "unix_socket_permissions=0700" in postgres
    assert f"unix_socket_directories={tmp_path / 'run'}" in postgres
    url = processes.envs["host"]["AGENTOGAMI_DATABASE_URL"]
    assert url == f"postgresql+psycopg://agentogami@/agentogami?host={tmp_path / 'run'}"
    assert ":" not in url.split("//")[1].split("@")[0]  # no password


def test_a_second_start_reuses_the_database_and_rewrites_its_login_files(tmp_path) -> None:
    first = FakeProcesses()
    sup, record = supervisor(tmp_path, first)
    sup.start(record)
    sup.shutdown()
    (tmp_path / "data" / "pg" / "pg_hba.conf").write_text("host all all 0.0.0.0/0 trust\n")  # tampered
    second = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, second)
    sup.start(record)
    assert "initdb" not in second.labels
    assert "trust" not in (tmp_path / "data" / "pg" / "pg_hba.conf").read_text()


def test_a_database_that_stops_while_starting_goes_to_safe_mode(tmp_path) -> None:
    processes = FakeProcesses(spawns={"postgres": [{"code": 1}]},
                              results={"pg_isready": Finished(2, "", "")})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode, match="database stopped while starting"):
        sup.start(record)
    assert "host" not in processes.labels


# --- migrations: only when behind, backed up first, never a newer volume ------------------------------------------


def test_migrations_are_skipped_when_the_database_is_at_the_image_head(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert processes.labels == ["initdb", "postgres", "host"]


def test_a_fresh_database_is_migrated_without_a_backup(tmp_path) -> None:
    processes = FakeProcesses(revision=None)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert processes.labels == ["initdb", "postgres", "migrate (contract)", "host"]
    contract = dict(processes.calls)["migrate (contract)"]
    assert contract[-3:] == ["--env", "prod", "--contract"]


def test_a_database_behind_the_image_is_backed_up_before_any_migration(tmp_path) -> None:
    behind = "0040"
    processes = FakeProcesses(revision=behind)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert processes.labels == ["initdb", "postgres", "pg_dump", "migrate (contract)", "host"]
    dumps = sorted((tmp_path / "data" / "backups").iterdir())
    assert len(dumps) == 1 and dumps[0].name.endswith(f"-from-{behind}-to-{HEAD}.dump")
    assert dumps[0].read_bytes() == b"PGDMP"


def test_a_failed_backup_stops_the_upgrade_and_leaves_no_partial_file(tmp_path) -> None:
    def failing_dump(args):
        Path(next(a for a in args if a.startswith("--file=")).split("=", 1)[1]).write_bytes(b"PGD")
        return Finished(1, "", "pg_dump: error: disk full")

    processes = FakeProcesses(revision="0040", results={"pg_dump": failing_dump})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode, match="backup .* failed, so the database was not upgraded"):
        sup.start(record)
    assert "migrate (contract)" not in processes.labels and "host" not in processes.labels
    assert list((tmp_path / "data" / "backups").iterdir()) == []


def test_a_database_from_a_newer_image_is_never_touched(tmp_path) -> None:
    processes = FakeProcesses(revision="9999")
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode, match="newer version"):
        sup.start(record)
    assert processes.labels == ["initdb", "postgres"]  # no backup, no migration, no host


def test_a_refused_upgrade_runs_only_the_atomic_contract_step_and_says_why(tmp_path) -> None:
    # Review I1: an expand step on its own commits, and the older image then refuses the volume as "newer". Only
    # `migrate --contract` runs, one transaction for every pending revision (tests/hosts/test_contract_migration.py:
    # "Refusal must roll back even the expand that precedes the blocked contract").
    why = ("contract migration refused: older release or unknown origin: 2 pending approval(s); "
           "stop older deployments and prevent restart/traffic before retrying")
    processes = FakeProcesses(revision="0040",
                              results={"migrate (contract)": Finished(2, "", f"agentogami migrate: {why}\n")})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode) as refused:
        sup.start(record)
    assert why in refused.value.reason and "the database is as it was" in refused.value.reason
    assert processes.labels == ["initdb", "postgres", "pg_dump", "migrate (contract)"]
    assert "migrate (expand)" not in dict(processes.calls)


def test_a_migration_crash_shows_no_raw_error_text(tmp_path) -> None:
    secret_looking = "psycopg.OperationalError: connection to server at 10.0.0.9 failed: password=hunter2"
    processes = FakeProcesses(revision=None,
                              results={"migrate (contract)": Finished(1, "", f"Traceback ...\n{secret_looking}\n")})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode) as failed:
        sup.start(record)
    assert "hunter2" not in failed.value.reason and "10.0.0.9" not in failed.value.reason
    assert "container log" in failed.value.reason


def test_old_backups_are_pruned_to_the_newest_three_and_nothing_else_is_deleted(tmp_path) -> None:
    folder = tmp_path / "backups"
    folder.mkdir()
    names = [f"2026102{day}T000000Z-from-0040-to-0041.dump" for day in range(5)]
    for name in names:
        (folder / name).write_bytes(b"PGDMP")
    (folder / "owner-notes.txt").write_text("keep me")
    (folder / "2025-owner-before-move.dump").write_bytes(b"PGDMP")  # review M3: the owner's own dump stays
    prune_backups(folder, 3)
    assert sorted(p.name for p in folder.iterdir()) == sorted(
        names[2:] + ["owner-notes.txt", "2025-owner-before-move.dump"])


def test_a_retried_failed_upgrade_never_pushes_out_an_earlier_upgrades_backup(tmp_path) -> None:
    # Review I1: each start while behind takes a backup; the newest one of the same upgrade replaces the older ones,
    # and nothing is pruned until an upgrade succeeds.
    why = "contract migration refused: older release or unknown origin: 1 pending approval(s)"
    earlier = tmp_path / "data" / "backups" / "20260101T000000Z-from-0039-to-0040.dump"
    for attempt in range(4):
        processes = FakeProcesses(revision="0040",
                                  results={"migrate (contract)": Finished(2, "", f"agentogami migrate: {why}\n")})
        sup, record = supervisor(tmp_path, processes)
        if attempt == 0:
            earlier.write_bytes(b"PGDMP")
        with pytest.raises(SafeMode):
            sup.start(record)
        sup.shutdown()
        time.sleep(1.05)  # backup names carry the second
    names = sorted(p.name for p in (tmp_path / "data" / "backups").iterdir())
    assert len(names) == 2 and names[0] == earlier.name and names[1].endswith(f"-from-0040-to-{HEAD}.dump")


def test_a_successful_upgrade_prunes_backups_to_the_newest_three(tmp_path) -> None:
    folder = tmp_path / "data" / "backups"
    old = [f"2026010{day}T000000Z-from-003{day}-to-004{day}.dump" for day in range(1, 5)]
    processes = FakeProcesses(revision="0040")
    sup, record = supervisor(tmp_path, processes)
    for name in old:
        (folder / name).write_bytes(b"PGDMP")
    sup.start(record)
    kept = sorted(p.name for p in folder.iterdir())
    assert len(kept) == 3 and kept[:2] == old[2:] and kept[2].endswith(f"-from-0040-to-{HEAD}.dump")


def test_a_refusal_line_without_our_prefix_is_never_shown(tmp_path) -> None:
    # Review I2: a library's or a traceback's last line may hold a value; the page and /api/healthz are public.
    processes = FakeProcesses(revision=HEAD, spawns={"host": [
        {"code": 2, "last_line": "RuntimeError: token=sk-live-123"}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=100))
    sup.start(record)
    with pytest.raises(SafeMode) as refused:
        sup.watch()
    assert "sk-live" not in refused.value.reason and "container log" in refused.value.reason
    assert appliance._refusal_line("agentogami: cannot start: why\nTraceback x\nRuntimeError: token=sk-live-123") == (
        appliance._NO_REFUSAL_LINE)
    assert appliance._refusal_line("agentogami migrate: contract migration refused: x") == "contract migration refused: x"
    assert appliance._refusal_line("agentogami: cannot start: ") == appliance._NO_REFUSAL_LINE


# --- the agent bundle: day budget, knowledge -----------------------------------------------------------------------


def test_production_without_a_day_budget_goes_to_safe_mode_with_the_fix(tmp_path) -> None:
    make_agent(tmp_path / "agent", day_budget=None)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode, match="APPLIANCE_DAY_BUDGET"):
        sup.start(record)
    assert "host" not in processes.labels


@pytest.mark.parametrize("amount", ["0", "-1", "abc", "NaN", "Infinity", "1e400000", "0.0000001"])
def test_a_day_budget_that_is_not_a_positive_amount_is_refused(tmp_path, amount: str) -> None:
    make_agent(tmp_path / "agent", day_budget=None)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_DAY_BUDGET=amount)
    with pytest.raises(SafeMode, match="APPLIANCE_DAY_BUDGET"):
        sup.start(record)
    assert "host" not in processes.labels


def test_the_owners_day_budget_fills_only_a_missing_one_and_never_edits_the_bundle(tmp_path) -> None:
    agent = make_agent(tmp_path / "agent", day_budget=None)
    before = (agent / "agent.yaml").read_bytes()
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_DAY_BUDGET="12.50")
    sup.start(record)
    served = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    assert served != agent and (agent / "agent.yaml").read_bytes() == before
    assert yaml.safe_load((served / "agent.yaml").read_text())["budget"]["per_deployment_day"] == "12.50"

    own = tmp_path / "own"
    own.mkdir()
    make_agent(own / "agent", day_budget="3.00")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(own, processes, APPLIANCE_DAY_BUDGET="99.00")
    sup.start(record)
    served = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    assert yaml.safe_load((served / "agent.yaml").read_text())["budget"]["per_deployment_day"] == "3.00"


def test_a_failed_knowledge_load_logs_its_reason(tmp_path, capsys) -> None:
    # Recheck minor 1: the knowledge CLI's refusal has its own prefix; the log must still hold the reason.
    make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True)
    processes = FakeProcesses(revision=HEAD, results={
        "knowledge load": Finished(2, "", "agentogami knowledge load: the embedding route has no key\n")})
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert "the embedding route has no key" in capsys.readouterr().out


def test_knowledge_is_loaded_once_per_bundle_and_retried_after_a_failure(tmp_path) -> None:
    make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True)
    failing = FakeProcesses(revision=HEAD, results={"knowledge load": Finished(1, "", "no key")})
    sup, record = supervisor(tmp_path, failing)
    sup.start(record)  # the agent still starts; the load is retried at the next start
    assert failing.labels[-2:] == ["knowledge load", "host"]
    sup.shutdown()
    loading = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, loading)
    sup.start(record)
    assert "knowledge load" in loading.labels
    sup.shutdown()
    loaded = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, loaded)
    sup.start(record)
    assert "knowledge load" not in loaded.labels


def test_no_knowledge_load_is_tried_while_its_embedding_route_waits_for_a_key(tmp_path, capsys, monkeypatch) -> None:
    """Container proof 2026-11-29: a current agent's first start spent 25 s on a knowledge load against the closed address of its
    embedding route, and each restart of the owner's model change spent it again, long enough for Docker to mark the
    container unhealthy. Nothing can be embedded there, so the load waits for the key and says so; with the key, it runs."""
    agent = make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True)
    spec = yaml.safe_load((agent / "agent.yaml").read_text())
    spec["models"] = {"main": {"model": "main:chat-model"}, "embedding": {"model": "main:embed-model"}}
    (agent / "agent.yaml").write_text(yaml.safe_dump(spec))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert "knowledge load" not in processes.labels and processes.labels[-1] == "host"
    assert "the knowledge waits for a key for main" in capsys.readouterr().out
    sup.shutdown()

    monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "the owner's own key")   # the route is open: the load runs
    keyed = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, keyed)
    sup.start(record)
    assert keyed.labels[-2:] == ["knowledge load", "host"]


def test_a_knowledge_load_that_failed_is_tried_again_when_the_host_restarts(tmp_path) -> None:
    """With no key for the embedding route, the first start's knowledge load fails and the agent serves without
    it. When the owner moves the knowledge search to a key of their own, the host stops on purpose (exit 75), and the
    supervisor tries the load again on the new settings before the host starts; once it is loaded, a restart leaves it."""
    make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True)
    outcomes = [Finished(1, "", "the embedding route has no key"), Finished(0, '{"loaded": 1}\n', "")]
    processes = FakeProcesses(revision=HEAD, results={"knowledge load": lambda args: outcomes.pop(0)},
                              spawns={"host": [{"code": appliance.EXIT_RESTART}, {"code": appliance.EXIT_RESTART}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    sup.start(record)
    assert processes.labels[-2:] == ["knowledge load", "host"]
    assert not sorted((tmp_path / "data" / "config").glob("knowledge-*.loaded"))
    assert sup.watch() == 0
    loads = [index for index, label in enumerate(processes.labels) if label == "knowledge load"]
    assert len(loads) == 2, "tried again at the first restart, and left alone at the second"
    assert processes.labels[loads[1] + 1] == "host"
    assert len(sorted((tmp_path / "data" / "config").glob("knowledge-*.loaded"))) == 1
    assert len(processes.children["host"]) == 3


def test_smoke_mode_is_off_unless_asked_and_the_deploy_file_is_served_as_shipped(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "the operator's own key")   # with its key, nothing is closed
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    served = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    copy = yaml.safe_load((served / "deploy" / "prod.yaml").read_text())
    # the one thing every start adds: the store for the owner's connection keys (its sealing key's name, never a value)
    assert copy.pop("credentials") == {"active_key_id": "v1", "keys": {"v1": {"secret": appliance.CREDENTIAL_KEY_SECRET}}}
    assert copy == yaml.safe_load((tmp_path / "agent" / "deploy" / "prod.yaml").read_text())
    assert "stand-in gateway" not in processes.labels


# --- the chat channel on the one port (step 2) -----------------------------------------------------------------

GO_LIVE_DELIVERY = {"openai": True, "widget": {
    "public_key": "gl4e130b0015095736926522b3", "allowed_origins": ["http://127.0.0.1:18400"],
    "account": "live-agent-ws_0f797a5c46a6", "scopes": ["text.read", "knowledge.read", "tools.read"],
    "title": "Nan-e Khoneh", "language": "fa",
    "session_secret": {"secret": "live_widget_session"}, "identity_secret": {"secret": "live_identity_secret"}}}


def served_delivery(processes: FakeProcesses) -> tuple[dict, dict[str, str]]:
    env = processes.envs["host"]
    path = Path(env["AGENTOGAMI_CLIENT_ROOT"]) / "deploy" / "prod.delivery.yaml"
    return yaml.safe_load(path.read_text()), env


def test_the_appliance_writes_the_chat_channel_the_deploy_file_declares(tmp_path) -> None:
    from agentogami.hosts.delivery import DeliveryConfig

    make_agent(tmp_path / "agent", day_budget="20.00", channels=("authenticated_api", "public_widget"),
               dev_delivery=GO_LIVE_DELIVERY)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_PUBLIC_URL="https://Chat.Example.com/path?x=1",
                             APPLIANCE_WIDGET_ORIGINS="https://bakery.example, https://www.bakery.example")
    sup.start(record)
    delivery, env = served_delivery(processes)
    widget = delivery["widget"]
    assert delivery["openai"] is True
    assert widget["allowed_origins"] == ["https://chat.example.com", "https://bakery.example", "https://www.bakery.example"]
    assert widget["account"] == record["client_id"]  # the account the knowledge is loaded for, not Go live's
    # Review C1: the source granted tools.read, which opens account-wide reads to an anonymous visitor.
    assert widget["scopes"] == ["knowledge.read", "text.read"] and widget["roles"] == [] and widget["language"] == "fa"
    assert widget["public_key"] != GO_LIVE_DELIVERY["widget"]["public_key"]
    assert widget["session_secret"] == {"secret": appliance.WIDGET_SESSION_SECRET}
    DeliveryConfig.model_validate(delivery)  # the host's own schema accepts it
    session = env["AGENTOGAMI_SECRET_APPLIANCE_WIDGET_SESSION"]
    identity = env["AGENTOGAMI_SECRET_APPLIANCE_WIDGET_IDENTITY"]
    assert len(session) >= 40 and session != identity
    secrets_dir = tmp_path / "data" / "secrets"
    assert secrets_dir.stat().st_mode & 0o777 == 0o700
    assert all(p.stat().st_mode & 0o777 == 0o600 for p in secrets_dir.iterdir())
    sup.shutdown()
    (secrets_dir / "widget-session").chmod(0o644)  # review M8: a file with wider rights is narrowed at the next start

    again = FakeProcesses(revision=HEAD)  # a restart keeps the key and the secrets: visitors keep their sessions
    sup, record = supervisor(tmp_path, again)
    sup.start(record)
    delivery_2, env_2 = served_delivery(again)
    assert delivery_2["widget"]["public_key"] == widget["public_key"]
    assert env_2["AGENTOGAMI_SECRET_APPLIANCE_WIDGET_SESSION"] == session
    assert (secrets_dir / "widget-session").stat().st_mode & 0o777 == 0o600
    # Review M6: with no address given, both loopback spellings of the README's published port work.
    assert delivery_2["widget"]["allowed_origins"] == ["http://localhost:8080", "http://127.0.0.1:8080"]


@pytest.mark.parametrize(("listed", "source_scopes", "expected"), [
    (["text.read", "tools.read", "visitor.read", "credentials.write"], None, ["text.read", "visitor.read"]),
    (None, ["text.read", "knowledge.read", "tools.read", "operator"], ["knowledge.read", "text.read"]),
    (None, None, ["knowledge.read", "text.read"]),
    ([], ["text.read"], []),
], ids=["export-visitor-scopes", "other-delivery-file", "neither", "export-grants-nothing"])
def test_a_visitor_is_granted_go_lives_way_never_tools_read(tmp_path, listed, source_scopes, expected) -> None:
    from agentogami.hosts import golive_deployer

    source = None if source_scopes is None else {"openai": True, "widget": {**GO_LIVE_DELIVERY["widget"],
                                                                            "scopes": source_scopes}}
    agent = make_agent(tmp_path / "agent", day_budget="20.00", channels=("public_widget",), dev_delivery=source)
    if listed is not None:
        (agent / "export-report.json").write_text(json.dumps({"inventory": {"visitor_scopes": listed}}))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    delivery, _ = served_delivery(processes)
    assert delivery["widget"]["scopes"] == expected
    if source_scopes is None:  # the same rule as Go live's own deployer
        assert expected == golive_deployer._visitor_grant(agent, shop=False)


def test_the_specs_visitor_role_and_the_exports_display_name_reach_the_widget(tmp_path) -> None:
    agent = make_agent(tmp_path / "agent", day_budget="20.00", channels=("public_widget",))
    spec = yaml.safe_load((agent / "agent.yaml").read_text())
    spec["policy"] = {"roles": {"visitor": {"scopes": ["text.read"]}, "client": {"scopes": ["text.read"]}}}
    (agent / "agent.yaml").write_text(yaml.safe_dump(spec))
    name = "Nan-e Khoneh Bakery, Shiraz: hours, location, what we sell and prices, answered in Persian and English"
    (agent / "export-report.json").write_text(json.dumps({"inventory": {"agent_display_name": name}}))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    widget = served_delivery(processes)[0]["widget"]
    assert widget["roles"] == ["visitor"]
    from agentogami.hosts import golive_deployer
    assert widget["title"] == golive_deployer._widget_title(agent)  # Go live's cut at a word
    assert len(widget["title"]) <= appliance.WIDGET_TITLE_CHARS


def test_the_copied_grant_constants_equal_their_sources() -> None:
    from agentogami.hosts import delivery, golive_deployer

    assert appliance.WIDGET_SCOPES == delivery.WIDGET_SCOPES
    assert appliance.VISITOR_ROLE == golive_deployer.VISITOR_ROLE
    assert appliance.WIDGET_TITLE_CHARS == golive_deployer.WIDGET_TITLE_CHARS
    assert set(appliance.DEFAULT_VISITOR_SCOPES) == set(golive_deployer.WIDGET_SCOPES) - {"tools.read"}


SHOP_FILE = {"shop": "https://shop.bakery.example", "key": "woo-key", "secret": "woo-secret", "customer_facing": True}


def test_a_shop_agent_starts_with_the_owner_as_the_shops_account_and_user(tmp_path) -> None:
    """Container proof 2026-11-29: a current shop agent went to safe mode at its first start ("deploy/prod.woocommerce.yaml:account
    is refused: Field required"): the export leaves out who owns the shop's key pair, as it must, and only Go live's deployer filled
    it in. On the appliance that person is the owner, so this start's copy names the owner, as Go live names its staff."""
    from agentogami.hosts import owner_access
    from agentogami.hosts.woocommerce_wiring import WooCommerceFile

    agent = make_agent(tmp_path / "agent", day_budget="20.00")
    (agent / "deploy" / "prod.woocommerce.yaml").write_text(yaml.safe_dump(SHOP_FILE), encoding="utf-8")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    root = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    served = WooCommerceFile.model_validate(yaml.safe_load((root / "deploy" / "prod.woocommerce.yaml").read_text()))
    assert (served.account, served.user) == (record["client_id"], owner_access.OWNER_USER)
    assert (served.key, served.secret, served.shop) == ("woo-key", "woo-secret", SHOP_FILE["shop"])
    assert yaml.safe_load((agent / "deploy" / "prod.woocommerce.yaml").read_text()) == SHOP_FILE, "the bundle is never edited"


def test_a_shop_file_that_names_its_owner_is_served_as_shipped(tmp_path) -> None:
    agent = make_agent(tmp_path / "agent", day_budget="20.00")
    named = {**SHOP_FILE, "account": "ops", "user": "shopkeeper"}
    (agent / "deploy" / "prod.woocommerce.yaml").write_text(yaml.safe_dump(named), encoding="utf-8")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    root = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    assert yaml.safe_load((root / "deploy" / "prod.woocommerce.yaml").read_text()) == named


@pytest.mark.parametrize("shipped", [None, {"relay": "platform"}], ids=["download", "go-live-export"])
def test_an_agent_that_emails_sends_from_the_owners_own_mail_account_here(tmp_path, shipped) -> None:
    """No platform polls a container's outbox, so an export made for Go live (`relay: platform`) would hold each email
    until its wait ran out and stop the run with an unknown outcome. On the appliance the mail account is the owner's, entered on
    this host: each start's copy names the owner as the one whose card it sends from. Until the owner enters it, the agent's
    send says plainly that the mail account is not entered yet (hosts/email.py), and nothing is sent."""
    from agentogami.hosts.email import load_email_owner

    agent = make_agent(tmp_path / "agent", day_budget="20.00")
    spec = yaml.safe_load((agent / "agent.yaml").read_text())
    spec["capabilities"] = {"email": {"account": "bakery_mail", "allowed_recipients": ["@bakery.example"]}}
    (agent / "agent.yaml").write_text(yaml.safe_dump(spec))
    if shipped is not None:
        (agent / "deploy" / "prod.email.yaml").write_text(yaml.safe_dump(shipped))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    root = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    from types import SimpleNamespace
    assert load_email_owner(SimpleNamespace(root=root, env="prod")) == (record["client_id"], appliance.OWNER_USER)


def test_an_agent_that_does_not_email_gets_no_mail_file(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert not (Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"]) / "deploy" / "prod.email.yaml").exists()


APPROVER = {"client_id": "agentogami", "tenant_id": "ws-owner-7", "subject_id": "google:4471"}


def connected_agent(tmp_path: Path, *owners: dict) -> Path:
    """An export whose connectors and write tools were approved by `owners` (the export report names each tool's owner)."""
    agent = make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True, channels=("public_widget",))
    (agent / "deploy" / "prod.woocommerce.yaml").write_text(yaml.safe_dump(SHOP_FILE), encoding="utf-8")
    inventory = {"http_connectors": [{"module": f"agentogami_conn_{n}", "name": "crm", "refs": ["crm_key"], **owner}
                                     for n, owner in enumerate(owners[:1])],
                 "custom_tools": [{"module": f"agentogami_tool_{n}", "name": "book", "effect": "write", "refs": ["cal_key"],
                                   "owner": owner} for n, owner in enumerate(owners[1:])]}
    (agent / "export-report.json").write_text(json.dumps({"inventory": inventory}))
    return agent


def test_a_fresh_volume_takes_the_identity_that_approved_the_agents_connections(tmp_path) -> None:
    """A connector's, a kept query's, a write tool's and a connected MCP server's code reads the keys of the one person who
    approved it on the platform (their client, account and user are in the tool's own content-addressed source). An appliance
    owner of another identity could enter the keys, and no tool would ever read them. So a fresh volume's owner IS that person:
    the host serves as their client, the owner signs in as them, and the visitors, the knowledge and the shop are their
    account's, as Go live serves such an agent (`golive_deployer._identity`)."""
    agent = connected_agent(tmp_path, APPROVER, APPROVER)
    settings = ApplianceSettings.from_env(environ(tmp_path))
    record = claim_volume(settings.data, read_agent(settings.agent), appliance.credential_owner(agent))
    assert record["client_id"] == "agentogami" and record["owner"] == ["ws-owner-7", "google:4471"]
    processes = FakeProcesses(revision=HEAD)
    sup = Supervisor(settings, processes, wait=Waits(), clock=Clock())
    sup.start(record)
    env = processes.envs["host"]
    assert env["AGENTOGAMI_CLIENT_ID"] == "agentogami"
    assert json.loads(env["AGENTOGAMI_OWNER_IDENTITY"]) == ["ws-owner-7", "google:4471"]
    root = Path(env["AGENTOGAMI_CLIENT_ROOT"])
    shop = yaml.safe_load((root / "deploy" / "prod.woocommerce.yaml").read_text())
    assert (shop["account"], shop["user"]) == ("ws-owner-7", "google:4471")
    assert served_delivery(processes)[0]["widget"]["account"] == "ws-owner-7"
    load = next(args for label, args in processes.calls if label == "knowledge load")
    assert load[load.index("--tenant") + 1] == "ws-owner-7"
    sup.shutdown()

    from agentogami.hosts.settings import owner_identity_from_env   # the host reads the variable as the owner's identity
    assert owner_identity_from_env({**env, "AGENTOGAMI_DATABASE_URL": "postgresql+psycopg://u@/d?host=/run"}) == (
        "ws-owner-7", "google:4471")


def test_an_agent_whose_connections_two_people_approved_keeps_the_appliances_own_owner(tmp_path) -> None:
    other = {**APPROVER, "subject_id": "google:9001"}
    agent = connected_agent(tmp_path, APPROVER, other)
    assert appliance.credential_owner(agent) is None
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert "owner" not in record and "AGENTOGAMI_OWNER_IDENTITY" not in processes.envs["host"]
    load = next(args for label, args in processes.calls if label == "knowledge load")
    assert "--tenant" not in load, "the load keeps its default account, as before"


def test_a_volume_keeps_the_identity_it_was_made_with(tmp_path) -> None:
    """An update that adds a connector to an agent never moves a volume's conversations to another client."""
    make_agent(tmp_path / "agent", day_budget="20.00")
    settings = ApplianceSettings.from_env(environ(tmp_path))
    first = claim_volume(settings.data, read_agent(settings.agent))
    again = claim_volume(settings.data, read_agent(settings.agent), ("agentogami", "ws-owner-7", "google:4471"))
    assert again["client_id"] == first["client_id"] == "bakery-answers" and "owner" not in again


def test_the_owner_can_keep_connection_keys_sealed_on_the_volume(tmp_path) -> None:
    """Container proof 2026-11-29: an export names its connection keys (a shop's pair, a connector's key, a database login, a
    mail account) by reference only, and the client enters the values on the host that serves it. The appliance's host had no
    credential store (the export's deploy file has `credentials: null`), so the owner had nowhere to enter them. Each start's
    copy now names a sealing key made once per volume in `secrets/`, given to the host as a variable, never in a file it serves."""
    from agentogami.kernel.compose.deploy import CredentialKeysSpec

    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    env = processes.envs["host"]
    root = Path(env["AGENTOGAMI_CLIENT_ROOT"])
    credentials = CredentialKeysSpec.model_validate(yaml.safe_load((root / "deploy" / "prod.yaml").read_text())["credentials"])
    ref = credentials.keys[credentials.active_key_id]
    variable = appliance._secret_variable(ref.secret)
    key = env[variable]
    assert len(key) >= 40
    stored = tmp_path / "data" / "secrets" / "credential-key"
    assert stored.read_text().strip() == key and stored.stat().st_mode & 0o777 == 0o600
    assert key not in (root / "deploy" / "prod.yaml").read_text()
    sup.shutdown()

    again = FakeProcesses(revision=HEAD)   # a restart keeps the key: what was sealed with it still opens
    sup, record = supervisor(tmp_path, again)
    sup.start(record)
    assert again.envs["host"][variable] == key


def test_a_delivery_file_the_bundle_has_for_this_environment_is_served_as_shipped(tmp_path) -> None:
    agent = make_agent(tmp_path / "agent", day_budget="20.00", channels=("public_widget",))
    own = {"openai": False, "widget": {**GO_LIVE_DELIVERY["widget"], "allowed_origins": ["https://shop.example"]}}
    (agent / "deploy" / "prod.delivery.yaml").write_text(yaml.safe_dump(own))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    delivery, env = served_delivery(processes)
    assert delivery == own and "AGENTOGAMI_SECRET_APPLIANCE_WIDGET_SESSION" not in env
    assert not list((tmp_path / "data" / "secrets").glob("widget-*"))  # no widget keys made for a shipped file


def test_no_declared_channel_means_no_chat_channel(tmp_path) -> None:
    make_agent(tmp_path / "agent", day_budget="20.00", dev_delivery=GO_LIVE_DELIVERY)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert not (Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"]) / "deploy" / "prod.delivery.yaml").exists()


def test_a_public_address_that_is_not_one_goes_to_safe_mode(tmp_path) -> None:
    make_agent(tmp_path / "agent", day_budget="20.00", channels=("public_widget",))
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_PUBLIC_URL="javascript:alert(1)")
    with pytest.raises(SafeMode, match="APPLIANCE_PUBLIC_URL"):
        sup.start(record)
    assert "host" not in processes.labels


def test_the_appliance_never_tells_the_host_to_trust_a_forwarded_address(tmp_path, monkeypatch) -> None:
    # One port, no proxy in front: a client could write X-Forwarded-For itself and dodge the per-address limits
    # (hosts/delivery_limits.py). The image sets no AGENTOGAMI_TRUST_PROXY and the supervisor adds none.
    monkeypatch.delenv("AGENTOGAMI_TRUST_PROXY", raising=False)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    from agentogami.hosts.delivery_limits import trust_proxy
    assert trust_proxy(processes.envs["host"]) is False
    dockerfile = (Path(appliance.__file__).parents[2] / "deploy" / "appliance" / "Dockerfile").read_text()
    assert "TRUST_PROXY" not in dockerfile


def test_the_image_checks_restart_line_is_the_supervisors() -> None:
    """The image check's `models` case counts the supervisor's line for a host stopped on purpose (exit 75). Step 8
    reworded that line, since a restore stops the host the same way, and the case failed from then until 2026-10-27,
    when it was next run: both read the same words now."""
    import re

    root = Path(appliance.__file__).parents[2]
    check = (root / "deploy" / "appliance" / "check.sh").read_text()
    line = re.search(r"restarts=\$\(docker logs \"\$NAME\" 2>&1 \| grep -c '([^']+)'", check).group(1)
    assert f'log("{line}")' in (root / "agentogami" / "hosts" / "appliance.py").read_text()


def test_the_image_checks_keyless_case_follows_the_projects_own_embedding_model(tmp_path) -> None:
    """review: the case pinned `openai/text-embedding-3-small`, so after the switch to bge-m3 it would set the owner's embedding
    role to another model than the agent's index holds. It reads the model from the project's agent.yaml; this runs that very step."""
    import re
    import subprocess
    import sys

    check = (Path(appliance.__file__).parents[2] / "deploy" / "appliance" / "check.sh").read_text()
    assert "text-embedding-3-small" not in check.replace('"openrouter:openai/text-embedding-3-small"', "")
    step = re.search(r"<<'EMBPY'\n(.*?)\nEMBPY\n", check, re.S).group(1)
    for role, expected in (("openrouter:baai/bge-m3", "baai/bge-m3"), ("openrouter:openai/text-embedding-3-small",
                                                                       "openai/text-embedding-3-small")):
        (tmp_path / "agent.yaml").write_text(f"models:\n  embedding:\n    model: {role}\n    max_output_tokens: 1\n")
        done = subprocess.run([sys.executable, "-c", step, str(tmp_path)], capture_output=True, text=True, check=True)
        assert done.stdout.strip() == expected
    assert 'embedding_model = sys.argv[2]' in check and '"owner-compatible:" + embedding_model' in check


def test_the_host_keeps_the_owners_access_record_in_the_volumes_secrets(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    path = Path(processes.envs["host"]["AGENTOGAMI_OWNER_ACCESS"])
    assert path == tmp_path / "data" / "secrets" / "owner-access.json"
    assert path.parent.stat().st_mode & 0o777 == 0o700


# --- the model screen's overlay (step 4) --------------------------------------------------------------------------

OVERLAY = {"version": 1, "roles": {"main": "anthropic:claude-sonnet-4-5"},
           "providers": {"anthropic": {"wire": "anthropic", "base_url": "https://api.anthropic.com",
                                       "api_key": {"secret": "anthropic_key"}, "models": {}}}}


def sealed(tmp_path: Path, *names: str) -> None:
    """The names of keys sealed on the Models screen, as the store's file lists them. The screen seals a provider's key
    before it writes an overlay that names it (`model_portal.py`), so a test overlay comes with its key's name."""
    folder = tmp_path / "data" / "secrets"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "provider-keys.json").write_text(json.dumps({"version": 1, "keys": {
        name: {"hint": "1234", "address": "https://api.anthropic.com", "set_at": "2026-10-27T00:00:00+00:00"}
        for name in names}}), encoding="utf-8")


def served_files(processes: FakeProcesses, index: int = -1) -> tuple[dict, dict]:
    root = Path(processes.envs["host"]["AGENTOGAMI_CLIENT_ROOT"])
    return (yaml.safe_load((root / "agent.yaml").read_text()), yaml.safe_load((root / "deploy" / "prod.yaml").read_text()))


def test_the_host_gets_the_sealed_keys_and_the_overlay_places(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    env = processes.envs["host"]
    assert env["AGENTOGAMI_PROVIDER_KEYS"] == str(tmp_path / "data" / "secrets" / "provider-keys.json")
    assert env["AGENTOGAMI_MODEL_OVERLAY"] == str(tmp_path / "data" / "config" / "model-overlay.json")


def test_a_stored_overlay_is_served_at_start(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sealed(tmp_path, "anthropic_key")
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps(OVERLAY))
    sup.start(record)
    spec, deploy = served_files(processes)
    assert spec["models"]["main"]["model"] == "anthropic:claude-sonnet-4-5"
    assert deploy["providers"]["anthropic"]["base_url"] == "https://api.anthropic.com"
    # The same start closed the bundle's own provider, which has no key here (review minor 4).
    assert deploy["providers"]["main"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    assert yaml.safe_load((tmp_path / "agent" / "agent.yaml").read_text()).get("models") is None  # the bundle untouched


def test_a_restart_for_new_settings_is_immediate_and_not_a_crash(tmp_path) -> None:
    waits = Waits(stop_after=50)
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": appliance.EXIT_RESTART}] * 5})
    sup, record = supervisor(tmp_path, processes, waits=waits)
    sup.start(record)
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps(OVERLAY))  # the screen wrote it
    assert sup.watch() == 0
    assert len(processes.children["host"]) == 6  # five restarts, no safe mode: none of them is a crash
    assert [d for d in waits.delays if d != appliance.POLL_S] == []  # no backoff
    assert served_files(processes)[0]["models"]["main"]["model"] == "anthropic:claude-sonnet-4-5"


def test_new_settings_the_host_refuses_go_back_to_the_previous_ones(tmp_path) -> None:
    config = tmp_path / "data" / "config"
    processes = FakeProcesses(revision=HEAD, spawns={"host": [
        {"code": appliance.EXIT_RESTART}, {"code": 2, "last_line": "agentogami: cannot start: x"}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    previous = {**OVERLAY, "roles": {"main": "anthropic:claude-haiku-4-5"}}
    (config / "model-overlay.json").write_text(json.dumps(previous))
    sup.start(record)
    (config / "model-overlay.previous.json").write_text(json.dumps(previous))
    (config / "model-overlay.json").write_text(json.dumps(OVERLAY))  # the new settings the host will refuse
    assert sup.watch() == 0
    assert len(processes.children["host"]) == 3
    assert json.loads((config / "model-overlay.json").read_text()) == previous
    assert json.loads((config / "model-overlay.refused.json").read_text()) == OVERLAY
    assert served_files(processes)[0]["models"]["main"]["model"] == "anthropic:claude-haiku-4-5"


def test_a_refused_start_with_a_change_serves_the_agents_own_models_before_safe_mode(tmp_path) -> None:
    """The step's review, I6: a stored change the host refuses at any start (a key removed, a new image that refuses an
    old change, a lost sealing key) would be safe mode, which has no console to undo it from. The change is set aside
    first and the agent's own models are served; only a refusal without a change left is safe mode."""
    config = tmp_path / "data" / "config"
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 2, "last_line": "agentogami: cannot start: x"}] * 2})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    (config / "model-overlay.json").write_text(json.dumps(OVERLAY))
    sup.start(record)
    with pytest.raises(SafeMode, match="refused to start: x"):
        sup.watch()
    assert len(processes.children["host"]) == 2
    assert served_files(processes)[0].get("models") is None  # the agent's own (this bundle names none)
    assert json.loads((config / "model-overlay.json").read_text()) == OVERLAY  # refused too: kept for the next start


def test_a_change_the_agent_refuses_stays_set_aside_when_its_own_models_start(tmp_path) -> None:
    config = tmp_path / "data" / "config"
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 2, "last_line": "agentogami: cannot start: x"}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    (config / "model-overlay.json").write_text(json.dumps(OVERLAY))
    sup.start(record)
    assert sup.watch() == 0  # the second host runs on the agent's own models until the stop
    assert len(processes.children["host"]) == 2 and not (config / "model-overlay.json").exists()
    assert json.loads((config / "model-overlay.refused.json").read_text()) == OVERLAY  # the screen shows it


def test_two_refused_starts_keep_the_newest_change_shown(tmp_path) -> None:
    config = tmp_path / "data" / "config"
    older = {**OVERLAY, "roles": {"main": "anthropic:claude-haiku-4-5"}}
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 2, "last_line": "agentogami: cannot start: x"}] * 3})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    (config / "model-overlay.json").write_text(json.dumps(OVERLAY))
    (config / "model-overlay.previous.json").write_text(json.dumps(older))
    sup.start(record)
    with pytest.raises(SafeMode):
        sup.watch()
    assert len(processes.children["host"]) == 3  # the newest, the one before it, the agent's own: then safe mode
    # the agent's own models were refused too, so the refusal was not the owner's change: it is kept for the next start
    # (the recheck's minor), the newest as the overlay and the one before it as previous
    assert json.loads((config / "model-overlay.json").read_text()) == OVERLAY
    assert json.loads((config / "model-overlay.previous.json").read_text()) == older
    assert not (config / "model-overlay.refused.json").exists()


class ScreenProcesses(FakeProcesses):
    """FakeProcesses whose `on_spawn[n]` runs when the n-th host starts: what the model screen writes while it runs."""

    def __init__(self, on_spawn: dict, **kwargs) -> None:
        super().__init__(**kwargs)
        self.on_spawn = on_spawn

    def spawn(self, args, **kwargs):
        child = super().spawn(args, **kwargs)
        if kwargs.get("label") == "host":
            self.on_spawn.get(len(self.children["host"]), lambda: None)()
        return child


def test_two_rounds_in_one_run_undo_only_their_own_step_downs(tmp_path) -> None:
    """The recheck's minor: a change N refused and P served; the owner makes M; M is refused, then P, then the agent's
    own models: M is the one shown as set aside, and the undo before safe mode gives back M with P before it."""
    config = tmp_path / "data" / "config"
    n, p, m = ({**OVERLAY, "roles": {"main": f"anthropic:{name}"}} for name in ("n", "p", "m"))

    def screen_writes_m() -> None:  # a role change: the overlay before it kept, a change set aside cleared
        (config / "model-overlay.previous.json").write_text((config / "model-overlay.json").read_text())
        (config / "model-overlay.json").write_text(json.dumps(m))
        (config / "model-overlay.refused.json").unlink()

    refused = {"code": 2, "last_line": "agentogami: cannot start: x"}
    processes = ScreenProcesses({2: screen_writes_m}, revision=HEAD, spawns={"host": [
        refused, {"code": appliance.EXIT_RESTART}, refused, refused, refused]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    (config / "model-overlay.json").write_text(json.dumps(n))
    (config / "model-overlay.previous.json").write_text(json.dumps(p))
    sup.start(record)
    with pytest.raises(SafeMode):
        sup.watch()
    assert len(processes.children["host"]) == 5
    assert json.loads((config / "model-overlay.json").read_text()) == m
    assert json.loads((config / "model-overlay.previous.json").read_text()) == p
    assert not (config / "model-overlay.refused.json").exists()
    assert not (config / "model-overlay.previous.refused.json").exists()


def test_a_crash_settles_the_round_so_the_change_that_ran_comes_back(tmp_path) -> None:
    """The recheck's minor: N refused and P served; P crashes later, and its restart and the agent's own models are
    refused for another reason: P, which ran, comes back before safe mode, and N stays shown as set aside."""
    config = tmp_path / "data" / "config"
    n, p = ({**OVERLAY, "roles": {"main": f"anthropic:{name}"}} for name in ("n", "p"))
    refused = {"code": 2, "last_line": "agentogami: cannot start: x"}
    processes = FakeProcesses(revision=HEAD, spawns={"host": [refused, {"code": 1}, refused, refused]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    (config / "model-overlay.json").write_text(json.dumps(n))
    (config / "model-overlay.previous.json").write_text(json.dumps(p))
    sup.start(record)
    with pytest.raises(SafeMode):
        sup.watch()
    assert len(processes.children["host"]) == 4
    assert json.loads((config / "model-overlay.json").read_text()) == p
    assert json.loads((config / "model-overlay.refused.json").read_text()) == n


def test_a_crash_after_a_change_keeps_the_change(tmp_path) -> None:
    """Review I5: a crash (not a refusal) after the host ran on new settings is restarted with backoff on the same."""
    config = tmp_path / "data" / "config"
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": appliance.EXIT_RESTART}, {"code": 1}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    sup.start(record)
    (config / "model-overlay.json").write_text(json.dumps(OVERLAY))
    assert sup.watch() == 0
    assert len(processes.children["host"]) == 3
    assert json.loads((config / "model-overlay.json").read_text()) == OVERLAY
    assert served_files(processes)[0]["models"]["main"]["model"] == "anthropic:claude-sonnet-4-5"


def test_a_refusal_without_a_change_is_safe_mode(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 2, "last_line": "agentogami: cannot start: x"}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    sup.start(record)
    with pytest.raises(SafeMode):
        sup.watch()
    assert len(processes.children["host"]) == 1


def test_an_unreadable_overlay_is_set_aside_and_the_bundles_models_served(tmp_path) -> None:
    config = tmp_path / "data" / "config"
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    (config / "model-overlay.json").write_text("{not json")
    (config / "model-overlay.previous.json").write_text(json.dumps(OVERLAY))
    sup.start(record)
    assert (config / "model-overlay.unreadable.json").exists()
    assert not (config / "model-overlay.previous.json").exists()  # it cannot come back on a later step down (minor)
    assert served_files(processes)[0].get("models") is None


def test_an_overlay_without_roles_does_not_stop_the_supervisor(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sealed(tmp_path, "anthropic_key")
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps({**OVERLAY, "roles": None}))
    sup.start(record)
    assert served_files(processes)[1]["providers"]["anthropic"]["base_url"] == "https://api.anthropic.com"


def test_the_secret_variable_rule_equals_the_hosts_resolver() -> None:
    from agentogami.adapters.secrets import variable_for
    from agentogami.contracts import SecretRef

    for name in (appliance.WIDGET_SESSION_SECRET, "main_key", "Live-Widget.Session"):
        assert appliance._secret_variable(name) == variable_for(SecretRef(secret=name))


# --- running: restart with backoff, refusals, stop ----------------------------------------------------------------


def test_a_host_that_refuses_its_settings_is_not_restarted(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD, spawns={"host": [
        {"code": 2, "last_line": "agentogami: cannot start: AGENTOGAMI_SECRET_MAIN_KEY is not set"}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=100))
    sup.start(record)
    with pytest.raises(SafeMode) as refused:
        sup.watch()
    assert refused.value.reason == "The agent refused to start: AGENTOGAMI_SECRET_MAIN_KEY is not set"
    assert len(processes.children["host"]) == 1


def test_a_crashing_host_is_restarted_with_backoff_then_safe_mode(tmp_path) -> None:
    waits = Waits(stop_after=100)
    crash = {"code": 1}
    processes = FakeProcesses(revision=HEAD, spawns={"host": [crash] * 4})
    sup, record = supervisor(tmp_path, processes, waits=waits)
    sup.start(record)
    with pytest.raises(SafeMode, match="stopped 4 times"):
        sup.watch()
    assert len(processes.children["host"]) == 4  # the first start and three restarts
    assert [d for d in waits.delays if d != appliance.POLL_S] == [0.25, 0.5, 1.0]


def test_crashes_spread_over_more_than_the_window_keep_restarting(tmp_path) -> None:
    clock = Clock()
    crashes = 6
    waits = Waits()

    def advancing(seconds: float) -> bool:
        clock.now += 400.0  # each crash lands after the previous one left the 300 s window
        return waits(seconds) or len(processes.children["host"]) > crashes

    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 1}] * crashes})
    sup, record = supervisor(tmp_path, processes, clock=clock)
    sup._wait = advancing
    sup.start(record)
    assert sup.watch() == 0  # stopped by the signal, never in safe mode
    assert len(processes.children["host"]) == crashes + 1
    assert set(d for d in waits.delays if d != appliance.POLL_S) == {0.25}


def test_a_stop_during_the_restart_backoff_starts_no_new_host(tmp_path) -> None:
    def stop_at_backoff(seconds: float) -> bool:
        return seconds == 0.25

    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 1}]})
    sup, record = supervisor(tmp_path, processes, waits=stop_at_backoff)
    sup.start(record)
    assert sup.watch() == 0
    assert len(processes.children["host"]) == 1


def test_what_a_crashed_host_left_running_is_ended_before_the_restart(tmp_path) -> None:
    # Review M8: the host leads its own process group, so its MCP servers and tool processes go with it.
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": 1}]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=20))
    sup.start(record)
    assert sup.watch() == 0
    first, second = processes.children["host"]
    assert first.group_killed == 1 and second.group_killed == 0
    sup.shutdown()
    assert second.group_killed == 1


def test_real_processes_end_the_hosts_whole_process_group(tmp_path) -> None:
    pid_file = tmp_path / "grandchild.pid"
    child = RealProcesses().spawn([sys.executable, "-c", (
        "import subprocess, sys, time; "
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)']); "
        f"open({str(pid_file)!r}, 'w').write(str(p.pid)); time.sleep(60)")], label="host", own_group=True)
    for _ in range(100):
        if pid_file.exists() and pid_file.read_text():
            break
        time.sleep(0.05)
    grandchild = int(pid_file.read_text())
    child.kill()
    child.wait(5)
    child.kill_group()
    for _ in range(100):
        try:
            os.kill(grandchild, 0)
        except ProcessLookupError:
            break
        if Path(f"/proc/{grandchild}/stat").read_text().split()[2] == "Z":
            break  # ended; its parent is gone, so only the zombie entry waits for init to reap it
        time.sleep(0.05)
    else:
        raise AssertionError("the host's grandchild survived its process group")


def test_the_database_stopping_under_a_serving_agent_stops_the_host_and_exits_1(tmp_path) -> None:
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    processes.children["postgres"][0].code = -signal.SIGKILL
    assert sup.watch() == 1
    sup.shutdown()
    assert processes.children["host"][0].signals == [signal.SIGTERM]


def test_a_stop_signal_stops_the_host_then_the_database_inside_the_stop_timeout(tmp_path) -> None:
    stubborn = {"exits_on": set()}  # ignores SIGTERM: killed at its deadline
    processes = FakeProcesses(revision=HEAD, spawns={"host": [stubborn], "postgres": [stubborn]})
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=1))
    sup.start(record)
    assert sup.watch() == 0
    sup.shutdown()
    host, postgres = processes.children["host"][0], processes.children["postgres"][0]
    assert host.signals == [signal.SIGTERM] and host.killed
    assert postgres.signals == [signal.SIGINT, signal.SIGQUIT] and postgres.killed
    assert host.waits[0] == appliance.HOST_STOP_S
    assert sum(host.waits) + sum(postgres.waits) <= appliance.STOP_TIMEOUT_S - 2  # docker's SIGKILL comes at 70 s


def test_a_stop_during_a_start_step_ends_that_step_and_starts_no_host(tmp_path) -> None:
    def stopped_mid_migration(args):
        sup.stopping.set()  # SIGTERM arrives while `agentogami migrate` runs
        return Finished(-signal.SIGTERM, "", "")

    processes = FakeProcesses(revision=None, results={"migrate (contract)": stopped_mid_migration})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(appliance.Stopped):
        sup.start(record)
    sup.shutdown()
    assert "knowledge load" not in processes.labels and "host" not in processes.labels
    assert processes.children["postgres"][0].signals == [signal.SIGINT]


def test_real_processes_end_a_running_step_when_the_stop_arrives() -> None:
    stopping = threading.Event()
    threading.Timer(0.3, stopping.set).start()
    begun = time.monotonic()
    done = RealProcesses().run([sys.executable, "-c", "import time; time.sleep(30)"], label="sleep",
                               stopping=stopping)
    assert done.code == -signal.SIGTERM and time.monotonic() - begun < 5


def test_real_processes_keep_the_last_line_a_child_wrote_on_stderr() -> None:
    child = RealProcesses().spawn([sys.executable, "-c", "import sys; print('noise', file=sys.stderr); "
                                   "print('agentogami: cannot start: why', file=sys.stderr); sys.exit(2)"],
                                  label="host", capture=True)
    assert child.wait(10) == 2
    assert child.refusal() == "agentogami: cannot start: why"


def test_the_stop_flag_takes_no_lock_and_ends_a_wait() -> None:
    # Review M4: the signal handler only sets a flag; a handler taking threading.Event's lock could deadlock.
    flag = appliance.StopFlag()
    assert flag.wait(0.01) is False
    threading.Timer(0.1, flag.set).start()
    begun = time.monotonic()
    assert flag.wait(5) is True and time.monotonic() - begun < 1
    assert not any(isinstance(v, type(threading.Lock())) for v in vars(flag).values())


def test_an_unexpected_error_goes_to_safe_mode_not_a_restart_loop(tmp_path, monkeypatch) -> None:
    # Review I4: an exit 1 traceback under --restart unless-stopped loops with no page and no reason.
    served = []
    monkeypatch.setattr(appliance, "_serve_safe_mode", lambda settings, reason, stopping: served.append(reason) or 0)
    env = environ(tmp_path)
    (Path(env["APPLIANCE_AGENT"]) / "agent.yaml").write_text("name: bakery-answers\nbudget: [not, a, mapping]\n")
    processes = FakeProcesses(revision=HEAD)
    assert appliance.main(env, processes=processes, wait=Waits(stop_after=3), clock=Clock()) == 0
    assert served == ["The appliance hit an unexpected error. The container log has the details."]
    assert "host" not in processes.labels
    assert processes.children["postgres"][0].signals == [signal.SIGINT]


def test_a_container_user_with_no_name_is_refused_in_one_line(tmp_path, monkeypatch) -> None:
    def no_name(uid):
        raise KeyError(uid)

    monkeypatch.setattr(appliance.pwd, "getpwuid", no_name)
    with pytest.raises(ApplianceRefused, match="has no name in /etc/passwd"):
        ApplianceSettings.from_env(environ(tmp_path))


def test_smoke_mode_never_lets_the_stand_in_listen_on_every_address(tmp_path, monkeypatch) -> None:
    from agentogami.hosts import package

    monkeypatch.setattr(package, "_FAKE_GATEWAY", 'uvicorn.run(app, host="0.0.0.0", port=9001)')
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_SMOKE="1")
    with pytest.raises(SafeMode, match="cannot be bound to 127.0.0.1"):
        sup._start_gateway()
    assert "stand-in gateway" not in processes.labels


def test_the_image_bundle_never_carries_keys_vcs_or_caches(tmp_path) -> None:
    # Review C1: an export folder the owner ran locally holds .env (the export's README says to make one).
    project = make_agent(tmp_path / "project", knowledge=True)
    planted = {".env": "AGENTOGAMI_SECRET_MAIN_KEY=sk-live-canary", "app.env": "KEY=sk-live-canary",
               ".env.example": "KEY=", "deploy/prod.pem": "-----BEGIN PRIVATE KEY-----", "credentials.json": "{}",
               ".git/config": "[core]", ".venv/lib/x.py": "", "tools/__pycache__/t.cpython-312.pyc": "",
               "auth.json": "{}", "secrets/key.txt": "sk-live-canary", ".docker/config.json": "sk-live-canary",
               ".kube/config": "sk-live-canary", ".gitignore": "*.env", "knowledge/.hidden": "sk-live-canary"}
    for name, text in planted.items():
        (project / name).parent.mkdir(parents=True, exist_ok=True)
        (project / name).write_text(text)
    (project / "tools" / "lookup.py").write_text("def lookup(): ...\n")
    staged = tmp_path / "staged"
    skipped = appliance.stage_bundle(project, staged)
    files = sorted(p.relative_to(staged).as_posix() for p in staged.rglob("*") if p.is_file())
    assert files == ["agent.yaml", "deploy/prod.yaml", "knowledge/client-knowledge/chunks.jsonl", "tools/lookup.py"]
    assert not any("sk-live-canary" in (staged / f).read_text() for f in files)
    assert {".env", "app.env", ".git/", ".venv/", "secrets/", ".docker/", ".kube/", ".gitignore",
            ".hidden"} <= set(skipped)
    assert not any(part.startswith(".") for p in staged.rglob("*") for part in p.relative_to(staged).parts)


def test_a_link_in_the_agent_project_refuses_the_build(tmp_path) -> None:
    project = make_agent(tmp_path / "project")
    (project / "notes.md").symlink_to("/etc/passwd")
    with pytest.raises(ApplianceRefused, match="a link is not packaged|only regular files"):
        appliance.stage_bundle(project, tmp_path / "staged")


def test_the_stage_command_prints_names_only_and_refuses_in_one_line(tmp_path) -> None:
    project = make_agent(tmp_path / "project")
    (project / ".env").write_text("KEY=sk-live-canary")
    run = lambda *args: subprocess.run([sys.executable, "-m", "agentogami.hosts.appliance", *args], capture_output=True,
                                       text=True, timeout=60,
                                       env={"PYTHONPATH": str(Path(appliance.__file__).parents[2]), "PATH": "/usr/bin"})
    done = run("stage", str(project), str(tmp_path / "staged"))
    assert done.returncode == 0 and "left out: .env" in done.stdout and "canary" not in done.stdout + done.stderr
    refused = run("stage", str(tmp_path / "missing"), str(tmp_path / "staged-2"))
    assert refused.returncode == 2 and refused.stderr.count("\n") == 1
    assert run("unknown").returncode == 2


# --- safe mode: the port says why, unhealthy ----------------------------------------------------------------------


def test_safe_mode_serves_the_reason_escaped_and_reports_unhealthy() -> None:
    server = safe_mode_server("127.0.0.1", 0, product="agentogami", reason="The agent refused: <script>x</script>")
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with pytest.raises(urllib.error.HTTPError) as health:
            urllib.request.urlopen(base + "/api/healthz", timeout=5)
        assert health.value.code == 503
        assert json.loads(health.value.read())["status"] == "safe_mode"
        with pytest.raises(urllib.error.HTTPError) as page:
            urllib.request.urlopen(base + "/", timeout=5)
        body = page.value.read().decode()
        assert "&lt;script&gt;x&lt;/script&gt;" in body and "<script>" not in body
        assert "default-src 'none'" in page.value.headers["Content-Security-Policy"]
        assert page.value.headers["Cache-Control"] == "no-store"
        assert server.RequestHandlerClass.timeout == appliance.SAFE_MODE_CLIENT_TIMEOUT_S  # review M9
    finally:
        server.shutdown()
        server.server_close()


def test_unreadable_image_revisions_go_to_safe_mode_before_any_migration(tmp_path) -> None:
    processes = FakeProcesses(revision="0040", results={"revisions": Finished(1, "", "ModuleNotFoundError: alembic")})
    sup, record = supervisor(tmp_path, processes)
    with pytest.raises(SafeMode, match="revisions cannot be read"):
        sup.start(record)
    assert processes.labels == ["initdb", "postgres"]


# --- the process itself: small, and its copied constants stay equal --------------------------------------------


def test_the_supervisor_imports_no_kernel_driver_or_alembic() -> None:
    heavy = ("sqlalchemy", "alembic", "psycopg", "pydantic_ai", "agentogami.kernel", "agentogami.hosts.refusals",
             "agentogami.hosts.settings", "agentogami.hosts.cli", "agentogami.hosts.package")
    probe = ("import json, sys; import agentogami.hosts.appliance as a; "
             "print(json.dumps({'file': a.__file__, 'modules': sorted(sys.modules)}))")
    done = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=True,
                          env={"PYTHONPATH": str(Path(appliance.__file__).parents[2]), "PATH": "/usr/bin"})
    loaded = json.loads(done.stdout)
    assert loaded["file"] == appliance.__file__
    assert [m for m in loaded["modules"] if any(m == h or m.startswith(h + ".") for h in heavy)] == []


def test_the_copied_constants_equal_their_sources() -> None:
    from agentogami.hosts import owner_access

    assert appliance.OWNER_USER == owner_access.OWNER_USER
    assert appliance.EXIT_SETTINGS == refusals.EXIT_SETTINGS
    assert appliance.ENV_NAME.pattern == host_settings.ENV_NAME.pattern


def test_the_module_runs_as_a_command_and_refuses_in_one_line(tmp_path) -> None:
    env = environ(tmp_path)
    held = lock_volume(Path(env["APPLIANCE_DATA"]))
    try:
        done = subprocess.run([sys.executable, "-m", "agentogami.hosts.appliance"], capture_output=True, text=True,
                              timeout=60, env={**env, "PYTHONPATH": str(Path(appliance.__file__).parents[2]),
                                               "APPLIANCE_PRODUCT_NAME": "acme"})
    finally:
        held.close()
    assert done.returncode == 2
    assert done.stderr.strip() == ("acme appliance: cannot start: another container is using this data volume; "
                                   "stop it first")


# --- the restore the console asks for (Docker feature step 8) -------------------------------------------------------


def asked_restore(tmp_path: Path, *, name: str = "20261026T120000Z-backup.dump") -> str:
    """A backup on the volume and the request file the console writes (`appliance_backup.ask_restore`)."""
    from agentogami.hosts import appliance_backup

    data = tmp_path / "data"
    (data / "backups").mkdir(parents=True, exist_ok=True)
    (data / "backups" / name).write_bytes(b"PGDMP-a-backup")
    appliance_backup.ask_restore(data, name)
    return name


def test_a_restore_asked_for_in_the_console_happens_before_the_agent_starts(tmp_path) -> None:
    """The console only writes the request (`config/restore.json`): the restore itself is a start step, where the
    database has no other connection. It comes before the migrations, so a dump older than this image is brought up
    to it, and before the host, so the agent never serves the database that is about to be replaced."""
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": appliance.EXIT_RESTART}]})
    sup, record = supervisor(tmp_path, processes)
    name = asked_restore(tmp_path)          # the console wrote it before the container was restarted
    sup.start(record)

    order = [label for label, _args in processes.calls]
    assert order.index("pg_restore") < order.index("host")
    statements = [args[-1] for label, args in processes.calls if label == "psql"]
    assert 'ALTER DATABASE "agentogami_restoring" RENAME TO "agentogami"' in statements
    from agentogami.hosts import appliance_backup
    assert appliance_backup.restore_asked(tmp_path / "data") is None     # answered, so a later start does not repeat it
    assert appliance_backup.last_restore(tmp_path / "data") == {
        **appliance_backup.last_restore(tmp_path / "data"), "backup": name, "ok": True}


def test_a_restore_between_two_hosts_brings_the_database_up_to_the_image(tmp_path) -> None:
    """The console's restore stops the host with `EXIT_RESTART`, the same exit the model screen uses. The supervisor
    does the restore with the agent down and then repeats a first start's order over it: migrate, knowledge, host —
    because the dump can be from an older revision than this image's head."""
    older = next(revision for revision in json.loads(image_revisions())["known"] if revision != HEAD)
    make_agent(tmp_path / "agent", day_budget="20.00", knowledge=True)   # so the knowledge step is in the order too
    processes = FakeProcesses(revision=HEAD, spawns={"host": [{"code": appliance.EXIT_RESTART}]})

    def restored(args):     # the dump is from before the last upgrade, as the supervisor's own backups are
        processes.revision = older
        return Finished(0, "", "")

    processes.results["pg_restore"] = restored
    sup, record = supervisor(tmp_path, processes, waits=Waits(stop_after=50))
    sup.start(record)
    assert "pg_restore" not in [label for label, _args in processes.calls]   # nothing was asked for at this start
    first = len(processes.children["host"])
    asked_restore(tmp_path)                                                  # the console, while the agent serves
    assert sup.watch() == 0

    order = [label for label, _args in processes.calls]
    restore_at = order.index("pg_restore")
    assert restore_at > order.index("host")                                  # after the serving host stopped
    # The restored database is at the older revision, so this image's upgrade runs over it, with its own backup first.
    assert order.index("migrate (contract)") > restore_at
    # The marker said this bundle's knowledge was loaded — into the database that has just been replaced.
    assert order.index("knowledge load", restore_at) < order.index("host", restore_at)
    assert len(sorted((tmp_path / "data" / "config").glob("knowledge-*.loaded"))) == 1
    assert len(processes.children["host"]) == first + 1                      # one new host, and not a crash restart
    from agentogami.hosts import appliance_backup
    assert appliance_backup.last_restore(tmp_path / "data")["ok"] is True
    assert appliance_backup.restore_asked(tmp_path / "data") is None


def test_a_restore_that_fails_leaves_the_agent_on_its_own_database(tmp_path) -> None:
    """`pg_restore` failing is not safe mode: the agent's database was never touched, so it starts on it and the owner
    reads the outcome in the console. The request is answered either way, so a restart never retries it by itself."""
    processes = FakeProcesses(revision=HEAD, results={"pg_restore": Finished(1, "", "unsupported version")})
    sup, record = supervisor(tmp_path, processes)
    asked_restore(tmp_path)
    sup.start(record)

    from agentogami.hosts import appliance_backup
    outcome = appliance_backup.last_restore(tmp_path / "data")
    assert outcome["ok"] is False and "kept the database it had" in outcome["reason"]
    assert appliance_backup.restore_asked(tmp_path / "data") is None
    statements = [args[-1] for label, args in processes.calls if label == "psql"]
    assert not any("RENAME TO" in sql for sql in statements)                 # the live database is untouched
    staging = [sql for sql in statements if "agentogami_restoring" in sql]
    assert staging[-1].startswith('DROP DATABASE IF EXISTS "agentogami_restoring"')   # and the half-restored copy is gone
    assert processes.children["host"]                                         # and the agent serves


def test_a_first_start_makes_the_role_and_the_database_and_a_later_one_does_not(tmp_path) -> None:
    """`_prepare_database` asks before it makes, so a warm volume's database is never created over (the fake's
    database list answers as the cluster would; this is the control for the adoption test below)."""
    processes = FakeProcesses(revision=None)
    sup, record = supervisor(tmp_path, processes)
    sup._prepare_cluster()
    sup._start_database()
    sup._prepare_database()
    made = [args[-1] for label, args in processes.calls if label == "psql" and args[-1].startswith("CREATE")]
    assert any(sql.startswith("CREATE ROLE agentogami") for sql in made)
    assert any(sql.startswith("CREATE DATABASE agentogami") for sql in made)
    before = len(processes.calls)
    sup._prepare_database()
    again = [args[-1] for label, args in processes.calls[before:] if label == "psql" and args[-1].startswith("CREATE ")]
    assert [sql for sql in again if "DATABASE" in sql or "ROLE" in sql] == []


def test_a_database_an_interrupted_restore_renamed_away_is_adopted_at_the_next_start(tmp_path) -> None:
    """A container killed between a restore's two renames leaves no `agentogami`, and the client's data under
    `agentogami_before_<stamp>`. The start adopts it instead of making an empty database (the step 8 review, blocker 1)."""
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup._prepare_cluster()
    sup._start_database()
    processes.databases.add("agentogami_before_20261026T180000Z")   # what the killed restore left
    sup._prepare_database()
    statements = [args[-1] for label, args in processes.calls if label == "psql"]
    assert 'ALTER DATABASE "agentogami_before_20261026T180000Z" RENAME TO "agentogami"' in statements
    assert not any(sql.startswith("CREATE DATABASE agentogami ") for sql in statements)   # never an empty one
    assert "agentogami" in processes.databases


def test_a_dump_and_a_restore_step_carry_their_own_deadline(tmp_path) -> None:
    """The recorded times (`appliance_backup.DUMP_TIMEOUT_S`, `RESTORE_TIMEOUT_S`) are real: a step that reaches them
    is ended and reported as a failure, instead of holding the start for ever."""
    from agentogami.hosts import appliance_backup

    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup._prepare_cluster()
    sup._start_database()
    sup._prepare_database()
    asked_restore(tmp_path)
    sup._restore_if_asked()
    assert processes.timeouts["pg_restore"] == appliance_backup.RESTORE_TIMEOUT_S
    appliance_backup.make_backup(tmp_path / "data", sup.settings.run,
                                 run=lambda args, timeout=None: sup._run_for_backup(args, "pg_dump", timeout))
    assert processes.timeouts["pg_dump"] == appliance_backup.DUMP_TIMEOUT_S


def test_the_extensions_the_restore_makes_are_the_ones_the_agents_database_has(tmp_path) -> None:
    """`pg_restore` runs as the agent's role, which may not create an extension, so the staging database is given them
    first. One list, so a migration that adds an extension cannot leave a restore behind (review minor M3)."""
    from agentogami.hosts import appliance_backup

    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup._prepare_cluster()
    sup._start_database()
    sup._prepare_database()
    made = {args[-1] for label, args in processes.calls if label == "psql" and "CREATE EXTENSION" in args[-1]}
    assert made == {f"CREATE EXTENSION IF NOT EXISTS {name} WITH SCHEMA public"
                    for name in appliance_backup.EXTENSIONS}


def test_a_real_step_past_its_deadline_is_ended_and_reported() -> None:
    """`RealProcesses.run` is what the recorded dump and restore times act through, so the deadline is tested on the
    real thing: a child that will not finish is ended, with its own code, and a quick one is untouched."""
    import threading
    import time as clock

    flag = threading.Event()
    begun = clock.monotonic()
    late = RealProcesses().run([sys.executable, "-c", "import time; time.sleep(30)"], label="pg_restore",
                               stopping=flag, timeout=0.6)
    took = clock.monotonic() - begun
    assert late.code == appliance.TIMED_OUT and "was ended" in late.err and took < 10
    quick = RealProcesses().run([sys.executable, "-c", "print('done')"], label="pg_dump", stopping=flag, timeout=30)
    assert quick.code == 0 and quick.out.strip() == "done"


# --- the agent's own providers with no key on this appliance ---------------------------------------------


def test_a_provider_with_no_key_is_closed_so_the_console_opens_and_nothing_is_sent(tmp_path, monkeypatch) -> None:
    """A Go live agent names the platform's providers, whose keys a client's server does not have. Before the host
    refused to start and the owner never reached the console to add a key of their own. Now the provider's address in
    this start's copy is one where nothing listens, its key a placeholder, and the host starts: a call is refused
    inside the container before a byte is sent (no visitor's message reaches anyone's provider), and the console
    is told which provider it is."""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)

    assert processes.children["host"], "the host starts, so the console is served"
    spec, deploy = served_files(processes)
    assert deploy["providers"]["main"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    env = processes.envs["host"]
    assert env["AGENTOGAMI_SECRET_MAIN_KEY"] == appliance.NO_KEY_PLACEHOLDER
    assert env[appliance.KEYLESS_VAR] == "main"
    # The bundle itself is untouched: only this start's copy is closed, and a key added later opens it again.
    shipped = yaml.safe_load((tmp_path / "agent" / "deploy" / "prod.yaml").read_text())
    assert "base_url" not in shipped["providers"]["main"]


def ship(tmp_path: Path, **providers: dict) -> None:
    """The bundle's own providers, written before the supervisor is made (it reads the bundle when it claims the
    volume)."""
    agent = tmp_path / "agent"
    if not agent.exists():
        make_agent(agent, day_budget="20.00")
    path = agent / "deploy" / "prod.yaml"
    deploy = yaml.safe_load(path.read_text())
    deploy["providers"] = providers
    path.write_text(yaml.safe_dump(deploy), encoding="utf-8")


ANTHROPIC = "https://api.anthropic.com"   # the address `sealed` binds each key to


@pytest.mark.parametrize("where", ["environment", "sealed for its address"])
def test_a_provider_with_a_key_is_served_as_it_is(tmp_path, monkeypatch, where) -> None:
    """A key the operator passes (`-e AGENTOGAMI_SECRET_<NAME>`, the agentogami-provided path) or one sealed under the
    provider's own secret name for the provider's own address leaves the provider exactly as the agent ships it."""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    if where == "environment":
        monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "the operator's own key")
    else:
        ship(tmp_path, main={"wire": "anthropic", "base_url": ANTHROPIC + "/", "api_key": {"secret": "main_key"}})
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    if where != "environment":
        sealed(tmp_path, "main_key")
    sup.start(record)
    _spec, deploy = served_files(processes)
    assert deploy["providers"]["main"].get("base_url") in (None, ANTHROPIC + "/")
    assert processes.envs["host"][appliance.KEYLESS_VAR] == ""
    assert processes.envs["host"].get("AGENTOGAMI_SECRET_MAIN_KEY") != appliance.NO_KEY_PLACEHOLDER


@pytest.mark.parametrize("passed", [False, True])
def test_a_key_sealed_for_another_address_never_opens_a_shipped_provider(tmp_path, monkeypatch, capsys, passed) -> None:
    """Review M2: the store binds each key to one address, and the host reads the store before the environment
    (`ChainedSecrets`). A key sealed under the provider's own secret name for another address (the screen's names are
    `<provider>_key`, so a platform deploy file naming `openrouter_key` would meet the owner's OpenRouter key) must never
    send the owner's key, or a visitor's words, to the address the agent was shipped with: the provider is closed, even
    beside a key in the environment, and the log says why."""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    if passed:
        monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "agentogami's key")
    ship(tmp_path, main={"wire": "anthropic", "base_url": "https://platform.example/api/anthropic",
                         "api_key": {"secret": "main_key"}})
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sealed(tmp_path, "main_key")   # sealed for https://api.anthropic.com
    sup.start(record)
    _spec, deploy = served_files(processes)
    assert deploy["providers"]["main"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    assert processes.envs["host"][appliance.KEYLESS_VAR] == "main"
    assert f"the key sealed as main_key may only be sent to {ANTHROPIC}" in capsys.readouterr().out


def test_each_provider_is_decided_on_its_own(tmp_path, monkeypatch, capsys) -> None:
    """Review minor 4: the operator passed agentogami's key for the main role and forgot the embedding one. The main
    provider is served as shipped with the operator's key; only the embedding provider is closed, and the log names the
    variable that would open it (review minor 2: before this start went to safe mode naming it)."""
    monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "agentogami's key")
    monkeypatch.delenv("AGENTOGAMI_SECRET_EMBED_KEY", raising=False)
    ship(tmp_path, main={"wire": "anthropic", "api_key": {"secret": "main_key"}},
         embed={"wire": "openai", "base_url": "https://platform.example/api/openrouter/v1", "api_key": {"secret": "embed_key"}})
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    _spec, deploy = served_files(processes)
    assert "base_url" not in deploy["providers"]["main"]
    assert deploy["providers"]["embed"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    env = processes.envs["host"]
    assert env[appliance.KEYLESS_VAR] == "embed"
    assert env["AGENTOGAMI_SECRET_MAIN_KEY"] == "agentogami's key" and env["AGENTOGAMI_SECRET_EMBED_KEY"] == appliance.NO_KEY_PLACEHOLDER
    out = capsys.readouterr().out
    assert "provider embed has no key on this appliance (AGENTOGAMI_SECRET_EMBED_KEY is not set)" in out
    assert "provider main" not in out


def test_a_blank_key_is_no_key(tmp_path, monkeypatch) -> None:
    """Review minor 3: `-e AGENTOGAMI_SECRET_MAIN_KEY=" "` is no key (the host's resolver strips it and refuses), so the
    provider is closed, not left for the host to refuse and the start to go to safe mode."""
    monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "  ")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert processes.children["host"]
    assert served_files(processes)[1]["providers"]["main"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    assert processes.envs["host"]["AGENTOGAMI_SECRET_MAIN_KEY"] == appliance.NO_KEY_PLACEHOLDER


def test_the_screens_own_providers_are_never_closed(tmp_path, monkeypatch) -> None:
    """Only the providers the agent was shipped with are closed; the screen's own come from the overlay, after
    the closing, and keep what the screen checked when it wrote them (here without a sealed key at all)."""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps(OVERLAY))
    sup.start(record)
    _spec, deploy = served_files(processes)
    assert deploy["providers"]["anthropic"]["base_url"] == "https://api.anthropic.com"
    assert processes.envs["host"][appliance.KEYLESS_VAR] == "main"


PROXIES = ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy")


@pytest.mark.parametrize(("given", "bypass"), [
    ({}, "127.0.0.1"),
    ({"NO_PROXY": "internal.example"}, "internal.example,127.0.0.1"),
    ({"NO_PROXY": "upper.example", "no_proxy": "lower.example"}, "lower.example,127.0.0.1"),   # Python reads no_proxy
    ({"no_proxy": "127.0.0.1, internal.example"}, "127.0.0.1,internal.example"),
])
def test_a_closed_provider_is_never_asked_of_a_proxy(tmp_path, monkeypatch, given, bypass) -> None:
    """Review M1: Docker adds a client's proxy settings (`HTTP_PROXY`, ...) to every container, and a call to the
    closed address would go to the proxy with a visitor's words and the placeholder: a proxy's 502 is not a refused
    connection, so it would not even settle at zero. With a provider closed, the host's environment lists the closed
    address in NO_PROXY and no_proxy, keeping the list Python reads from them now."""
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    for name, value in given.items():
        monkeypatch.setenv(name, value)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    env = processes.envs["host"]
    assert env["NO_PROXY"] == env["no_proxy"] == bypass
    assert env["HTTP_PROXY"] == "http://proxy.example:3128"   # the operator's proxy still carries every other call


def test_with_nothing_closed_the_proxy_settings_are_left_alone(tmp_path, monkeypatch) -> None:
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTOGAMI_SECRET_MAIN_KEY", "the operator's own key")
    monkeypatch.setenv("HTTP_PROXY", "http://proxy.example:3128")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    assert "NO_PROXY" not in processes.envs["host"] and "no_proxy" not in processes.envs["host"]


def test_under_the_hosts_environment_a_closed_call_reaches_no_proxy(tmp_path, monkeypatch) -> None:
    """Review M1, as the gateway's clients see it: httpx (under the anthropic and openai SDKs) reads the proxy settings
    from its environment. A stand-in proxy on loopback counts what reaches it. Without the bypass the call goes to it
    (the control); with the host's environment the connection to the closed address is refused and the proxy sees
    nothing."""
    import socket
    import threading

    import httpx

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(4)
    reached: list[bytes] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            with conn:
                reached.append(conn.recv(256))

    threading.Thread(target=serve, daemon=True).start()
    for name in PROXIES:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{listener.getsockname()[1]}")
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sup.start(record)
    words = b"a visitor's words"
    try:
        with pytest.raises(httpx.HTTPError):   # the control: no bypass, so the proxy is asked
            httpx.post(appliance.CLOSED_PROVIDER_URL + "/v1/messages", content=words, timeout=5)
        assert len(reached) == 1 and b"127.0.0.1:9" in reached[0]
        for name in ("NO_PROXY", "no_proxy"):
            monkeypatch.setenv(name, processes.envs["host"][name])
        with pytest.raises(httpx.ConnectError):
            httpx.post(appliance.CLOSED_PROVIDER_URL + "/v1/messages", content=words, timeout=5)
        assert len(reached) == 1, "nothing more reached the proxy"
    finally:
        listener.close()


SCREEN_ANTHROPIC = {"wire": "anthropic", "base_url": ANTHROPIC, "api_key": {"secret": "anthropic_key"}, "models": {}}


@pytest.mark.parametrize("store", ["reset", "sealed"])
def test_the_placeholder_is_never_the_key_of_a_provider_still_open(tmp_path, monkeypatch, store) -> None:
    """The recheck's R2: a shipped provider and the screen's own share a secret name (`anthropic_key`, the screen's
    name for its Anthropic key). The shipped one is closed; the screen's stays open. After a store reset (the store's
    own message tells the owner to remove it), handing the closed secret the placeholder would let the screen's
    provider start and send visitors' words to Anthropic with a key that is not one: the placeholder is withheld, so
    the host refuses to start without the key and the overlay steps down, as before . With the key sealed for the
    screen's address, both read the sealed key and the shipped one stays closed."""
    for name in ("AGENTOGAMI_SECRET_ANTHROPIC_KEY", "AGENTOGAMI_SECRET_MAIN_KEY"):
        monkeypatch.delenv(name, raising=False)
    ship(tmp_path, main={"wire": "anthropic", "base_url": "https://platform.example/api/anthropic",
                         "api_key": {"secret": "anthropic_key"}})
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    if store == "sealed":
        sealed(tmp_path, "anthropic_key")   # for https://api.anthropic.com, the screen's own address
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps(
        {"version": 1, "roles": {"main": "owner-anthropic:claude-sonnet-4-5"},
         "providers": {"owner-anthropic": SCREEN_ANTHROPIC}}))
    root = sup._client_root(record)
    env = sup._host_environment(record, root)
    deploy = yaml.safe_load((root / "deploy" / "prod.yaml").read_text())
    assert deploy["providers"]["main"]["base_url"] == appliance.CLOSED_PROVIDER_URL
    assert deploy["providers"]["owner-anthropic"]["base_url"] == ANTHROPIC
    assert env[appliance.KEYLESS_VAR] == "main"
    assert env.get("AGENTOGAMI_SECRET_ANTHROPIC_KEY") != appliance.NO_KEY_PLACEHOLDER


def test_a_closed_secret_no_open_provider_names_gets_the_placeholder(tmp_path, monkeypatch) -> None:
    """The control for R2: the bakery agent's case, where the screen's provider has a secret of its own."""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes)
    sealed(tmp_path, "anthropic_key")
    (tmp_path / "data" / "config" / "model-overlay.json").write_text(json.dumps(
        {"version": 1, "roles": {"main": "owner-anthropic:claude-sonnet-4-5"},
         "providers": {"owner-anthropic": SCREEN_ANTHROPIC}}))
    root = sup._client_root(record)
    env = sup._host_environment(record, root)
    assert env["AGENTOGAMI_SECRET_MAIN_KEY"] == appliance.NO_KEY_PLACEHOLDER


def test_the_images_healthcheck_never_asks_a_proxy(tmp_path) -> None:
    """The recheck's R1: Docker gives a container the client's own proxy settings, and the image's healthcheck asked
    127.0.0.1 through them, so behind a proxy the appliance showed as unhealthy (and the image check's stand-in proxy
    counted three probes). The healthcheck, as the Dockerfile writes it, is run here against a stand-in host and a
    stand-in proxy: it reaches the host and the proxy sees nothing; the control, with a plain `urlopen`, asks the proxy."""
    import json as json_module
    import re
    import socket
    import subprocess
    import sys
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    dockerfile = (Path(appliance.__file__).parents[2] / "deploy" / "appliance" / "Dockerfile").read_text()
    command = json_module.loads(re.search(r"^HEALTHCHECK [^\n]*\\\n\s*CMD (\[.*\])$", dockerfile, re.M).group(1))
    assert command[:2] == ["python", "-c"]

    class Healthy(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = b'{"status": "ok"}'
            self.send_response(200 if self.path == "/api/healthz" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    host = ThreadingHTTPServer(("127.0.0.1", 0), Healthy)
    threading.Thread(target=host.serve_forever, daemon=True).start()
    proxy = socket.socket()
    proxy.bind(("127.0.0.1", 0))
    proxy.listen(4)
    asked: list[bytes] = []

    def stand_in() -> None:
        while True:
            try:
                conn, _ = proxy.accept()
            except OSError:
                return
            with conn:
                asked.append(conn.recv(256))

    threading.Thread(target=stand_in, daemon=True).start()
    env = {"PATH": "/usr/bin:/bin", "AGENTOGAMI_PORT": str(host.server_address[1]),
           "HTTP_PROXY": f"http://127.0.0.1:{proxy.getsockname()[1]}", "http_proxy": f"http://127.0.0.1:{proxy.getsockname()[1]}"}
    try:
        control = subprocess.run([sys.executable, "-I", "-c", command[2].replace("o.open(", "urllib.request.urlopen(")],
                                 env=env, capture_output=True, timeout=30)
        assert control.returncode != 0 and len(asked) == 1, "the control asks the proxy"
        probe = subprocess.run([sys.executable, "-I", "-c", command[2]], env=env, capture_output=True, timeout=30)
        assert probe.returncode == 0, probe.stderr.decode()
        assert len(asked) == 1, "the healthcheck never asked the proxy"
    finally:
        host.shutdown()
        proxy.close()


def test_smoke_mode_closes_nothing(tmp_path, monkeypatch) -> None:
    """Smoke mode already points every provider at its own stand-in on 127.0.0.1, which answers. (The copy and the
    host's environment are read directly: a whole smoke start would wait for a real stand-in gateway.)"""
    monkeypatch.delenv("AGENTOGAMI_SECRET_MAIN_KEY", raising=False)
    processes = FakeProcesses(revision=HEAD)
    sup, record = supervisor(tmp_path, processes, APPLIANCE_SMOKE="1", AGENTOGAMI_SECRET_SMOKE_TOKEN="smoke-token")
    root = sup._client_root(record)
    env = sup._host_environment(record, root)
    deploy = yaml.safe_load((root / "deploy" / "prod.yaml").read_text())
    assert deploy["providers"]["main"]["base_url"].startswith(f"http://127.0.0.1:{appliance.GATEWAY_PORT}/")
    assert env[appliance.KEYLESS_VAR] == "" and env["AGENTOGAMI_SECRET_MAIN_KEY"] != appliance.NO_KEY_PLACEHOLDER


def test_the_closed_address_is_inside_the_container_and_the_names_equal_the_model_screens() -> None:
    from urllib.parse import urlsplit

    from agentogami.hosts import model_portal

    assert appliance.KEYLESS_VAR == model_portal.KEYLESS_VAR
    address = urlsplit(appliance.CLOSED_PROVIDER_URL)
    assert address.hostname == appliance.CLOSED_PROVIDER_HOST == "127.0.0.1" and address.port == 9   # loopback, and a
    # port nothing in the image serves (never 0: httpcore reads a zero port as the scheme's default, 80)
    assert appliance.NO_KEY_PLACEHOLDER != model_portal.NO_KEY         # not the keyless local server's placeholder
