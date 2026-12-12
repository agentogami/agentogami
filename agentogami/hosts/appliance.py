"""The supervisor of the one-container agent appliance (Docker feature step 1): `python -m agentogami.hosts.appliance`.

Design: the doc "agentogami: module review and the downloadable agent container", section "Design: one container, one
port, one UI" (https://claude.ai/artifact/6EdsJVdRBD3DeVZqfAhMbe); step 0's measurements and findings:
docs/refactor/handoff/2026-10-26-appliance-spike.md. The image (`deploy/appliance/Dockerfile`) runs this command under
tini, as the unprivileged container user. It stays small (about 45 MB, step 1's measurement): it imports no
kernel, no database driver and no Alembic, and asks a one-shot child for the image's migration revisions. It:

1. checks the data volume is writable and holds an exclusive lock on it, so two containers never share one volume;
2. records which agent owns the volume (`appliance.json`) and refuses a volume made for another agent, an unreadable
   record and a volume holding other data;
3. creates the database cluster on the first start (initdb into `pg.new`, renamed into place only when complete, so a
   kill leaves nothing half made) and writes its two login files on every start: Unix socket only, `peer` logins
   mapped from the container user, so no database password exists;
4. starts PostgreSQL 16 with no TCP listener at all, its socket open to this user only and JIT off;
5. creates the `agentogami` role and database and the `vector` extension (the one step that needs the superuser);
6. migrates only when the database is behind the image: a fresh database is migrated, one at the image's head is left
   alone, one behind it is backed up first (`pg_dump` into `backups/`) and one from a newer image is never touched.
   Only `agentogami migrate --contract` runs: it applies every pending revision in one transaction, so a refusal (work
   of the older release still pending) leaves the database exactly where it was and the older image can start again.
   It runs without a manual stop because of the lock in (1);
7. loads the agent's exported knowledge once per bundle; a failed load is retried at the next start;
8. starts the existing host (`python -m agentogami.hosts`) on one port and restarts it after a crash, with backoff;
9. on SIGTERM stops the step or host in progress (the host drains), then PostgreSQL, inside the container's stop
   timeout (`STOP_TIMEOUT_S`, the `--stop-timeout` the run command gives).

The model screen (step 4, `hosts/model_portal.py`) writes `config/model-overlay.json`, which each start's copy of the
bundle takes; the host stops with exit 75 to be started on it at once, never counted as a crash. When the host
refuses to start with an overlay applied, the overlay is set aside and the one before it, or the bundle's own models,
are served (`_step_down_model_overlay`), so a change can never leave the owner without the console. A provider the
agent was shipped with that this appliance holds no key for is closed in each start's copy, so the host starts and
the owner reaches the console to add a key of their own (`_close_keyless_providers`).

A problem only the owner can fix (no day budget in `prod`, a refused or failed migration, the host refusing its
settings with no model overlay left to set aside, a crash loop, an unexpected error) is **safe mode**: the supervisor stops the agent and serves one page on
the port that says why, with `/api/healthz` answering 503 `safe_mode`, until the container is stopped. The reason is
always our own sentence or the one refusal line our own commands print, which never holds a value
(`hosts/refusals.py`); any other output, and a crash's raw error, stays in the container log.

One container user runs PostgreSQL, the supervisor and the host. The host connects as the `agentogami` role, which owns
the database, as it does in every deployment; the superuser mapping exists for step 5 and the backup. Because the host
runs as the user that owns the database files, the role split is not a security boundary inside the appliance:
separate users for PostgreSQL and the host need a root supervisor and are a later hardening step.

One port (step 2): the image sets `AGENTOGAMI_UI_DIR`, so the host serves the chat page and the widget script itself, with
the Compose package's nginx headers (`hosts/ui_files.py`). When the agent's deploy file declares `public_widget` and the
bundle has no delivery file for the served environment, the supervisor writes one (`_write_delivery`): the chat channel
for the appliance's own address and the owner's sites, its key and secrets made once in `secrets/` on the volume. The
container trusts no `X-Forwarded-For` unless the owner sets `AGENTOGAMI_TRUST_PROXY` behind a proxy of their own.

`python -m agentogami.hosts.appliance backup` and `… restore NAME` are the command line's backup and restore, each in a
container of its own on the volume, with the agent not running (`appliance_backup.py`); the console asks for the same
restore by writing `config/restore.json` and stopping the host with exit 75, so the supervisor puts the backup back
between the two hosts — with nothing connected to the database — and then brings it up to this image exactly as a first
start does (restore, migrate, knowledge, host). A request left over from a stop is answered at the next start.

`python -m agentogami.hosts.appliance stage SOURCE DESTINATION` copies an agent project for the image build with the
filter `agentogami package` applies (`hosts/package.py:_copy_tree`): regular files only, and never an env file, key,
VCS or cache folder, so a project folder the owner ran locally cannot put its keys into the image.

Exit codes: 0, stopped by a signal (also from safe mode); 1, PostgreSQL stopped under a serving agent (a restart policy
starts the container again); 2, refused before the volume was claimed: one line on stderr.

Smoke mode (`APPLIANCE_SMOKE=1`) also starts the offline stand-in model of `agentogami package --up`
(`hosts/package.py:_FAKE_GATEWAY`) on 127.0.0.1 inside the container, points every provider of the deploy file at it
and adds one API token from `AGENTOGAMI_SECRET_SMOKE_TOKEN`, so a smoke chat calls no paid model.

The product's display name comes from `APPLIANCE_PRODUCT_NAME` (the image's `PRODUCT_NAME` build argument), so a rename
changes no code. Every number here is in docs/REFERENCE-PARAMETERS.md, "Agent appliance".

Restart with backoff ported from hermes-agent@0a374d16 tui_gateway/host_supervisor.py:
HostSupervisor._maybe_respawn_after_crash (at most `respawn_max` 3 restarts per 300 s, delay
min(5, 0.25 * 2 ** (n - 1))), with changes: the loop is synchronous, and past the limit the appliance goes to safe mode
instead of only logging. The stop escalation follows the same file's `_terminate_pid` (SIGTERM, wait to a deadline,
then SIGKILL), with PostgreSQL's own fast then immediate shutdown signals in between.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import pwd
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import traceback
from collections import deque
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import NamedTuple, Protocol

import yaml
from pydantic import ValidationError

from agentogami.contracts import BudgetSpec

__all__ = [
    "AgentIdentity", "ApplianceRefused", "ApplianceSettings", "Finished", "RealProcesses", "SafeMode", "StopFlag",
    "Stopped", "Supervisor", "claim_volume", "lock_volume", "main", "prune_backups", "read_agent", "safe_mode_server",
    "stage_bundle", "supersede_backups",
]

DB = ROLE = "agentogami"
# The host's and `agentogami migrate`'s "a setting is missing or refused" (`hosts/refusals.py` EXIT_SETTINGS), and the
# host's environment-name pattern (`hosts/settings.py` ENV_NAME): copied, because importing either module loads the
# kernel's dependencies into this long-lived process (about 130 MB). A test keeps each copy equal to its source.
EXIT_SETTINGS = 2
ENV_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
RECORD = "appliance.json"
MODEL_OVERLAY = "model-overlay.json"  # in config/: the model screen's changes (hosts/model_portal.py, step 4)
# hosts/model_portal.py EXIT_RESTART: the host stopped so the supervisor starts it on new settings (a test keeps it equal).
EXIT_RESTART = 75
# A provider of the agent's own that this appliance holds no key for: its address in this start's copy is one
# where nothing listens, so a call is refused inside the container before a byte is sent, and its key is a placeholder
# so the host can assemble the agent and serve the console. hosts/model_portal.py KEYLESS_VAR names them for the
# console (a test keeps the two equal). The host is in NO_PROXY whenever one is closed.
CLOSED_PROVIDER_HOST = "127.0.0.1"
CLOSED_PROVIDER_URL = f"http://{CLOSED_PROVIDER_HOST}:9"
NO_KEY_PLACEHOLDER = "no-key-on-this-appliance"
KEYLESS_VAR = "AGENTOGAMI_APPLIANCE_KEYLESS"
# The address people open the appliance at, when the owner does not give one: the README's run command publishes the
# container's port as 127.0.0.1:8080. The chat page's calls carry it as their Origin, which the widget must allow.
DEFAULT_PUBLIC_URL = "http://localhost:8080"
# The secret names of the appliance's own chat channel (`deploy/<env>.delivery.yaml` it writes); their values are made
# once per volume in `secrets/` and given to the host as `AGENTOGAMI_SECRET_*` (`adapters/secrets/env.py:variable_for`).
WIDGET_SESSION_SECRET = "appliance_widget_session"
WIDGET_IDENTITY_SECRET = "appliance_widget_identity"
# The sealing key of the owner's connection keys (the host's credential store, `hosts/credentials.py`): made once per volume
# in `secrets/credential-key`, so what the owner entered still opens after a restart or an upgrade on the same volume.
CREDENTIAL_KEY_SECRET = "appliance_credential_key"
# Copied from `hosts/owner_access.py` (importing it loads FastAPI here; a test keeps it equal): the owner's user, who owns the
# connection keys the owner enters, as Go live's staff user owns them on a served agent.
OWNER_USER = "owner"
# Copied from `hosts/delivery.py` (WIDGET_SCOPES, what a widget may ever grant) and `hosts/golive_deployer.py`
# (VISITOR_ROLE, WIDGET_TITLE_CHARS), because importing either loads the kernel's dependencies here; a test keeps them
# equal. DEFAULT_VISITOR_SCOPES is Go live's grant for an export with neither `visitor_scopes` nor a delivery file,
# without `tools.read` (docs/REFERENCE-PARAMETERS.md, "Agent appliance").
WIDGET_SCOPES = frozenset({"text.read", "knowledge.read", "tools.read", "woocommerce.read", "woocommerce.write",
                           "visitor.read", "connectors.write", "memory.read", "memory.write", "handoff.ask"})
VISITOR_ROLE = "visitor"
WIDGET_TITLE_CHARS = 80
DEFAULT_VISITOR_SCOPES = ("text.read", "knowledge.read")
EXPORT_REPORT_LIMIT = 1 << 20  # golive_deployer reads export-report.json with read_json(limit=1 << 20)
GATEWAY_PORT = 9000  # smoke mode's stand-in model, 127.0.0.1 only (`hosts/package.py:_FAKE_GATEWAY`'s port)

# docs/REFERENCE-PARAMETERS.md, "Agent appliance".
STOP_TIMEOUT_S = 70.0  # the run command's --stop-timeout: docker's SIGKILL comes this long after its SIGTERM
HOST_STOP_S = 60.0  # the package's stop_grace_period; the host's whole stop is at most 53 s (`hosts/__main__.py`)
PG_FAST_STOP_S = 5.0  # PostgreSQL's fast shutdown (SIGINT), then its immediate one (SIGQUIT, crash-safe by the WAL)
PG_IMMEDIATE_STOP_S = 2.0
KILL_WAIT_S = 0.5  # after a SIGKILL, which cannot be refused
STEP_STOP_S = 10.0  # a start step in progress (a migration, a backup) after SIGTERM
PG_READY_S = 120.0  # PostgreSQL may replay its WAL after a kill before it answers
POLL_S = 0.2
TIMED_OUT = 124  # the code a step that ran out of time is reported with (what `timeout(1)` uses; console.run_pg_dump)
STOP_CHECK_S = 0.05  # how often a wait looks at the stop flag a signal sets
RESTART_WINDOW_S = 300.0
RESTART_MAX = 3
BACKUPS_KEPT = 3
GATEWAY_READY_S = 30.0  # smoke mode's stand-in model
STDERR_TAIL_LINES = 20  # the host's last stderr lines kept for its refusal (only the last one is shown)
READER_JOIN_S = 2.0  # waiting for the host's stderr reader to reach its last line
LOG_TAIL_CHARS = 400  # a failed setup command's stderr in the container log
MIGRATE_LOG_TAIL_CHARS = 2000  # a failed migration's stderr in the container log
CLIENT_ID_CHARS = 40
KNOWLEDGE_MARKER_HEX = 16
SAFE_MODE_CLIENT_TIMEOUT_S = 10.0  # a safe-mode page client that sends nothing is dropped

# A fresh volume may hold only these: the lock, an interrupted first claim's temporary record, a file system's own.
_FRESH_VOLUME = frozenset({".lock", f".{RECORD}.tmp", "lost+found"})
_REFUSAL_PREFIXES = ("agentogami: cannot start: ", "agentogami migrate: ")
_NO_REFUSAL_LINE = "it gave no reason this page may show; the container log has it."
# The backups this supervisor writes, and the only files in `backups/` it ever deletes.
_BACKUP_NAME = re.compile(r"^(\d{8}T\d{6}Z)-from-(.+)-to-(.+)\.dump$")


class ApplianceRefused(Exception):
    """The appliance cannot use this volume or its settings: exit 2, one line, nothing started."""


class SafeMode(Exception):
    """A problem the owner must fix: the agent stays stopped and the port says why."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Stopped(Exception):
    """A stop signal arrived during a start step."""


class StopFlag:
    """The stop request: set by a signal handler, read by every wait. A plain attribute and no lock, because a handler
    taking `threading.Event`'s lock while the interrupted main thread holds it would deadlock the stop."""

    def __init__(self) -> None:
        self._set = False

    def set(self) -> None:
        self._set = True

    def is_set(self) -> bool:
        return self._set

    def wait(self, timeout: float | None = None) -> bool:
        end = None if timeout is None else time.monotonic() + timeout
        while not self._set:
            left = STOP_CHECK_S if end is None else end - time.monotonic()
            if left <= 0:
                return False
            time.sleep(min(left, STOP_CHECK_S))
        return True


class Finished(NamedTuple):
    code: int
    out: str
    err: str


class Child(Protocol):
    def poll(self) -> int | None: ...
    def send_signal(self, sig: int) -> None: ...
    def wait(self, timeout: float) -> int: ...
    def kill(self) -> None: ...
    def kill_group(self) -> None: ...
    def refusal(self) -> str: ...


class Processes(Protocol):
    """How the supervisor runs commands: `RealProcesses` in the image, a fake process table in the tests."""

    def run(self, args: Sequence[str], *, env: Mapping[str, str] | None = None, label: str,
            stopping: StopFlag, timeout: float | None = None) -> Finished: ...

    def spawn(self, args: Sequence[str], *, env: Mapping[str, str] | None = None, label: str,
              capture: bool = False, own_group: bool = False) -> Child: ...


@dataclass(frozen=True)
class AgentIdentity:
    name: str
    version: str


@dataclass(frozen=True)
class ApplianceSettings:
    product: str
    data: Path
    run: Path
    agent: Path
    env: str
    smoke: bool
    day_budget: str | None
    public_url: str
    widget_origins: tuple[str, ...]
    bind: str
    port: int
    user: str

    @classmethod
    def from_env(cls, environ: Mapping[str, str]) -> ApplianceSettings:
        env = environ.get("AGENTOGAMI_ENV", "prod")
        if not ENV_NAME.match(env):
            raise ApplianceRefused("AGENTOGAMI_ENV is not an environment name such as dev, test or prod")
        try:
            port = int(environ.get("AGENTOGAMI_PORT", "8080"))
        except ValueError:
            port = -1
        if not 0 <= port <= 65535:
            raise ApplianceRefused("AGENTOGAMI_PORT is not a port number")
        try:
            user = pwd.getpwuid(os.getuid()).pw_name
        except KeyError:
            raise ApplianceRefused(f"the container user (uid {os.getuid()}) has no name in /etc/passwd; run the image "
                                   "as its own user") from None
        return cls(product=environ.get("APPLIANCE_PRODUCT_NAME", "").strip() or "agentogami",
                   data=Path(environ.get("APPLIANCE_DATA", "/data")),
                   run=Path(environ.get("APPLIANCE_RUN", "/run/agentogami")),
                   agent=Path(environ.get("APPLIANCE_AGENT", "/app/agent")), env=env,
                   smoke=environ.get("APPLIANCE_SMOKE") == "1",
                   day_budget=environ.get("APPLIANCE_DAY_BUDGET", "").strip() or None,
                   public_url=environ.get("APPLIANCE_PUBLIC_URL", "").strip() or DEFAULT_PUBLIC_URL,
                   widget_origins=tuple(o.strip() for o in environ.get("APPLIANCE_WIDGET_ORIGINS", "").split(",")
                                        if o.strip()),
                   bind=environ.get("AGENTOGAMI_BIND", "0.0.0.0"), port=port, user=user)

    @property
    def pg_data(self) -> Path:
        return self.data / "pg"

    @property
    def database_url(self) -> str:
        return f"postgresql+psycopg://{ROLE}@/{DB}?host={self.run}"


_START = time.monotonic()
_PRODUCT = ["agentogami"]


def log(message: str) -> None:
    print(f"{_PRODUCT[0]} appliance [{time.monotonic() - _START:7.2f}s]: {message}", flush=True)


# --- the volume ----------------------------------------------------------------------------------------------------


class VolumeLock:
    def __init__(self, handle: int) -> None:
        self._handle = handle

    def close(self) -> None:
        if self._handle >= 0:
            os.close(self._handle)
            self._handle = -1


def lock_volume(data: Path) -> VolumeLock:
    """An exclusive `flock` on the volume, held while this process lives: a second container is refused. The
    descriptor is not inherited, so no child keeps the volume locked after the supervisor ends."""
    import fcntl

    probe = data / ".write-test"
    try:
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
    except OSError as error:
        raise ApplianceRefused(f"the data volume {data} is not writable ({error.strerror})") from None
    handle = os.open(data / ".lock", os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(handle)
        raise ApplianceRefused("another container is using this data volume; stop it first") from None
    return VolumeLock(handle)


def read_agent(folder: Path) -> AgentIdentity:
    try:
        spec = yaml.safe_load((folder / "agent.yaml").read_text(encoding="utf-8"))
        return AgentIdentity(str(spec["name"]), str(spec.get("version") or ""))
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        raise ApplianceRefused(f"the image holds no readable agent at {folder}/agent.yaml") from None


def _sync_folder(folder: Path) -> None:
    """Make a rename in `folder` survive a power loss, not only a kill."""
    handle = os.open(folder, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_whole(path: Path, text: str) -> None:
    """Write a file so a kill or a power loss leaves either the old or the new content, never half of it."""
    partial = path.with_name(f".{path.name}.tmp")
    with open(partial, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, path)
    _sync_folder(path.parent)


def credential_owner(folder: Path) -> tuple[str, str, str] | None:
    """The one identity (client, account, user) that approved the agent's connectors, kept queries, custom tools that
    write and connected MCP servers (the export report's inventory names it beside each), or None when no such tool names one,
    or more than one does. Their code reads the keys of exactly that person, so an appliance whose owner is that person can be
    given those keys; any other owner could enter them, and no tool would read them."""
    inventory = _inventory(folder)
    owners = set()
    for kind in ("http_connectors", "queries", "client_mcp", "custom_tools"):
        for item in inventory.get(kind) or ():
            found = (item.get("owner") if kind == "custom_tools" else item) if isinstance(item, dict) else None
            if isinstance(found, dict):
                owners.add(tuple(found.get(key) for key in ("client_id", "tenant_id", "subject_id")))
    if len(owners) != 1:
        if len(owners) > 1:
            log("this agent's connections were approved by more than one person; the keys you enter on it are read only by "
                "the tools you approved yourself")
        return None
    owner = owners.pop()
    if not all(isinstance(part, str) and part.isprintable() and part.strip() == part and 0 < len(part) <= 128
               for part in owner) or not ENV_NAME.match(owner[0]) or owner[1] == "*":
        return None
    return owner


def claim_volume(data: Path, agent: AgentIdentity, owner: tuple[str, str, str] | None = None) -> dict:
    """The volume's owner record: made on a fresh volume, checked on every later start. `owner` (`credential_owner`) is who
    the appliance's owner is on a fresh volume: the client, account and user that approved the agent's connections. A volume
    keeps the identity it was made with, so an update never strands what it recorded."""
    path = data / RECORD
    if path.exists():
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(record, dict) or not isinstance(record.get("agent"), str):
                raise ValueError
        except (OSError, ValueError):
            raise ApplianceRefused(f"the volume's {RECORD} cannot be read, so its owner is unknown; give this agent "
                                   "a new volume, or restore the record") from None
        if record["agent"] != agent.name:
            raise ApplianceRefused("this data volume belongs to another agent; give this agent its own volume")
    else:
        other = sorted(p.name for p in data.iterdir() if p.name not in _FRESH_VOLUME)
        if other:
            raise ApplianceRefused("this data volume is not empty and was not made for an agent; give this agent a "
                                   "new volume")
        client_id = re.sub(r"[^a-z0-9-]+", "-", agent.name.lower()).strip("-")[:CLIENT_ID_CHARS] or "agent"
        record = {"agent": agent.name, "client_id": client_id if owner is None else owner[0],
                  "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        if owner is not None:
            record["owner"] = [owner[1], owner[2]]
    record["agent_version"] = agent.version
    _write_whole(path, json.dumps(record, indent=2) + "\n")
    for folder in ("artifacts", "backups", "config", "logs"):
        (data / folder).mkdir(exist_ok=True)
    return record


def owner_of(record: dict) -> tuple[str, str]:
    """The owner's (account, user) on this volume: the identity `claim_volume` adopted, else the client's own account and
    `owner`. The widget's visitors, the knowledge and the owner's connection keys belong to that account."""
    found = record.get("owner")
    if isinstance(found, list) and len(found) == 2 and all(isinstance(part, str) and part for part in found):
        return found[0], found[1]
    return str(record["client_id"]), OWNER_USER


def _backups(folder: Path) -> list[Path]:
    return sorted(path for path in folder.iterdir() if _BACKUP_NAME.match(path.name))


def supersede_backups(folder: Path, newest: Path) -> None:
    """A new backup replaces the older ones of the same upgrade (same from and to revisions): the database was at the
    same revision, so the new one holds the same schema and newer data. A failed upgrade retried at every start thus
    never pushes out the backup of an earlier upgrade."""
    match = _BACKUP_NAME.match(newest.name)
    assert match is not None
    for old in _backups(folder):
        other = _BACKUP_NAME.match(old.name)
        if old != newest and other is not None and other.groups()[1:] == match.groups()[1:]:
            old.unlink()


def prune_backups(folder: Path, keep: int) -> None:
    """After a successful upgrade, keep the newest `keep` of this supervisor's backups; any other file stays."""
    for old in _backups(folder)[:-keep or None]:
        old.unlink()


# --- processes -----------------------------------------------------------------------------------------------------


class _RealChild:
    def __init__(self, process: subprocess.Popen, capture: bool) -> None:
        self._process = process
        self._lines: deque[str] = deque(maxlen=STDERR_TAIL_LINES)
        self._reader: threading.Thread | None = None
        if capture:
            self._reader = threading.Thread(target=self._tee, daemon=True)
            self._reader.start()

    def _tee(self) -> None:
        assert self._process.stderr is not None
        for line in self._process.stderr:  # the child's log stays in the container log
            sys.stderr.write(line)
            if line.strip():
                self._lines.append(line.strip())

    def poll(self) -> int | None:
        return self._process.poll()

    def send_signal(self, sig: int) -> None:
        if self._process.poll() is None:
            self._process.send_signal(sig)

    def wait(self, timeout: float) -> int:
        return self._process.wait(timeout)

    def kill(self) -> None:
        if self._process.poll() is None:
            self._process.kill()

    def kill_group(self) -> None:
        """End what the child left behind (an MCP server, a tool's process): it led its own process group."""
        try:
            os.killpg(self._process.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass

    def refusal(self) -> str:
        if self._reader is not None:
            self._reader.join(timeout=READER_JOIN_S)
        return self._lines[-1] if self._lines else ""


class RealProcesses:
    def run(self, args: Sequence[str], *, env: Mapping[str, str] | None = None, label: str,
            stopping: StopFlag, timeout: float | None = None) -> Finished:
        """One command, until it finishes, the container stops, or `timeout` runs out. A step with a deadline (a dump
        or a restore of a database that will not read) is ended and reported, never waited on for ever."""
        process = subprocess.Popen(list(args), env=None if env is None else dict(env), stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, text=True)
        deadline = None if timeout is None else time.monotonic() + timeout
        late = False
        while True:
            try:
                out, err = process.communicate(timeout=POLL_S)
                return Finished(process.returncode, out, err)
            except subprocess.TimeoutExpired:
                if deadline is not None and time.monotonic() > deadline:
                    late = True
                elif not stopping.is_set():
                    continue
            if late:
                log(f"{label} took longer than {timeout:.0f}s and was ended")
            process.terminate()
            try:
                out, err = process.communicate(timeout=STEP_STOP_S)
            except subprocess.TimeoutExpired:
                process.kill()
                out, err = process.communicate()
            if late:   # its own code, because a step that ran out of time did not do its work
                return Finished(TIMED_OUT, out, f"{err}\nit took longer than {timeout:.0f}s and was ended")
            return Finished(process.returncode, out, err)

    def spawn(self, args: Sequence[str], *, env: Mapping[str, str] | None = None, label: str,
              capture: bool = False, own_group: bool = False) -> _RealChild:
        process = subprocess.Popen(list(args), env=None if env is None else dict(env),
                                   stderr=subprocess.PIPE if capture else None, text=True, start_new_session=own_group)
        return _RealChild(process, capture)


def _stop(child: Child | None, steps: Sequence[tuple[int, float]], name: str) -> None:
    """Send each signal and wait up to its time; past the last one, SIGKILL."""
    # Ported from hermes-agent@0a374d16 tui_gateway/host_supervisor.py:HostSupervisor._terminate_pid, with changes:
    # several signals in turn (PostgreSQL's fast, then immediate shutdown) before the SIGKILL.
    if child is None or child.poll() is not None:
        return
    begun = time.monotonic()
    for sig, limit in steps:
        child.send_signal(sig)
        try:
            code = child.wait(limit)
            log(f"{name} stopped in {time.monotonic() - begun:.2f}s (exit {code})")
            return
        except subprocess.TimeoutExpired:
            continue
    child.kill()
    try:
        child.wait(KILL_WAIT_S)
    except subprocess.TimeoutExpired:
        pass
    log(f"{name} did not stop in time and was killed" if steps else f"{name} stopped (SIGKILL)")


def _inventory(root: Path) -> dict:
    """The export report's `inventory` (05.44), or nothing when the bundle has none or it does not read."""
    path = root / "export-report.json"
    try:
        if path.stat().st_size > EXPORT_REPORT_LIMIT:  # Go live reads it with the same cap
            return {}
        report = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    inventory = report.get("inventory") if isinstance(report, dict) else None
    return inventory if isinstance(inventory, dict) else {}


def apply_model_overlay(spec: dict, deploy: dict, overlay: dict) -> None:
    """hosts/model_portal.py:apply_overlay, copied (a test keeps them equal): the overlay's providers into the deploy
    file and its roles into the agent file."""
    providers = deploy.setdefault("providers", {})
    for name, provider in (overlay.get("providers") or {}).items():
        providers[name] = provider
    models = spec.setdefault("models", {})
    for role, target in (overlay.get("roles") or {}).items():
        models.setdefault(role, {})["model"] = target


def _sealed_key_addresses(path: Path) -> dict[str, str]:
    """Each key sealed on the Models screen (`hosts/provider_keys.py`'s file) by name, with the one address it may be
    sent to, read without opening the store: nothing here may make the store's sealing key."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
        return {str(name): str((entry or {}).get("address") or "").rstrip("/")
                for name, entry in (found.get("keys") or {}).items()}
    except (OSError, ValueError, AttributeError, TypeError):
        return {}


def _secret_variable(name: str) -> str:
    """The variable the host's `EnvSecretResolver` reads a `{secret: name}` from (`adapters/secrets/env.py`: copied, as
    EXIT_SETTINGS is; a test keeps them equal)."""
    return "AGENTOGAMI_SECRET_" + re.sub(r"[^A-Z0-9]", "_", name.upper())


def _origin_of(url: str) -> str:
    """`scheme://host[:port]` of an address, which is what a browser sends as `Origin`."""
    match = re.match(r"^(https?://[^/?#\s]+)", url.strip())
    if match is None:
        raise SafeMode("APPLIANCE_PUBLIC_URL is not an address such as http://localhost:8080 or https://chat.example.com.")
    return match.group(1).lower()


def _refusal_line(text: str) -> str:
    """The one-line refusal our own commands print last, without its prefix. Any other last line (a traceback, a
    library's message) may hold a value, so it is never shown: a fixed sentence points to the log."""
    line = next((part.strip() for part in reversed(text.splitlines()) if part.strip()), "")
    for prefix in _REFUSAL_PREFIXES:
        if line.startswith(prefix) and line[len(prefix):].strip():
            return line[len(prefix):]
    return _NO_REFUSAL_LINE


# The image's migration graph, read by a one-shot child so this process never imports Alembic or the kernel.
_REVISIONS = ("import json; from alembic.script import ScriptDirectory; "
              "from agentogami.kernel.state.migrate import alembic_config; "
              "s = ScriptDirectory.from_config(alembic_config()); "
              "print(json.dumps({'head': s.get_current_head(), "
              "'known': sorted(r.revision for r in s.walk_revisions())}))")


# --- the supervisor ------------------------------------------------------------------------------------------------


class Supervisor:
    """The start steps, the watch over the running agent and the stop. `wait(seconds)` returns True once a stop is
    asked for (the stop event's own wait in the image); `clock` measures the restart window."""

    def __init__(self, settings: ApplianceSettings, processes: Processes, *,
                 wait: Callable[[float], bool] | None = None, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self.processes = processes
        self.stopping = StopFlag()
        self._wait = wait or self.stopping.wait
        self._clock = clock
        self.database: Child | None = None
        self.gateway: Child | None = None
        self.host: Child | None = None
        self.env: dict[str, str] = {}
        self._secret_env: dict[str, str] = {}
        self._keyless: list[tuple[str, str]] = []  # (provider, secret) this start closed (`_close_keyless_providers`)
        self._record: dict = {}
        self._overlay_moves: list[tuple[Path, Path]] = []  # this round's step downs (`_step_down_model_overlay`)
        self._restarts: list[float] = []

    # One-shot commands. A stop that arrives during one ends it (`RealProcesses.run`) and the start.
    def _step(self, args: Sequence[str], label: str, env: Mapping[str, str] | None = None,
              timeout: float | None = None) -> Finished:
        begun = time.monotonic()
        log(f"{label} started")
        done = self.processes.run(args, env=env, label=label, stopping=self.stopping, timeout=timeout)
        if self.stopping.is_set():
            raise Stopped()
        log(f"{label} finished in {time.monotonic() - begun:.2f}s (exit {done.code})")
        return done

    def _psql(self, sql: str, database: str = "postgres", role: str | None = None,
              while_stopping: bool = False) -> str:
        """One `psql` statement. A stop ends the start after it, as every step does — except for `while_stopping`,
        which a restore uses for the reads that decide what it records: PostgreSQL is still up at that moment (it is
        stopped later, in `shutdown`), and a statement refused for us would make the restore lie about itself."""
        args = ["psql", "-h", str(self.settings.run), "-d", database, "-v", "ON_ERROR_STOP=1", "-tAc", sql]
        if role is not None:
            args[1:1] = ["-U", role]
        done = self.processes.run(args, env=None, label="psql",
                                  stopping=threading.Event() if while_stopping else self.stopping)
        if self.stopping.is_set() and not while_stopping:
            raise Stopped()
        if done.code != 0:
            log(f"psql failed ({done.code}): {done.err.strip()[-LOG_TAIL_CHARS:]}")
            raise SafeMode("The database refused a setup step. The container log has PostgreSQL's reason.")
        return done.out.strip()

    def start(self, record: dict) -> None:
        self._prepare_cluster()
        self._start_database()
        self._prepare_database()
        self._record = record
        root = self._client_root(record)
        self.env = self._host_environment(record, root)
        if self.settings.smoke:
            self._start_gateway()
        self._restore_if_asked()
        self._migrate()
        self._load_knowledge()
        self._spawn_host()

    def _prepare_cluster(self) -> None:
        pg, fresh = self.settings.pg_data, self.settings.data / "pg.new"
        if fresh.exists():
            shutil.rmtree(fresh)
            log("removed the database folder of an interrupted first start")
        if not (pg / "PG_VERSION").exists():
            if pg.exists():
                raise SafeMode("The database folder on the volume is incomplete. Restore the volume from a backup.")
            done = self._step(["initdb", "-D", str(fresh), "--encoding=UTF8", "--locale=C.UTF-8",
                               "--auth-local=peer", "--auth-host=reject"], "initdb")
            if done.code != 0:
                log(f"initdb failed: {done.err.strip()[-LOG_TAIL_CHARS:]}")
                raise SafeMode("The database could not be created. The container log has the reason.")
            self._write_login_files(fresh)
            os.rename(fresh, pg)
            _sync_folder(self.settings.data)
        self._write_login_files(pg)

    def _write_login_files(self, pg: Path) -> None:
        _write_whole(pg / "pg_hba.conf", "# The appliance: Unix socket only, peer logins mapped below.\n"
                                         "local all all peer map=appliance\n")
        user = self.settings.user
        _write_whole(pg / "pg_ident.conf", f"appliance {user} {user}\nappliance {user} {ROLE}\n")

    def _start_database(self) -> None:
        self.database = self.processes.spawn(
            ["postgres", "-D", str(self.settings.pg_data), "-c", "listen_addresses=",
             "-c", f"unix_socket_directories={self.settings.run}", "-c", "unix_socket_permissions=0700",
             "-c", "jit=off"], label="postgres")
        deadline = self._clock() + PG_READY_S
        while True:
            if self.database.poll() is not None:
                raise SafeMode("The database stopped while starting. The container log has PostgreSQL's reason.")
            ready = self.processes.run(["pg_isready", "-q", "-h", str(self.settings.run), "-d", "postgres"],
                                       label="pg_isready", stopping=self.stopping)
            if ready.code == 0:
                log("PostgreSQL is ready on its socket")
                return
            if self._clock() >= deadline:
                raise SafeMode(f"The database did not answer within {PG_READY_S:.0f} s. The container log has "
                               "PostgreSQL's reason.")
            if self._wait(POLL_S):
                raise Stopped()

    def _prepare_database(self) -> None:
        from agentogami.hosts import appliance_backup

        if self._psql(f"SELECT 1 FROM pg_roles WHERE rolname = '{ROLE}'") != "1":
            self._psql(f"CREATE ROLE {ROLE} LOGIN")
        if self._psql(f"SELECT 1 FROM pg_database WHERE datname = '{DB}'") != "1":
            # A restore renames the agent's database away and the restored one into its place. A container killed
            # between the two leaves no `agentogami`, and a new empty one here would be the loss the restore's own
            # order exists to prevent: the data that was renamed away is adopted instead (step 8).
            adopted = appliance_backup.adopt_interrupted_restore(
                lambda sql, database: self._psql(sql, database=database), DB, log)
            if adopted is None:
                self._psql(f"CREATE DATABASE {DB} OWNER {ROLE}")
        for extension in appliance_backup.EXTENSIONS:
            self._psql(f"CREATE EXTENSION IF NOT EXISTS {extension} WITH SCHEMA public", database=DB)
        appliance_backup.sweep_partials(self.settings.data)   # a dump a stopped container left half-written
        # What a restore left behind: a copy it renamed away, or a staging database it did not get to drop. Each
        # holds the room of a whole database, so it is never removed here and the owner is told it is there.
        for over in appliance_backup.left_over_databases(lambda sql, database: self._psql(sql, database=database), DB):
            log(f"the database {over} was left behind by a restore; it takes the room of a whole database, and "
                f"`psql -d postgres -c 'DROP DATABASE \"{over}\"'` in the container removes it")

    def _client_root(self, record: dict) -> Path:
        """A fresh copy of the read-only bundle, with the owner's day budget, the chat channel's delivery file and smoke
        mode's overlay when asked.

        `prod` refuses an agent without a finite day budget (design 9.1), and the exports made for Go live, which
        serves in `dev`, carry none: `APPLIANCE_DAY_BUDGET` fills a missing one and never replaces the agent's own."""
        root = self.settings.run / "client"
        shutil.rmtree(root, ignore_errors=True)
        shutil.copytree(self.settings.agent, root)
        # Before the overlay: only the providers the agent was shipped with, never the screen's own.
        self._keyless = [] if self.settings.smoke else self._close_keyless_providers(root)
        self._apply_model_overlay(root)
        spec_file = root / "agent.yaml"
        spec = yaml.safe_load(spec_file.read_text(encoding="utf-8"))
        budget = spec.setdefault("budget", {}) or {}
        if budget.get("per_deployment_day") is None and self.settings.env == "prod":
            amount = self.settings.day_budget
            if amount is None:
                raise SafeMode("This agent has no day budget, and a production agent needs one. Start the container "
                               "with APPLIANCE_DAY_BUDGET set to the most it may spend in a day, such as 20.00.")
            try:  # the spec's own money type decides what an amount is; zero would refuse every run
                checked = BudgetSpec.model_validate({"currency": budget.get("currency") or "USD",
                                                     "per_deployment_day": amount})
                valid = checked.per_deployment_day is not None and checked.per_deployment_day > 0
            except ValidationError:
                valid = False
            if not valid:
                raise SafeMode("APPLIANCE_DAY_BUDGET is not a positive amount such as 20.00.")
            budget["per_deployment_day"] = amount
            budget.setdefault("currency", "USD")
            spec["budget"] = budget
            spec_file.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
            log(f"day budget {amount} {budget['currency']} from APPLIANCE_DAY_BUDGET")
        elif self.settings.day_budget is not None and budget.get("per_deployment_day") is not None:
            log("the agent has its own day budget; APPLIANCE_DAY_BUDGET is not used")
        if self.settings.smoke:
            deploy_file = root / "deploy" / f"{self.settings.env}.yaml"
            deploy = yaml.safe_load(deploy_file.read_text(encoding="utf-8"))
            for provider in deploy["providers"].values():
                provider["base_url"] = f"http://127.0.0.1:{GATEWAY_PORT}/{provider['wire']}"
            identity = deploy.setdefault("identity", {"tokens": []})
            identity.setdefault("tokens", []).append({  # the client's own account: the one the knowledge is loaded for
                "token": {"secret": "smoke_token"}, "account": owner_of(record)[0], "user": "smoke",
                "scopes": ["text.read", "knowledge.read", "tools.read"], "roles": []})
            deploy_file.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
        self._bind_shop(root, record)
        self._bind_mail(root, record)
        self._secret_env ={**self._write_delivery(root, record), **self._credential_store(root)}
        return root

    def _bind_shop(self, root: Path, record: dict) -> None:
        """The shop's key pair belongs to the owner (`deploy/<env>.woocommerce.yaml`): the export leaves out who owns it, and Go
        live's deployer names its staff identity there (`golive_deployer._rewrite_deploy`); here that person is the owner, who
        enters the pair on this host. A file that names its owner is served as shipped."""
        path = root / "deploy" / f"{self.settings.env}.woocommerce.yaml"
        if not path.is_file():
            return
        shop = yaml.safe_load(path.read_text(encoding="utf-8"))
        if not isinstance(shop, dict) or ("account" in shop and "user" in shop):
            return  # the host refuses a file that does not read, naming it
        account, user = owner_of(record)
        shop.update(account=account, user=user)
        path.write_text(yaml.safe_dump(shop, sort_keys=False), encoding="utf-8")
        log("the shop's key pair is the owner's: enter it on this agent (RUNBOOK.md, \"Connection keys\")")

    def _bind_mail(self, root: Path, record: dict) -> None:
        """An agent that emails sends from the owner's own mail account, entered on this host (`hosts/email.py`: the file
        names whose `smtp` card it is). An export made for Go live says `relay: platform`, and no platform polls a container's
        outbox: each email would wait out its relay and stop the run with an unknown outcome. Until the owner enters the account,
        a send says plainly that it is not entered, and nothing is sent. A file that names its owner is served as shipped."""
        spec = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8")) or {}
        if "email" not in (spec.get("capabilities") or {}):
            return
        path = root / "deploy" / f"{self.settings.env}.email.yaml"
        shipped = yaml.safe_load(path.read_text(encoding="utf-8")) if path.is_file() else None
        if shipped not in (None, {"relay": "platform"}):
            return  # the host refuses a file that does not read, naming it
        account, user = owner_of(record)
        path.write_text(yaml.safe_dump({"account": account, "user": user}), encoding="utf-8")
        log("email goes out from your own mail account once you enter it on this agent (RUNBOOK.md, \"Connection keys\"); "
            "until then the agent says its mail account is not connected")

    def _credential_store(self, root: Path) -> dict[str, str]:
        """The host's credential store for the keys the owner enters (a shop's pair, a connector's key, a database login, a
        mail account): an export carries their names only (`credentials: null`), and without a sealing key the host has no
        store and refuses every entry. The key is made once per volume and reaches the host as a variable, never in a file
        it serves. A bundle that names its own sealing key keeps it (its variable is the owner's to give)."""
        deploy_file = root / "deploy" / f"{self.settings.env}.yaml"
        deploy = yaml.safe_load(deploy_file.read_text(encoding="utf-8")) or {}
        if deploy.get("credentials"):
            return {}
        folder = self.settings.data / "secrets"
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
        path = folder / "credential-key"
        if not path.is_file():
            _write_whole(path, secrets.token_urlsafe(32) + "\n")
        os.chmod(path, 0o600)
        deploy["credentials"] = {"active_key_id": "v1", "keys": {"v1": {"secret": CREDENTIAL_KEY_SECRET}}}
        deploy_file.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
        return {_secret_variable(CREDENTIAL_KEY_SECRET): path.read_text(encoding="utf-8").strip()}

    def _close_keyless_providers(self, root: Path) -> list[tuple[str, str]]:
        """The providers the agent was shipped with that this appliance has no key for, closed in this start's copy
        (as amends it).

        An agent made for Go live names the platform's providers, whose keys a client's server does not have. Without
        them the host refuses to start, and the owner never reaches the console where they add a key of their own. A
        placeholder key alone would let it start, and then send a visitor's message to a provider (agentogami's own
        gateway among them, which forbids) with a key that is not one. So each such provider's address becomes one
        where nothing listens: the gateway's connection is refused inside the container, no byte is sent, the attempt
        settles at zero, and the console says which roles wait for a key. A provider stays as shipped with
        a key in the environment (`AGENTOGAMI_SECRET_<NAME>`, the agentogami-provided path), or with a key sealed under the
        same name for the provider's own address. The host reads the sealed store first (`ChainedSecrets`), so a key
        sealed under that name for another address closes it even beside one in the environment: a sealed key goes
        only where it was sealed for, and a provider shipped without an address has none to match."""
        deploy_file = root / "deploy" / f"{self.settings.env}.yaml"
        deploy = yaml.safe_load(deploy_file.read_text(encoding="utf-8")) or {}
        sealed = _sealed_key_addresses(self.settings.data / "secrets" / "provider-keys.json")
        closed = []
        for name, provider in sorted((deploy.get("providers") or {}).items()):
            secret = ((provider or {}).get("api_key") or {}).get("secret")
            if not secret:
                continue
            variable, bound = _secret_variable(secret), sealed.get(secret)
            if bound is None and (os.environ.get(variable) or "").strip():
                continue
            if bound is not None and bound == str(provider.get("base_url") or "").rstrip("/"):
                continue
            provider["base_url"] = CLOSED_PROVIDER_URL
            closed.append((name, secret))
            why = (f"the key sealed as {secret} may only be sent to {bound}" if bound is not None
                   else f"{variable} is not set")
            log(f"the agent's provider {name} has no key on this appliance ({why}): its calls stop here and are never "
                "sent; add a key of your own on the console's Models screen")
        if closed:
            deploy_file.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
        return closed

    @property
    def _overlay_path(self) -> Path:
        return self.settings.data / "config" / MODEL_OVERLAY

    def _apply_model_overlay(self, root: Path) -> None:
        """The model screen's changes (`hosts/model_portal.py`, step 4): its providers into the deploy file and its roles
        into the agent file of this start's copy. The host checked the whole candidate before it wrote the file; one
        that does not read is set aside with the one before it (which could otherwise come back on a later step down)
        and the bundle's own models are served."""
        path = self._overlay_path
        if not path.is_file():
            return
        try:
            overlay = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(overlay, dict) or overlay.get("version") != 1:
                raise ValueError
            spec_file, deploy_file = root / "agent.yaml", root / "deploy" / f"{self.settings.env}.yaml"
            spec = yaml.safe_load(spec_file.read_text(encoding="utf-8")) or {}
            deploy = yaml.safe_load(deploy_file.read_text(encoding="utf-8")) or {}
            apply_model_overlay(spec, deploy, overlay)
        except (OSError, ValueError, TypeError, AttributeError):
            os.replace(path, path.with_name(path.stem + ".unreadable.json"))
            path.with_name(path.stem + ".previous.json").unlink(missing_ok=True)
            log("the model overlay does not read; set aside, the agent's own models are served")
            return
        spec_file.write_text(yaml.safe_dump(spec, sort_keys=False), encoding="utf-8")
        deploy_file.write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
        if isinstance(overlay.get("route_models"), dict) and overlay["route_models"]:
            route_file = root / "deploy" / f"{self.settings.env}.route.yaml"
            existing_routes = (yaml.safe_load(route_file.read_text(encoding="utf-8")) or {}).get("models") or {} if route_file.is_file() else {}
            route_file.write_text(yaml.safe_dump({"models": {**existing_routes, **overlay["route_models"]}}, sort_keys=False), encoding="utf-8")
        log(f"model overlay: {', '.join(f'{role} {target}' for role, target in sorted((overlay.get('roles') or {}).items()))}")

    def _step_down_model_overlay(self) -> bool:
        """After the host refused to start with a model overlay applied: the overlay set aside, and the one before it
        back (or the agent's own models), whatever the refusal was; False with no overlay, which is safe mode.

        A refusal with the owner's change in place would otherwise be safe mode, and safe mode has no console to undo
        it from: a key removed, a new image that refuses an old change, a lost sealing key. Each step uses up one file,
        so there are two at most. An overlay set aside is `.refused.json`, which the console shows, or
        `.previous.refused.json` when that is taken. The moves are kept until the host runs (a new change, or a crash
        after it started), so that `_restore_model_overlay` can undo exactly these when the agent's own models are
        refused too: then the refusal was not the change."""
        path = self._overlay_path
        if not path.exists():
            return False
        refused = path.with_name(path.stem + ".refused.json")
        aside = refused if not refused.exists() else path.with_name(path.stem + ".previous.refused.json")
        self._move_overlay(path, aside)
        previous = path.with_name(path.stem + ".previous.json")
        if previous.exists():
            self._move_overlay(previous, path)
            log("the agent refused to start with its model settings; set aside, the ones before them are back")
        else:
            log("the agent refused to start with its model settings; set aside, the agent's own models are served")
        return True

    def _move_overlay(self, source: Path, target: Path) -> None:
        os.replace(source, target)
        self._overlay_moves.append((source, target))

    def _restore_model_overlay(self) -> None:
        """Before safe mode, after the agent's own models were refused too: the refusal was not the owner's change, so
        this round's step downs are undone, last first, and the next start serves the change again."""
        if not self._overlay_moves:
            return
        for source, target in reversed(self._overlay_moves):
            os.replace(target, source)
        self._overlay_moves.clear()
        log("the agent's own models were refused too; the model settings set aside are kept for the next start")

    def _write_delivery(self, root: Path, record: dict) -> dict[str, str]:
        """The served environment's delivery file (05.53), when the bundle has none: 05.44's exports carry only the
        one Go live wrote for `dev`. It switches on what the deploy file's `channels` declare: the OpenAI-compatible
        API for `authenticated_api`, the chat page and widget for `public_widget`, whose visitors belong to the client's
        own account (the one its knowledge is loaded for). The widget's other settings (scopes, title, language,
        limits) come from the bundle's other delivery file; its key and origins are the appliance's: the address it
        is opened at (`APPLIANCE_PUBLIC_URL`) and the owner's sites (`APPLIANCE_WIDGET_ORIGINS`). A delivery file the
        bundle has for this environment is served as shipped. The host still checks every rule.

        What a visitor is granted is Go live's rule (`golive_deployer.py:_visitor_grant`): the export's
        `visitor_scopes`, else the other delivery file's scopes, else `DEFAULT_VISITOR_SCOPES`; always within what a
        widget may grant and never `tools.read`, which opens reads scoped to the whole account, so a visitor could read
        another customer's rows. The role is the spec's `visitor` role when it declares one, else none."""
        deploy_dir = root / "deploy"
        target = deploy_dir / f"{self.settings.env}.delivery.yaml"
        if target.exists():
            return {}
        deploy = yaml.safe_load((deploy_dir / f"{self.settings.env}.yaml").read_text(encoding="utf-8")) or {}
        channels = set(deploy.get("channels") or ())
        if not channels & {"authenticated_api", "public_widget"}:
            return {}
        others = sorted(deploy_dir.glob("*.delivery.yaml"), key=lambda p: (p.name != "dev.delivery.yaml", p.name))
        source = (yaml.safe_load(others[0].read_text(encoding="utf-8")) or {}) if others else {}
        delivery: dict = {"openai": "authenticated_api" in channels and bool(source.get("openai", True))}
        if "limits" in source:
            delivery["limits"] = source["limits"]
        variables: dict[str, str] = {}
        if "public_widget" in channels:
            key, session, identity = self._widget_keys()
            source_widget = source.get("widget") or {}
            widget = {name: value for name, value in source_widget.items()
                      if name in ("title", "language", "identity_max_age_s", "session_ttl_s")}
            inventory = _inventory(root)
            listed = inventory.get("visitor_scopes")
            offered = listed if isinstance(listed, list) else source_widget.get("scopes", DEFAULT_VISITOR_SCOPES)
            widget["scopes"] = sorted(({str(scope) for scope in offered} & WIDGET_SCOPES) - {"tools.read"})
            spec = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8")) or {}
            declared = ((spec.get("policy") or {}).get("roles") or {}) if isinstance(spec.get("policy"), dict) else {}
            widget["roles"] = [VISITOR_ROLE] if VISITOR_ROLE in declared else []
            if "title" not in widget and isinstance(inventory.get("agent_display_name"), str):
                title = " ".join("".join(c if c.isprintable() else " " for c in inventory["agent_display_name"]).split())
                if len(title) > WIDGET_TITLE_CHARS:  # cut at a word, as Go live's `_widget_title`
                    title = title[:WIDGET_TITLE_CHARS + 1].rsplit(" ", 1)[0][:WIDGET_TITLE_CHARS]
                if title:
                    widget["title"] = title
            widget.update(public_key=key, account=owner_of(record)[0],
                          allowed_origins=self._origins(),
                          session_secret={"secret": WIDGET_SESSION_SECRET},
                          identity_secret={"secret": WIDGET_IDENTITY_SECRET})
            delivery["widget"] = widget
            variables = {_secret_variable(WIDGET_SESSION_SECRET): session,
                         _secret_variable(WIDGET_IDENTITY_SECRET): identity}
            log(f"chat page and widget for {', '.join(widget['allowed_origins'])}")
        target.write_text(yaml.safe_dump(delivery, sort_keys=False), encoding="utf-8")
        return variables

    def _origins(self) -> list[str]:
        """The chat page's own address and the owner's sites. With no address given, both loopback spellings of the
        README's published port, so `http://127.0.0.1:8080` works as well as `http://localhost:8080`."""
        own = [_origin_of(self.settings.public_url)]
        if self.settings.public_url == DEFAULT_PUBLIC_URL:
            own.append(_origin_of(DEFAULT_PUBLIC_URL.replace("localhost", "127.0.0.1")))
        return [*own, *(origin for origin in self.settings.widget_origins if origin not in own)]

    def _widget_keys(self) -> tuple[str, str, str]:
        """The widget's public key and its two secrets, made once per volume, so a restart keeps visitors' sessions
        and the client's signed-identity setup. Readable by the container user only."""
        folder = self.settings.data / "secrets"
        folder.mkdir(mode=0o700, exist_ok=True)
        os.chmod(folder, 0o700)
        values = []
        for name, make in (("widget-public-key", lambda: "aw" + secrets.token_hex(12)),
                           ("widget-session", lambda: secrets.token_urlsafe(32)),
                           ("widget-identity", lambda: secrets.token_urlsafe(32))):
            path = folder / name
            if not path.is_file():
                _write_whole(path, make() + "\n")
            os.chmod(path, 0o600)  # every start, so a file copied in with wider rights is narrowed
            values.append(path.read_text(encoding="utf-8").strip())
        return values[0], values[1], values[2]

    def _host_environment(self, record: dict, root: Path) -> dict[str, str]:
        secrets_dir = self.settings.data / "secrets"  # the owner's access record (step 3) and the widget's keys
        secrets_dir.mkdir(mode=0o700, exist_ok=True)
        os.chmod(secrets_dir, 0o700)
        env = dict(os.environ)
        env.update({"AGENTOGAMI_CLIENT_ROOT": str(root), "AGENTOGAMI_CLIENT_ID": str(record["client_id"]),
                    "AGENTOGAMI_ENV": self.settings.env, "AGENTOGAMI_DATABASE_URL": self.settings.database_url,
                    "AGENTOGAMI_OWNER_ACCESS": str(self.settings.data / "secrets" / "owner-access.json"),
                    "AGENTOGAMI_PROVIDER_KEYS": str(self.settings.data / "secrets" / "provider-keys.json"),
                    "AGENTOGAMI_MODEL_OVERLAY": str(self._overlay_path)})
        env.update(self._secret_env)
        if "owner" in record:   # The identity that approved the agent's connections (`claim_volume`)
            env["AGENTOGAMI_OWNER_IDENTITY"] = json.dumps(list(owner_of(record)))
        # Closed in the copy, so the placeholder is never sent anywhere; and never the key of a provider still open
        # under the same secret name (the screen's own, after a store reset), which then refuses to start without its
        # key and is stepped down as it was before .
        served = (yaml.safe_load((root / "deploy" / f"{self.settings.env}.yaml").read_text(encoding="utf-8")) or {}
                  if self._keyless else {})
        still_open = {((provider or {}).get("api_key") or {}).get("secret")
                      for provider in (served.get("providers") or {}).values()
                      if (provider or {}).get("base_url") != CLOSED_PROVIDER_URL}
        for _provider, secret in self._keyless:
            if secret not in still_open:
                env[_secret_variable(secret)] = NO_KEY_PLACEHOLDER
        env[KEYLESS_VAR] = ",".join(provider for provider, _secret in self._keyless)
        if self._keyless:
            # A proxy setting (HTTP_PROXY and the others, which Docker adds to every container from the client's own
            # config) would carry a call to the closed address, and the placeholder, out to the proxy. Python
            # reads no_proxy before NO_PROXY, so the list it uses now keeps its entries, gains this host, and is both.
            bypass = env["no_proxy"] if "no_proxy" in env else env.get("NO_PROXY", "")
            hosts = [host.strip() for host in bypass.split(",") if host.strip()]
            env["NO_PROXY"] = env["no_proxy"] = ",".join(
                hosts if CLOSED_PROVIDER_HOST in hosts else [*hosts, CLOSED_PROVIDER_HOST])
        if self.settings.smoke:
            deploy = yaml.safe_load((root / "deploy" / f"{self.settings.env}.yaml").read_text(encoding="utf-8"))
            for provider in deploy["providers"].values():
                env.setdefault(_secret_variable(provider["api_key"]["secret"]), "smoke-provider-key-not-a-real-credential")
        return env

    def _start_gateway(self) -> None:
        import urllib.request

        from agentogami.hosts.package import _FAKE_GATEWAY

        listen = 'host="0.0.0.0", port=9000'
        if _FAKE_GATEWAY.count(listen) != 1:  # never let the stand-in listen on every address
            raise SafeMode("Smoke mode's stand-in model cannot be bound to 127.0.0.1 in this image.")
        script = self.settings.run / "fake_gateway.py"
        script.write_text(_FAKE_GATEWAY.replace(listen, f'host="127.0.0.1", port={GATEWAY_PORT}'), encoding="utf-8")
        self.gateway = self.processes.spawn([sys.executable, str(script)], label="stand-in gateway")
        deadline = self._clock() + GATEWAY_READY_S
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # this container's own, never a proxy's
        while self._clock() < deadline:
            try:
                with direct.open(f"http://127.0.0.1:{GATEWAY_PORT}/", timeout=1):
                    log("stand-in model gateway is ready (smoke mode)")
                    return
            except OSError:
                if self._wait(POLL_S):
                    raise Stopped() from None
        raise SafeMode("Smoke mode's stand-in model did not start.")

    def _database_revisions(self) -> tuple[str, ...] | None:
        if self._psql("SELECT to_regclass('public.alembic_version') IS NOT NULL", database=DB, role=ROLE) != "t":
            return None
        rows = self._psql("SELECT version_num FROM alembic_version", database=DB, role=ROLE)
        return tuple(sorted(line for line in rows.splitlines() if line))

    def _image_revisions(self) -> tuple[str, frozenset[str]]:
        done = self._step([sys.executable, "-c", _REVISIONS], "revisions")
        try:
            found = json.loads(done.out)
            return str(found["head"]), frozenset(map(str, found["known"]))
        except (ValueError, KeyError, TypeError):
            log(f"the image's revisions cannot be read ({done.code}): {done.err.strip()[-LOG_TAIL_CHARS:]}")
            raise SafeMode("The image's database revisions cannot be read. The container log has the reason.") from None

    def _restore_if_asked(self) -> bool:
        """A restore the owner asked for in the console (`config/restore.json`), done here because the agent is not
        running yet and the database has no other connection (`appliance_backup.py`). A restore that fails leaves the
        database as it was and the agent starts on it; either way the request is answered and never repeated.

        True when the database was replaced, so the caller brings it up to this image (the restored dump can be older
        than the image's head) exactly as a first start does."""
        from agentogami.hosts import appliance_backup

        asked = appliance_backup.restore_asked(self.settings.data)
        if not asked:
            return False
        name = str(asked.get("backup") or "")
        outcome = appliance_backup.restore(
            self.settings.data, self.settings.run, name, database=DB, role=ROLE, log=log,
            run=lambda args, timeout=None: self._run_for_backup(args, "pg_restore", timeout),
            psql=lambda sql, database: self._psql(sql, database=database),
            # A stop is recorded and then still stops this start; the reads that decide what is recorded go through
            # a `psql` the stop flag does not refuse, or the restore could not tell what it had just done.
            from_request=True, stop_types=(Stopped,),
            probe=lambda sql, database: self._psql(sql, database=database, while_stopping=True))
        if outcome.get("ok"):
            # `appliance_backup.restore` has already dropped the "knowledge loaded" markers of the database it
            # replaced, so `_load_knowledge` below loads this bundle's knowledge into the restored one.
            log("the restore finished; the agent starts on the restored database")
            return True
        log(f"the restore did not happen: {outcome.get('reason')}")
        return False

    def _database_bytes(self) -> int:
        """What the agent's database takes now: the room its dump may need (`appliance_backup.make_backup`)."""
        try:
            return int(self._psql(f"SELECT pg_database_size('{DB}')") or 0)
        except (SafeMode, ValueError):
            return 0

    def _run_for_backup(self, args: Sequence[str], label: str, timeout: float | None = None) -> tuple[int, str]:
        """A backup or restore command as one start step: its code and the tail of its output, never a path. The
        deadline is `appliance_backup.py`'s (`DUMP_TIMEOUT_S`, `RESTORE_TIMEOUT_S`): a step that runs out of time is
        ended and reported as a failure, so a dump that will not finish never holds the start for ever."""
        done = self._step(list(args), label, timeout=timeout)
        return done.code, done.err.strip()[-LOG_TAIL_CHARS:]

    def _migrate(self) -> None:
        head, known = self._image_revisions()
        current = self._database_revisions()
        if current == (head,):
            log(f"database is at the image's revision {head}; no migration")
            return
        if current:
            if not set(current) <= known:
                raise SafeMode("This data volume was used by a newer version of the agent, so this image does not "
                               "touch it. Start the newer image again.")
            self._backup(current, head)
        cli = [str(Path(sys.executable).with_name("agentogami"))]
        label = "migrate (contract)"
        done = self._step([*cli, "migrate", "--env", self.settings.env, "--contract"], label, env=self.env)
        if done.code == EXIT_SETTINGS:
            log(f"{label} refused; its output follows\n{done.err.strip()[-LOG_TAIL_CHARS:]}")
            raise SafeMode(f"The database upgrade stopped, and the database is as it was: {_refusal_line(done.err)}")
        if done.code != 0:
            log(f"{label} failed ({done.code}); its output follows\n{done.err.strip()[-MIGRATE_LOG_TAIL_CHARS:]}")
            raise SafeMode(f"The database upgrade failed (exit {done.code}). The container log has the details; "
                           "the backup taken before it is in the volume's backups folder.")
        prune_backups(self.settings.data / "backups", BACKUPS_KEPT)

    def _backup(self, current: tuple[str, ...], head: str) -> None:
        folder = self.settings.data / "backups"
        for stale in folder.glob("*.partial"):
            stale.unlink()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        final = folder / f"{stamp}-from-{'+'.join(current)}-to-{head}.dump"
        partial = final.with_name(final.name + ".partial")
        done = self._step(["pg_dump", "-h", str(self.settings.run), "-d", DB, "--format=custom",
                           f"--file={partial}"], "pg_dump")
        if done.code != 0:
            partial.unlink(missing_ok=True)
            log(f"pg_dump failed: {done.err.strip()[-LOG_TAIL_CHARS:]}")
            raise SafeMode("The backup before the database upgrade failed, so the database was not upgraded. The "
                           "container log has the reason (often a full disk).")
        os.replace(partial, final)
        _sync_folder(folder)
        supersede_backups(folder, final)
        log(f"backup {final.name} written before the upgrade")

    def _load_knowledge(self) -> None:
        folder = self.settings.agent / "knowledge"
        if not folder.is_dir():
            return
        digest = hashlib.sha256()
        for path in sorted(p for p in folder.rglob("*") if p.is_file()):
            digest.update(str(path.relative_to(folder)).encode() + b"\0" + path.read_bytes() + b"\0")
        marker = self.settings.data / "config" / f"knowledge-{digest.hexdigest()[:KNOWLEDGE_MARKER_HEX]}.loaded"
        if marker.exists():
            log("knowledge already loaded for this bundle")
            return
        closed = self._closed_embedding()
        if closed is not None:
            # Its address in this start's copy is one where nothing listens: a load could only retry a refused
            # connection, which held each start and each restart of the owner's model change for about 25 s.
            log(f"the knowledge waits for a key for {closed}, the provider of its embedding route; it loads at the start "
                "after you add one (the console's Models screen)")
            return
        cli = [str(Path(sys.executable).with_name("agentogami"))]
        # For the owner's account when the volume adopted the identity that approved the agent's connections; else the
        # client's own account, the load's default
        tenant = ["--tenant", owner_of(self._record)[0]] if "owner" in self._record else []
        done = self._step([*cli, "knowledge", "load", "--env", self.settings.env, *tenant, "--json"], "knowledge load",
                          env=self.env)
        if done.code != 0:
            log(f"knowledge load failed ({done.code}); the agent starts without it, and the next start or restart tries "
                f"again. Its output follows\n{done.err.strip()[-LOG_TAIL_CHARS:]}")
            return
        _write_whole(marker, (done.out.strip().splitlines() or [""])[-1] + "\n")

    def _closed_embedding(self) -> str | None:
        """The provider of the embedding role when this start closed it for want of a key (`_close_keyless_providers`), else
        None (open, moved to the owner's own key, or no embedding role named)."""
        root = self.settings.run / "client"
        try:
            spec = yaml.safe_load((root / "agent.yaml").read_text(encoding="utf-8")) or {}
            deploy = yaml.safe_load((root / "deploy" / f"{self.settings.env}.yaml").read_text(encoding="utf-8")) or {}
            provider = str(spec["models"]["embedding"]["model"]).partition(":")[0]
            closed = (deploy["providers"][provider] or {}).get("base_url") == CLOSED_PROVIDER_URL
        except (OSError, yaml.YAMLError, KeyError, TypeError, AttributeError):
            return None  # the load names what it cannot read
        return provider if closed else None

    def _spawn_host(self) -> None:
        self.host = self.processes.spawn([sys.executable, "-m", "agentogami.hosts"], env=self.env, label="host",
                                         capture=True, own_group=True)
        log(f"host started on port {self.settings.port}")

    def watch(self) -> int:
        """Until a stop: restart a crashed host with backoff; 1 when PostgreSQL stops under it."""
        while True:
            if self._wait(POLL_S):
                return 0
            if self.database is not None and self.database.poll() is not None:
                log("PostgreSQL stopped under the serving agent; stopping")
                return 1
            assert self.host is not None
            code = self.host.poll()
            if code is None:
                continue
            self.host.kill_group()  # what the crashed host left running
            if code == EXIT_RESTART:  # the model screen changed a role (step 4), or the console asked for a restore
                log("host stopped on purpose; starting it again")
                self._overlay_moves.clear()  # the host ran: the step downs before this change are settled
                if self._restore_if_asked():   # step 8: the agent is down, so the database has no other connection
                    self._migrate()            # the same order as a first start: the dump can be older than the image
                self._respawn_on_new_settings()   # the knowledge, then the host
                continue
            if code == EXIT_SETTINGS and self._step_down_model_overlay():
                self._respawn_on_new_settings()
                continue
            if code == EXIT_SETTINGS:
                self._restore_model_overlay()
                raise SafeMode(f"The agent refused to start: {_refusal_line(self.host.refusal())}")
            self._overlay_moves.clear()  # any other exit ends the round: its step downs are settled
            # Ported from hermes-agent@0a374d16 tui_gateway/host_supervisor.py:
            # HostSupervisor._maybe_respawn_after_crash, with changes: synchronous, and safe mode past the limit.
            now = self._clock()
            self._restarts = [t for t in self._restarts if now - t <= RESTART_WINDOW_S]
            if len(self._restarts) >= RESTART_MAX:
                raise SafeMode(f"The agent stopped {RESTART_MAX + 1} times within {RESTART_WINDOW_S / 60:.0f} "
                               "minutes. The container log has the reason.")
            self._restarts.append(now)
            delay = min(5.0, 0.25 * (2 ** (len(self._restarts) - 1)))
            log(f"host exited with {code}; restarting in {delay:.2f}s")
            if self._wait(delay):
                return 0
            self._spawn_host()

    def _respawn_on_new_settings(self) -> None:
        root = self._client_root(self._record)
        self.env = self._host_environment(self._record, root)
        # As a first start does, on the new settings: a load that failed (no key for the embedding route, until the
        # owner moved the role to a key of their own) or whose marker a restore dropped is tried again; a loaded
        # bundle is left alone.
        self._load_knowledge()
        self._spawn_host()

    def stop_agent(self) -> None:
        _stop(self.host, [(signal.SIGTERM, HOST_STOP_S)], "host")
        if self.host is not None:
            self.host.kill_group()
        _stop(self.gateway, [], "stand-in gateway")
        self.host = self.gateway = None

    def shutdown(self) -> None:
        self.stop_agent()
        _stop(self.database, [(signal.SIGINT, PG_FAST_STOP_S), (signal.SIGQUIT, PG_IMMEDIATE_STOP_S)], "PostgreSQL")


# --- safe mode -----------------------------------------------------------------------------------------------------

_SAFE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light dark"><title>{product}: safe mode</title></head>
<body><main style="max-width:40rem;margin:4rem auto;padding:0 1rem;font-family:system-ui,sans-serif;line-height:1.5">
<h1>{product} is in safe mode</h1>
<p>The agent is not serving. {reason}</p>
<p>Fix the cause, then start the container again. <code>docker logs</code> shows the details.
Your data stays on the volume.</p>
</main></body></html>
"""


def safe_mode_server(bind: str, port: int, *, product: str, reason: str) -> ThreadingHTTPServer:
    page = _SAFE_PAGE.format(product=html.escape(product), reason=html.escape(reason)).encode()
    health = json.dumps({"status": "safe_mode", "reason": reason}).encode()

    class Handler(BaseHTTPRequestHandler):
        server_version = "appliance"
        sys_version = ""
        timeout = SAFE_MODE_CLIENT_TIMEOUT_S

        def _answer(self) -> None:
            body, kind = (health, "application/json") if self.path.split("?")[0] == "/api/healthz" else (
                page, "text/html; charset=utf-8")
            self.send_response(503)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        do_GET = do_HEAD = do_POST = do_PUT = do_DELETE = do_PATCH = _answer

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - BaseHTTPRequestHandler's name
            pass

    return ThreadingHTTPServer((bind, port), Handler)


def _serve_safe_mode(settings: ApplianceSettings, reason: str, stopping: StopFlag) -> int:
    log(f"safe mode: {reason}")
    try:
        server = safe_mode_server(settings.bind, settings.port, product=settings.product, reason=reason)
    except OSError as error:
        log(f"the safe-mode page cannot listen on port {settings.port} ({error.strerror}); waiting for the stop")
        stopping.wait()
        return 0
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    stopping.wait()
    server.shutdown()
    server.server_close()
    return 0


# --- the command ---------------------------------------------------------------------------------------------------


def main(environ: Mapping[str, str] | None = None, *, processes: Processes | None = None,
         wait: Callable[[float], bool] | None = None, clock: Callable[[], float] | None = None) -> int:
    """Run the appliance until it is stopped; the tests pass a fake process table, wait and clock."""
    environ = os.environ if environ is None else environ
    _PRODUCT[0] = environ.get("APPLIANCE_PRODUCT_NAME", "").strip() or "agentogami"
    try:
        settings = ApplianceSettings.from_env(environ)
        lock = lock_volume(settings.data)
    except ApplianceRefused as error:
        print(f"{_PRODUCT[0]} appliance: cannot start: {error}", file=sys.stderr)
        return 2
    supervisor = Supervisor(settings, processes or RealProcesses(), wait=wait, clock=clock or time.monotonic)
    previous = {}
    if threading.current_thread() is threading.main_thread():
        def on_signal(signum: int, _frame: object) -> None:  # no print and no lock here (StopFlag)
            supervisor.stopping.set()

        previous = {sig: signal.signal(sig, on_signal) for sig in (signal.SIGTERM, signal.SIGINT)}
    try:
        try:
            record = claim_volume(settings.data, read_agent(settings.agent), credential_owner(settings.agent))
        except ApplianceRefused as error:
            print(f"{settings.product} appliance: cannot start: {error}", file=sys.stderr)
            return 2
        log(f"agent {record['agent']} {record['agent_version'][:12]} on volume {settings.data}")
        try:
            supervisor.start(record)
            return supervisor.watch()
        except SafeMode as safe:
            supervisor.stop_agent()
            return _serve_safe_mode(settings, safe.reason, supervisor.stopping)
        except Stopped:
            return 0
        except Exception:  # never a restart loop with no reason: the owner gets the page, the log the traceback
            log("unexpected error; its traceback follows\n" + traceback.format_exc())
            supervisor.stop_agent()
            return _serve_safe_mode(settings, "The appliance hit an unexpected error. The container log has the "
                                    "details.", supervisor.stopping)
    finally:
        if supervisor.stopping.is_set():
            log("stop requested; stopping")
        supervisor.shutdown()
        lock.close()
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def stage_bundle(source: Path, destination: Path) -> list[str]:
    """Copy an agent project for the image build and return the names left out. The filter is `agentogami package`'s
    (`hosts/package.py:_copy_tree`): regular files only, no link followed, never an env file, key, certificate, token,
    credentials file, VCS or cache folder. Every dot-file and dot-folder is left out too (`.docker/config.json`,
    `.kube/config`, `.gitignore`), the second layer `agentogami package` gets from its `.dockerignore` `.*`: an export
    needs none at run time. Imported here only: the build runs it, the supervisor never does."""
    from agentogami.hosts.package import PackageError, _copy_tree

    skipped: list[str] = []
    try:
        _copy_tree(source, destination, skipped, [], root=destination, filter_names=True)
    except PackageError as error:
        raise ApplianceRefused(error.message) from None
    for path in sorted(destination.rglob(".*"), key=lambda p: len(p.parts), reverse=True):
        if path.is_dir():
            shutil.rmtree(path)
            skipped.append(path.name + "/")
        elif path.exists():
            path.unlink()
            skipped.append(path.name)
    if not (destination / "agent.yaml").is_file():
        raise ApplianceRefused("the agent project has no agent.yaml")
    return skipped


def _one_off(argv: Sequence[str]) -> int:
    """`backup` and `restore NAME`: one container of its own, with the agent not running (the module docstring). The
    database is started here and stopped again, so neither command ever runs beside a serving agent."""
    from agentogami.hosts import appliance_backup

    try:
        settings = ApplianceSettings.from_env(os.environ)
    except ApplianceRefused as refused:
        print(f"appliance {argv[0]}: {refused}", file=sys.stderr)
        return 2
    try:
        lock = lock_volume(settings.data)      # one container at a time on a volume, as a serving one takes it
    except ApplianceRefused as refused:
        print(f"appliance {argv[0]}: {refused}", file=sys.stderr)
        return 2
    supervisor = Supervisor(settings, RealProcesses())
    try:
        supervisor._prepare_cluster()
        supervisor._start_database()
        supervisor._prepare_database()
        if argv[0] == "backup":
            made = appliance_backup.make_backup(
                settings.data, settings.run, database=DB,
                run=lambda args, timeout=None: supervisor._run_for_backup(args, "pg_dump", timeout),
                database_bytes=supervisor._database_bytes())
            print(f"appliance backup: {made.name} ({made.bytes} bytes) in the volume's backups folder")
            return 0
        outcome = appliance_backup.restore(
            settings.data, settings.run, argv[1], database=DB, role=ROLE, log=log,
            run=lambda args, timeout=None: supervisor._run_for_backup(args, "pg_restore", timeout),
            psql=lambda sql, database: supervisor._psql(sql, database=database),
            # The same two as the supervisor's own restore: a signal here sets the stop flag too, and what this
            # command records must still be read from the cluster.
            stop_types=(Stopped,),
            probe=lambda sql, database: supervisor._psql(sql, database=database, while_stopping=True))
        if not outcome.get("ok"):
            print(f"appliance restore: {outcome.get('reason')}", file=sys.stderr)
            return 1
        print(f"appliance restore: {argv[1]} is now the agent's database")
        return 0
    except appliance_backup.BackupError as refused:
        print(f"appliance {argv[0]}: {refused.message}", file=sys.stderr)
        return 2
    except (ApplianceRefused, SafeMode) as refused:
        print(f"appliance {argv[0]}: {refused}", file=sys.stderr)
        return 2
    finally:
        supervisor.shutdown()
        lock.close()


def _command(argv: Sequence[str]) -> int:
    if list(argv[:1]) == ["backup"] and len(argv) == 1:
        return _one_off(argv)
    if list(argv[:1]) == ["restore"] and len(argv) == 2:
        return _one_off(argv)
    if list(argv[:1]) == ["stage"] and len(argv) == 3:
        try:
            skipped = stage_bundle(Path(argv[1]), Path(argv[2]))
        except ApplianceRefused as error:
            print(f"appliance stage: {error}", file=sys.stderr)
            return 2
        print(f"appliance stage: staged {argv[1]}; left out: {', '.join(sorted(set(skipped))) or 'nothing'}")
        return 0
    if argv:
        print("usage: python -m agentogami.hosts.appliance [backup | restore NAME | stage SOURCE DESTINATION]",
              file=sys.stderr)
        return 2
    return main()


if __name__ == "__main__":
    sys.exit(_command(sys.argv[1:]))
