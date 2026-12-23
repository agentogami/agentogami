"""brain.ext.workspace — the workspace store (PLATFORM-CONTRACTS §§1–4, §6).

The state layer of the turnkey platform. Enforces, MECHANICALLY:

* **Write authority per path** (§2.1/§2.2): every write carries an authority
  (``engine | brain | tools | compaction``); the store refuses out-of-authority
  writes and RECORDS the attempt (``authority_violation`` event). The brain's
  file tools are constructed with ``brain`` authority only — there is no code
  path by which LLM output becomes machine truth (hard-rule 1; lesson:
  reference_builder loop.py:1269).
* **Verified events set gates** (§4.2): ``status.json`` is engine-written,
  updated only through :meth:`WorkspaceStore.record_event`; ``user_confirmed``
  is producible only via :meth:`record_user_confirmation`, which the server
  calls from exactly one authenticated endpoint.
* **Append-only narrative schemas** (§3): statement ids ``[Sn]`` and decision
  log entries never renumber or disappear; edits supersede.
* **Spec versioning** (§6): ``design/spec/v{N}.json`` write-once; ``current``
  is an engine-written pointer; rollback = pointer flip + event, never
  deletion; integrity-checked against the tool registry.

Group-3/platform rule: nothing in the core imports this module. Stdlib only.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import shutil
import sqlite3
import stat
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from brain.ext import ingest_limits, judge_limits
from brain.ext.workspace_hub import StreamHub

__all__ = ["WorkspaceStore", "WorkspaceError", "WorkspaceBusy", "AuthorityError", "AUTHORITIES"]

AUTHORITIES = ("engine", "brain", "tools", "compaction")
_BRAIN_NOTE_PATHS = ("needs/user-needs.md", "decision-log.md", "progress-briefing.md", "lessons-learned.md", "connections.md",
                     "knowledge-map.md", "project/notes.json")   # RF-22: the designer's part of PROJECT.md (update_project)
# The notes that are capped, injection-scanned on every write and loaded to the model as untrusted text (04.68 lessons, 05.59
# knowledge map): each is written by one governed tool, and the client's edit takes the same path as the tool's (below).
_SCANNED_NOTES = {"lessons-learned.md": ("update_lessons", "lessons replaced"),
                  "knowledge-map.md": ("update_knowledge_map", "knowledge map replaced")}


def _brain_note_resource(ws_id, rel):
    return f"brain:workspace:{ws_id}:{'lessons' if rel == 'lessons-learned.md' else rel}"

# Path-prefix → write authority (PLATFORM-CONTRACTS §2.1). First match wins.
# Engine-owned internal records come FIRST so no public write can forge them
# (Sprint-1+2 review M4): the audit log, content snapshots, confirmation
# ledger, and the tool registry that rollback integrity checks are machine
# truth — reachable only through typed store methods, never write_file.
_AUTHORITY_MAP: list[tuple[str, str]] = [
    (".export-staging/", "engine"),  # Export plaintext staging, owned by export_staging only
    (".writer.lock", "engine"),  # replacing the lock inode would split writer exclusion
    (".proposal-write.json", "engine"),  # validated proposal intent, never model data authority
    (".brain-notes/", "engine"),  # 05.17: per-note validated intents, not model-authored state
    (".lessons/", "engine"),  # 04.68: derived frozen session context, never editable notes
    ("events.jsonl", "engine"),
    ("confirmations.json", "engine"),
    (".versions/", "engine"),
    ("tools/registry.json", "engine"),   # before the generic tools/ rule
    ("transcripts/", "engine"),   # flight recorder (BRAIN-SPEC §3.7): the brain
    #                               must never be able to rewrite its own record
    ("status.json", "engine"),
    ("session-modes/", "engine"),  # 05.30: product-host selection, never model-written
    ("billing-cumulative.json", "engine"),  # quarantined legacy local counter
    ("billing/", "engine"),                 # reserve all billing artifacts
    ("design/spec/", "engine"),
    ("design/spec-diffs/", "engine"),   # §6.4 diff artifact — machine truth
    ("design/spec-provenance/", "engine"),  # RESEARCH-BRIDGE G5 — engine stamp per version
    ("skills/", "engine"),  # 04.24: only approved immutable packages, never narrative writes
    (".skill-root/", "engine"),    # Designed skills laid out from the package store by pin, never written by a user
    (".skill-mounts/", "engine"),  # The folder a sandbox mounts read-only at /skills, laid out the same way
    ("eval/judge-calibration.jsonl", "engine"),
    ("eval/reports/", "engine"),
    # RF-22: PROJECT.md is rendered by the host from engine records on every read and is never a written file, so no write
    # surface may plant one; project/ holds the designer's part, written only by update_project through write_brain_note.
    ("PROJECT.md", "engine"),
    ("project/", "engine"),
    ("progress-briefing.md", "brain"),
    ("decision-log.md", "brain"),
    ("needs/", "brain"),
    ("design/system-prompt.md", "brain"),
    ("design/proposed-spec.json", "brain"),
    ("connections.md", "brain"),
    ("resources/", "tools"),
    ("memory/", "tools"),   # the client agent's external_memory store (honesty round 3b):
    #                         written by its memory tools, never by the brain
    ("tools/", "tools"),
    ("eval/proposed-case.json", "brain"),  # the brain PROPOSES (EVAL-CONTRACT §7)
    ("eval/golden-set.yaml", "engine"),    # engine commits on user approval (§2.1)
    ("feedback/", "engine"),               # telemetry-recorded (§7 P3.5 moat)
    ("summaries/", "compaction"),
    ("work/", "brain"),   # RF-22 / RF-19: the brain's own working files (the workbench); listed so the convention is explicit
]

MAX_AGENT_NAME_CHARS = 128  # NET-NEW: bound the one human display label; wraps on narrow Home cards.


# Ported from hermes-agent@0a374d167 hermes_state_titles.py:SessionTitlesMixin.sanitize_title, with changes.
def validate_design_title(value: str) -> str:
    """Untrusted display text; retain ordinary RTL letters and Persian joiners.

    Ported from hermes-agent@0a374d167 hermes_state_titles.py:sanitize_title,
    with changes: refuse controls rather than silently rewrite them; reuse the
    existing name bound and retain meaningful Unicode (including ZWNJ/ZWJ).
    """
    import unicodedata
    if (not isinstance(value, str) or not value.strip() or len(value) > MAX_AGENT_NAME_CHARS
            or any(unicodedata.category(char) == 'Cc' or char in
                   '\u061c\u200e\u200f\u2028\u2029\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'
                   for char in value)):
        raise ValueError('invalid design title')
    try:
        value.encode('utf-8')
    except UnicodeEncodeError:
        raise ValueError('invalid design title') from None
    return value.strip()

_STAGES = ("understand", "resources", "ingest", "learn", "connect", "design",
           "tooling", "build_test", "evaluate", "ship", "live")

# Gate → the ONLY event type that may set it (§4.2). user_confirmed gates
# additionally match on the confirmation subject.
_GATE_EVENTS: dict[str, tuple[str, str | None]] = {
    "needs_confirmed": ("user_confirmed", "needs"),
    "urls_approved": ("user_confirmed", "url-list"),
    "ingest_verified": ("ingest_completed", None),
    "business_confirmed": ("user_confirmed", "business"),
    "connection_tested": ("connection_test_passed", None),
    "scopes_approved": ("user_confirmed", "scopes"),
    "spec_valid": ("compile_passed", None),
    "spec_confirmed": ("user_confirmed", "spec"),
    "tools_tested": ("sandbox_tests_passed", None),
    "tool_registered": ("user_confirmed", "tool"),
    "first_run_ok": ("run_finished", None),
    "eval_accepted": ("user_confirmed", "eval-report"),
    "shipped": ("deploy_completed", None),
}

_STATEMENT_RE = re.compile(r"\[S(\d+)\]")
_PATH_PART_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_WORKSPACE_ID_RE = re.compile(r"^ws_[0-9a-f]{12}$")
# tools/{name}/v{N}/... — immutable once written (SCAFFOLD-SAFETY §1/SC7).
_TOOL_VERSION_FILE_RE = re.compile(r"^tools/[^/]+/v\d+/")
_NEW_EVAL_REPORT_RE = re.compile(r"^v\d+-\d{19}-[0-9a-f]{8}$")
_AGENT_ARCHIVE_RE = re.compile(r"^a_[0-9a-f]{64}$")
_AGENT_ARCHIVE_PENDING_RE = re.compile(r"^\.pending-([0-9a-f]{32})$")
_MAX_FILE = 2 * 1024 * 1024   # §2.1 (uploads exempt — they go through tools/)
# Machine truth contains fixed gates/dirty flags and compact build receipts;
# full specs and narrative content live in separate files.  One MiB therefore
# leaves orders of magnitude of headroom for lawful status while ensuring a
# single corrupt/legacy row cannot make a fleet scan materialize unbounded
# input.  Writes use the same bound so the engine cannot create unreadable
# machine truth itself.
_MAX_STATUS_BYTES = 1 * 1024 * 1024
_MAX_SESSION_MODE_BYTES = 1024  # NET-NEW: bounded three-field designer selection, well below a document.
_MAX_PROPOSAL_KEY_CHARS = 256  # NET-NEW: bound opaque keys, above kernel-generated SHA-256 references.

_AGENT_ARCHIVE_KEYS = frozenset({
    "schema", "archive_ref", "commit_token", "agent_id", "workspace_id",
    "account_id", "retired_at", "reason", "spec_version",
    "successor_agent_id", "successor_spec_version", "resolved", "usage",
    "usage_durable", "transcript_sha256", "transcript_messages",
})


class WorkspaceError(ValueError):
    """A workspace operation that cannot proceed — reason + fix in the text."""

    host_text = True  # the text is the host's own fixed sentence, safe to log (dispatch logs it with an uncertain write)


class WorkspaceBusy(WorkspaceError):
    """A bounded wait ran out ('s writer lock; "a busy resource waits 2 s, then returns a retryable
    'busy' error"): the workspace writer, or a host check the writer's holder waits for. Raised where the wait is, so
    before whatever it guards: nothing was written by it. Typed so that callers classify it by class, never by text;
    a caller that took it before any effect answers a retryable no-effect failure (design 7.6)."""

    def __init__(self, message: str = "retryable: workspace writer busy") -> None:
        super().__init__(message)


_log = logging.getLogger(__name__)


def _busy_writer(waited_s: float, *, waited: bool = True) -> WorkspaceBusy:
    """The writer's refusal, after ONE structured line (as agentogami's `state.advisory.log_busy`, re-look I-1(d) of reference
    run 9's hang fix): `busy refusal: lock=workspace-writer mode=exclusive waited_ms=<int> where=<module:function>`,
    `where` the first caller outside this module and contextlib.

    `waited=False` (a `timeout_s=0` try): the line is a debug line. A self-test's admissions only try the writer and are
    deferred or retried when it is held, so nobody waits on such a refusal; a bounded wait that ran out still warns."""
    frame = sys._getframe(1)
    while frame is not None and frame.f_globals.get("__name__") in (__name__, "contextlib"):
        frame = frame.f_back
    where = "?" if frame is None else f"{frame.f_globals.get('__name__', '?')}:{frame.f_code.co_name}"
    _log.log(logging.WARNING if waited else logging.DEBUG, "busy refusal: lock=workspace-writer mode=exclusive waited_ms=%d where=%s",
             round(waited_s * 1000), where)
    return WorkspaceBusy()


@contextmanager
def _release(lock):
    """Release `lock`, already acquired by the caller, on every way out."""
    try:
        yield
    finally:
        lock.release()


class WorkspaceFileMissing(WorkspaceError):
    """`read_file` of a path that holds no file: a fact the product's read route answers as 404, not as a refusal (the
    full-stack run: a typed-draft design saves no `design/proposed-spec.json`, and the UI's "saved proposal" read got a 400
    "workspace operation refused" on every Design tab)."""


class _BrainNoteRenderRefused(WorkspaceError):
    """A bounded rendering refused before persisting a new note intent."""


class _BrainNoteChanged(WorkspaceError):
    """The notes moved between binding/preparation and the write, found BEFORE any intent is persisted.

    Nothing was written or journaled, so this is a known no-effect refusal the model retries (never an unknown
    outcome). A mismatch found after an intent exists stays a plain WorkspaceError (recovery, unknown)."""


class PreparationRefused(WorkspaceError):
    """A tool's preparation refused the call and `model_reason` says why, in words the model may read.

    Dispatch otherwise answers a refused preparation with a fixed "could not be authorized" sentence. The reason must
    hold no secret and no other actor's data: it names the field, rule or next step (and nothing else)."""

    def __init__(self, model_reason: str) -> None:
        self.model_reason = model_reason
        super().__init__(model_reason)


class AuthorityError(WorkspaceError):
    """An out-of-authority write. Recorded before it is raised."""


def chosen_build_profile(store, ws_id: str) -> str | None:
    """The build profile the client picked for this workspace, or None while nobody did.

    Approving a build card records the profile it showed, also when that was only the default (`assist`, revision 1). A design
    that later needs `act` treats that record as the default it was: its card shows `act`, needed by the design, and the
    client's approval of that card is the choice. It is told apart by the committed build it came from, whose immutable
    manifest was prepared while the record was still untouched (revision 0). A manifest that cannot be read shows nothing, so
    the record then counts as picked."""
    record = store.build_profile(ws_id)
    if not record.get("revision"):
        return None
    if record["profile"] != "assist" or record["revision"] != 1:
        return record["profile"]
    for path in (store._find(ws_id) / "design" / "spec-provenance").glob("k-*.json"):
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            if manifest["build_profile"]["revision"] == 0 and manifest["spec"]["profile"] == "assist":
                return None
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return record["profile"]


def _authority_for(rel: str) -> str:
    # RF-22 review finding 12: compared case-folded, so "Project.md" or "STATUS.json" on a case-insensitive disk (macOS) cannot
    # slip past an engine row; a stricter match only, never a looser one.
    rel = rel.casefold()
    for prefix, auth in _AUTHORITY_MAP:
        prefix = prefix.casefold()
        if rel in (prefix, prefix.rstrip("/")) or rel.startswith(prefix):
            return auth
    return "brain"   # unlisted paths default to narrative (least privilege
    #                  for machine truth: engine paths are all enumerated)


# review 1: event types only their typed writers produce (`record_weekly_approval`, `record_weekly_start`)
_WEEKLY_EVENTS = frozenset({"quality_weekly_approval", "quality_weekly_start"})


class WorkspaceStore:
    """All workspaces under one root. Engine authority lives INSIDE this
    class: public write paths take brain/tools/compaction only; engine writes
    happen through the typed methods (record_event, write_spec_version, …)."""

    def __init__(self, root: str | Path, hub: StreamHub | None = None) -> None:
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.hub = hub or StreamHub()
        # RLock: write_file holds it across read-old→check→write and calls
        # set_dirty (which also locks) — reentrant is required (review M5).
        self._lock = threading.RLock()
        self._writer_depth = threading.local()
        self._build_locks: dict[str, threading.Lock] = {}
        self._usage_schema_lock = threading.Lock()
        self._usage_schema_ready = False
        # Cross-instance, account-independent ID reservation. The public wire
        # remains the frozen 48-bit ``ws_`` + 12-hex contract, but a birthday
        # collision can never make _find() ambiguous across tenants.
        self._workspace_id_reservations = (
            self.root / ".platform" / "workspace-ids")
        self._workspace_id_reservations.mkdir(parents=True, exist_ok=True)

    # Ported from hermes-agent@0a374d167 cron/jobs.py:_jobs_lock/_acquire_flock,
    # with changes: refuses instead of falling back; Windows uses the
    # existing ResearchStore.writer LK_NBLCK backend with a bounded deadline.
    @contextmanager
    def writer(self, ws_id: str, *, timeout_s: float = 2.0, bounded: bool = False):
        """In-process lock first, one bounded OS lock per outer writer.

        Ported from hermes-agent@0a374d167 cron/jobs.py:_jobs_lock and
        _acquire_flock, with changes: no degraded fallback; Windows also polls
        nonblocking locks, as brain.ext.research.ResearchStore.writer does.

        `bounded=True` also bounds the in-process wait by `timeout_s`, with the
        same retryable refusal (`WorkspaceBusy`): for a caller that holds a
        database lock another writer of this process may be waiting for (reference
        run 9: an evaluation holding the client's policy lock waited here for a
        note writer that waited for that lock). Other writers keep the
        unbounded in-process wait.

        The rule, both ways: a thread holding this writer never
        waits for a database lock without a bound (its host checks bound their
        unit's lock waits and time out), and a unit holding a database lock
        never waits for this writer without a bound (`bounded=True`, or it
        reads before taking its locks).
        """
        with self._writer_at(self._find(ws_id), timeout_s=timeout_s, bounded=bounded):
            # Ported from hermes-agent@0a374d167 hermes_constants.py:
            # assert_named_profile_home_live, with changes: D263's permanent
            # marker is checked AFTER the existing cross-process writer lock.
            # A cached store or a writer that waited cannot resurrect payloads.
            marker = self._retirement_marker(ws_id)
            if marker.exists() or marker.is_symlink():
                raise WorkspaceError("workspace is retiring")
            preparing = marker.with_name("preparing.json")
            if preparing.exists() or preparing.is_symlink():
                raise WorkspaceError("workspace retirement is preparing")
            yield

    def retirement_state(self, ws_id: str) -> str | None:
        """S7: `None` (live), `"preparing"` (reversible, a retirement is being decided) or `"retiring"`
        (permanent). Two `lstat`s of the private markers, no lock and no write; an unreadable or untrusted
        namespace raises `WorkspaceError`, which every caller treats as "not servable" (fail closed). READERS
        use this: a reader that answers from a store object it cached before the marker existed would otherwise
        keep serving the payloads of a workspace that is being deleted (`writer()` fences writes only)."""
        marker = self._retirement_marker(ws_id)
        if marker.exists() or marker.is_symlink():
            return "retiring"
        preparing = marker.with_name("preparing.json")
        if preparing.exists() or preparing.is_symlink():
            return "preparing"
        return None

    def _purge_retired_payloads(self, ws_id: str, *, principal: dict[str, str]) -> int:
        """S9: delete every payload of a PERMANENTLY retired workspace; return how many top-level entries went.

        Only after the permanent marker (this exact principal) and under the same OS writer lock that fenced every
        writer: a writer that waited meets the marker and refuses. The folder, its `.writer.lock` inode (queued
        writers keep locking the same file) and the retirement namespace outside the folder stay; every other
        entry, notes, specs, files, status, events, usage database and exports included, is removed without
        following a link. Idempotent. Verified before it returns: nothing but the lock remains. this removes
        the files; it does not zero freed disk blocks or promise anything about copies elsewhere."""
        folder = self._find(ws_id)
        with self._writer_at(folder):
            marker = self._retirement_marker(ws_id)
            if not marker.exists() or marker.is_symlink():
                raise WorkspaceError("workspace is not permanently retired")
            try:
                prior = self._read_status_document(marker)
            except (OSError, ValueError, RecursionError):
                raise WorkspaceError("workspace retirement marker is unreadable") from None
            if prior != {"schema": 1, "workspace_id": ws_id, "principal": dict(principal)}:
                raise WorkspaceError("workspace retirement owner differs")
            removed = 0
            for entry in folder.iterdir():
                if entry.name == ".writer.lock":
                    continue
                if entry.is_symlink() or not entry.is_dir():
                    entry.unlink()
                else:
                    shutil.rmtree(entry)
                removed += 1
            _fsync_directory(folder)
            if [entry.name for entry in folder.iterdir() if entry.name != ".writer.lock"]:
                raise WorkspaceError("workspace payloads remain after their purge")
        return removed

    def retirement_principal(self, ws_id: str) -> dict | None:
        """S10 F1: the owner recorded in the PERMANENT retirement marker (`None` when there is no valid marker).

        A retired workspace's `status.json` goes with its folder payloads, so `ProductServices.owned` can no longer
        resolve it; the coordinator resumes an interrupted deletion from this marker (the same document
        `_purge_retired_payloads` checks before it removes anything). Never follows a link; unreadable raises."""
        marker = self._retirement_marker(ws_id)
        if not marker.exists() or marker.is_symlink():
            return None
        try:
            document = self._read_status_document(marker)
        except (OSError, ValueError, RecursionError):
            raise WorkspaceError("workspace retirement marker is unreadable") from None
        principal = document.get("principal") if isinstance(document, dict) else None
        if (not isinstance(document, dict) or document.get("schema") != 1 or document.get("workspace_id") != ws_id
                or not isinstance(principal, dict)):
            return None
        return dict(principal)

    def retirement_preparation(self, ws_id: str) -> dict | None:
        """S8: the reversible preparation record of this workspace (`principal`, `retirement_id`), or `None`.

        The retirement coordinator settles a preparation it finds (a previous attempt that crashed or whose COMMIT
        was unknown) from the SQL decision, never from this file alone. A marker that is not a regular file, or
        cannot be read, raises `WorkspaceError`: an untrusted preparation is never ignored."""
        marker = self._retirement_marker(ws_id).with_name("preparing.json")
        try:
            info = marker.lstat()
        except FileNotFoundError:
            return None
        except OSError:
            raise WorkspaceError("workspace preparation marker is unreadable") from None
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise WorkspaceError("workspace preparation marker is untrusted")
        try:
            record = self._read_status_document(marker)
        except (OSError, ValueError, RecursionError):
            raise WorkspaceError("workspace preparation marker is unreadable") from None
        if (not isinstance(record, dict) or record.get("workspace_id") != ws_id
                or not isinstance(record.get("retirement_id"), str)):
            raise WorkspaceError("workspace preparation marker is malformed")
        return record

    def _close_streams(self, ws_id: str) -> None:
        """Retire the process-local streams of this workspace (`ws:`, `brain:`, `agent:`): the rings hold event data and
        blocked readers wake with an empty read. A reversible preparation may be cleared afterwards; a client
        then finds a fresh stream, its old cursor is `stale` and it refetches a snapshot, never a gap."""
        for prefix in ("ws", "brain"):
            self.hub.discard(f"{prefix}:{ws_id}")
        # `agent:<agent_id>` rings are named by the agent, not the workspace; their envelopes carry the workspace.
        self.hub.discard_workspace(ws_id)

    @contextmanager
    def export_staging(self, ws_id: str):
        """The only home of an export's plaintext project tree.

        Ported from hermes-agent@0a374d167 hermes_cli/profiles.py:_clone_staging_dir
        (a stale leftover of a crashed create is discarded) and the rmtree on
        BaseException of its caller, with changes: the hidden folder is one fixed
        name INSIDE the owned workspace and every step runs under the OS writer, so
        retirement preparation waits for it and a leftover after process death stays
        owned. The caller renders synchronously inside this block; no lock crosses
        an await. A failed cleanup raises: a leftover is never reported as success.
        """
        with self.writer(ws_id):  # refuses a preparing/retiring marker first
            folder = self._find(ws_id)
            staging = folder / ".export-staging"
            try:
                info = staging.lstat()
            except FileNotFoundError:
                info = None
            except OSError:
                raise WorkspaceError("workspace export staging is unreadable") from None
            if info is not None:
                if (not stat.S_ISDIR(info.st_mode)
                        or getattr(info, "st_file_attributes", 0)
                        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                    raise WorkspaceError("workspace export staging is untrusted")
                try:
                    shutil.rmtree(staging)  # our own stale folder, writer held
                except OSError:
                    raise WorkspaceError("workspace export staging could not be cleared") from None
            staging.mkdir(mode=0o700)
            _fsync_directory(folder)
            try:
                yield staging
            finally:
                try:
                    shutil.rmtree(staging)
                except OSError:
                    raise WorkspaceError("workspace export staging could not be removed") from None
                _fsync_directory(folder)

    def _retirement_marker(self, ws_id: str) -> Path:
        """Private fixed namespace; never follow an alias into another owner."""
        if not isinstance(ws_id, str) or not _WORKSPACE_ID_RE.fullmatch(ws_id):
            raise WorkspaceError("workspace retirement identity is invalid")
        reservation = self._workspace_id_reservations / ws_id
        for directory in (self._workspace_id_reservations.parent,
                          self._workspace_id_reservations, reservation):
            try:
                info = directory.lstat()
            except FileNotFoundError:
                if directory == reservation:
                    continue  # legacy workspaces acquire their permanent claim below
                raise WorkspaceError("workspace retirement namespace is unavailable") from None
            except OSError:
                raise WorkspaceError("workspace retirement namespace is unavailable") from None
            if (not stat.S_ISDIR(info.st_mode)
                    or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
                raise WorkspaceError("workspace retirement namespace is untrusted")
        return reservation / "retiring.json"

    def _preparation_record(self, ws_id: str, principal: dict[str, str], retirement_id: str) -> dict:
        if (not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or any(not isinstance(value, str) or not value for value in principal.values())
                or not isinstance(retirement_id, str) or re.fullmatch(r"[0-9a-f]{32}", retirement_id) is None):
            raise WorkspaceError("workspace preparation identity is invalid")
        self.status_projection(ws_id)
        if self.status(ws_id).get("principal") != principal:
            raise WorkspaceError("workspace preparation owner differs")
        return {"schema": 1, "workspace_id": ws_id, "principal": dict(principal),
                "retirement_id": retirement_id}

    def _prepare_retirement(self, ws_id: str, *, principal: dict[str, str], retirement_id: str) -> None:
        """D263/D272 local preparation, not a committed deletion decision.

        The trusted host holds canonical binding/current authority and the SQL
        publication barrier. It must resolve that SAME lock-owning transaction
        before clearing preparation; an unknown COMMIT leaves this fence closed.
        Adapt Hermes's external tombstone/atomic replacement to a distinct nonce
        marker; no payload is erased and no filesystem lock crosses an await.
        """
        self.status_projection(ws_id)
        with self._writer_at(self._find(ws_id)):
            record = self._preparation_record(ws_id, principal, retirement_id)
            retired = self._retirement_marker(ws_id)
            if retired.exists() or retired.is_symlink():
                raise WorkspaceError("workspace is retiring")
            marker = retired.with_name("preparing.json")
            marker.parent.mkdir(exist_ok=True)
            _fsync_directory(marker.parent.parent)
            if self._matching_preparation(marker, record):
                # A previous replace may have landed before its directory
                # sync failed. Existence alone is not durable acknowledgement.
                _fsync_directory(marker.parent)
                return
            _atomic_write(marker, _canonical_json(record), durable=True)
        self._close_streams(ws_id)  # S7: after the fence is durable, outside the writer lock

    def _matching_preparation(self, marker: Path, record: dict) -> bool:
        try:
            info = marker.lstat()
        except FileNotFoundError:
            return False
        except OSError:
            raise WorkspaceError("workspace preparation marker is unreadable") from None
        if (not stat.S_ISREG(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)):
            raise WorkspaceError("workspace preparation marker is untrusted")
        try:
            prior = self._read_status_document(marker)
        except (OSError, ValueError, RecursionError):
            raise WorkspaceError("workspace preparation marker is unreadable") from None
        if prior != record:
            raise WorkspaceError("workspace preparation identity differs")
        return True

    def _clear_retirement_preparation(self, ws_id: str, *, principal: dict[str, str], retirement_id: str) -> None:
        """Private recovery ONLY after canonical-lock SQL resolution proves active.

        This local custodian cannot establish a database outcome. Its trusted
        caller must retain that lock through this drained synchronous operation;
        a timeout, unknown COMMIT or unavailable database never calls this hook.
        Permanent retirement is never cleared, even with matching preparation.
        """
        self.status_projection(ws_id)
        with self._writer_at(self._find(ws_id)):
            record = self._preparation_record(ws_id, principal, retirement_id)
            retired = self._retirement_marker(ws_id)
            if retired.exists() or retired.is_symlink():
                raise WorkspaceError("workspace is retiring")
            marker = retired.with_name("preparing.json")
            if self._matching_preparation(marker, record):
                marker.unlink()
            # Retry also resolves an unlink whose directory sync was lost.
            _fsync_directory(marker.parent)

    def _promote_retirement_preparation(self, ws_id: str, *, principal: dict[str, str], retirement_id: str) -> None:
        """Private promotion ONLY after SQL proves this exact nonce committed.

        Persist the permanent fence before removing preparation; a crash between
        those operations stays closed and a retry can finish the same promotion.
        An already-permanent marker is an idempotent no-op, never reopening data.
        """
        self.status_projection(ws_id)
        with self._writer_at(self._find(ws_id)):
            record = self._preparation_record(ws_id, principal, retirement_id)
            retired = self._retirement_marker(ws_id)
            marker = retired.with_name("preparing.json")
            preparing = self._matching_preparation(marker, record)
            if not preparing and not (retired.exists() or retired.is_symlink()):
                raise WorkspaceError("workspace preparation is missing")
            self._begin_retirement(ws_id, principal=principal)
            if preparing:
                marker.unlink()
                _fsync_directory(marker.parent)

    def _begin_retirement(self, ws_id: str, *, principal: dict[str, str]) -> None:
        """D263 private filesystem fence, never an erasure/authorization API.

        The trusted coordinator must hold current human authority, admission
        exclusion and a quiescence proof before entry. No lock here crosses an
        await. Payloads and the existing writer inode remain untouched; only a
        separately reviewed custodian may subsequently purge its own payloads.
        A failed/lost acknowledgement may already have fenced the workspace.
        """
        if (not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or any(not isinstance(value, str) or not value for value in principal.values())):
            raise WorkspaceError("workspace retirement owner differs")
        self.status_projection(ws_id)  # validate canonical location before opening its lock
        with self._writer_at(self._find(ws_id)):
            self.status_projection(ws_id)
            if self.status(ws_id).get("principal") != principal:
                raise WorkspaceError("workspace retirement owner differs")
            marker = self._retirement_marker(ws_id)
            marker.parent.mkdir(exist_ok=True)  # backfill legacy ID; never release it
            # Persist the claim's entry before publishing inside it; retry may
            # find a directory left by an interrupted backfill. Best-effort on Windows.
            _fsync_directory(marker.parent.parent)
            record = {"schema": 1, "workspace_id": ws_id, "principal": dict(principal)}
            if marker.is_symlink():
                raise WorkspaceError("workspace retirement marker is untrusted")
            if marker.exists():
                try:
                    prior = self._read_status_document(marker)
                except (OSError, ValueError, RecursionError):
                    raise WorkspaceError("workspace retirement marker is unreadable") from None
                if prior != record:
                    raise WorkspaceError("workspace retirement owner differs")
                # Promotion may retry after replace succeeded but sync failed;
                # establish durability before removing its preparation fence.
                _fsync_directory(marker.parent)
                return
            # Adapt Hermes's mark_named_profile_deleted: use this store's
            # fsynced replacement, outside the payload tree, under its writer.
            _atomic_write(marker, _canonical_json(record), durable=True)
        self._close_streams(ws_id)  # S7: the permanent fence also retires the rings (idempotent)

    @contextmanager
    def _writer_at(self, folder: Path, *, timeout_s: float = 2.0, bounded: bool = False):
        """The same writer for design workspaces and explicit memory roots."""
        ws_id = str(folder.resolve())
        # Pattern from deepagents@4394bcd libs/code/deepagents_code/plugins/store.py (L60-71:
        # `lock.acquire(timeout=timeout)`): a bounded caller gives up instead of waiting forever.
        started = time.monotonic()
        if not self._lock.acquire(timeout=timeout_s if bounded else -1):
            raise _busy_writer(time.monotonic() - started, waited=timeout_s > 0)
        with _release(self._lock):
            held = getattr(self._writer_depth, "held", None)
            if held is None:
                held = self._writer_depth.held = set()
            if ws_id in held:
                yield
                return
            fd = os.open(folder / ".writer.lock", os.O_RDWR | os.O_CREAT)
            acquired = False
            try:
                deadline = time.monotonic() + timeout_s
                while True:
                    try:
                        if os.name == "nt":
                            import msvcrt
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        acquired = True
                        break
                    except OSError:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise _busy_writer(time.monotonic() - started, waited=timeout_s > 0) from None
                        time.sleep(min(0.05, remaining))
                held.add(ws_id)
                try:
                    yield
                finally:
                    held.remove(ws_id)
            finally:
                if acquired:
                    try:
                        if os.name == "nt":
                            import msvcrt
                            os.lseek(fd, 0, os.SEEK_SET)
                            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                        else:
                            import fcntl
                            fcntl.flock(fd, fcntl.LOCK_UN)
                    finally:
                        os.close(fd)
                else:
                    os.close(fd)

    def _memory_root(self, principal, folder: str) -> Path:
        """Trusted host identity, never a model-selected owner or OS path.

        Adapted from deepagents@4394bcd00b8eb46e7c423939643a0dfcfb5d8773
        libs/deepagents/deepagents/backends/store.py:StoreBackend._get_namespace:
        derive namespaces at access, without wildcard or caller-supplied members.
        Membership and run authority belong to the injected host port.
        """
        if folder not in ("user", "tenant"):
            raise WorkspaceError("memory folder refused")
        parts = [principal.client_id, principal.tenant_id]
        if folder == "user":
            parts.append(principal.subject_id)
        if any(type(part) is not str or not part.strip() for part in parts):
            raise WorkspaceError("memory owner refused")
        digest = hashlib.sha256(json.dumps(parts, ensure_ascii=False).encode("utf-8")).hexdigest()
        base = self.root / ".platform" / "memory" / folder / digest
        # No symlink may redirect an otherwise opaque owner root.
        for part in (self.root, *base.relative_to(self.root).parents):
            candidate = part if part == self.root else self.root / part
            if candidate.is_symlink():
                raise WorkspaceError("memory root refused")
        if base.is_symlink():
            raise WorkspaceError("memory root refused")
        if os.name == "nt":
            # Preserve full SHA-256 owner/revision names even below a long
            # trusted deployment root; never extend a model-provided OS path.
            base = Path("\\\\?\\" + str(base.resolve()))
        base.mkdir(parents=True, exist_ok=True)
        if (base / ".writer.lock").is_symlink():
            raise WorkspaceError("memory writer refused")
        return base

    def _memory_manifest(self, root: Path):
        path = root / "index.json"
        if path.is_symlink():
            raise WorkspaceError("memory index refused")
        if not path.exists():
            return {"files": {}, "receipts": {}}
        if path.stat().st_size > _MAX_FILE:
            raise WorkspaceError("memory index exceeds its bound")
        value = json.loads(path.read_text(encoding="utf-8"))
        if (not isinstance(value, dict) or set(value) != {"files", "receipts"}
                or not isinstance(value["files"], dict) or not isinstance(value["receipts"], dict)
                or len(value["files"]) > 200):
            raise WorkspaceError("memory index refused")
        for key, row in value["files"].items():
            if (not isinstance(row, dict) or type(row.get("path")) is not str
                    or key != row["path"].casefold()
                    or any(type(row.get(field)) is not str or re.fullmatch(r"[0-9a-f]{64}", row[field]) is None
                           for field in ("version", "sha256"))
                    or type(row.get("size")) is not int or not 0 <= row["size"] <= _MAX_FILE):
                raise WorkspaceError("memory index refused")
        return value

    def memory_read(self, principal, folder: str, path: str, *, _check=None):
        root = self._memory_root(principal, folder)
        with self._writer_at(root):
            if _check is not None:
                _check()  # 04.66: a tenant-folder lock may have waited after the outer check.
            row = self._memory_manifest(root)["files"].get(path.casefold())
            if row is None:
                return None
            if (row.get("client_id") != principal.client_id or row.get("tenant_id") != principal.tenant_id
                    or (folder == "user" and row.get("person") != principal.subject_id)):
                raise WorkspaceError("memory index refused")
            revision = root / "revisions" / (row["version"] + ".md")
            if (revision.is_symlink() or revision.parent.is_symlink()
                    or revision.stat().st_size > _MAX_FILE):
                raise WorkspaceError("memory revision refused")
            content = revision.read_bytes().decode("utf-8")
            if hashlib.sha256(content.encode("utf-8")).hexdigest() != row["sha256"]:
                raise WorkspaceError("memory revision differs from index")
            return {**row, "content": content}

    def memory_paths(self, principal, folder: str):
        root = self._memory_root(principal, folder)
        with self._writer_at(root):
            return tuple(row["path"] for row in self._memory_manifest(root)["files"].values())

    def _memory_session_index(self, principal, session_id: str, *, check):
        """04.66: derived context metadata, never an editable memory file.

        The user-root lock elects one first loader across processes. Lock order
        is user then tenant; ordinary memory writers hold only their own root.
        Missing files are retained too. Corruption never authorizes recapture.
        Atomic replacement proves process-crash safety, not Windows power loss.
        """
        from agentogami.api import FILE_READ_MAX_BYTES as MAX_READ_BYTES
        from agentogami.api import INDEX_CAPS, IndexFile, SessionIndex
        from agentogami.api import scan_memory_content as _scan_memory_content
        root = self._memory_root(principal, "user")
        with self._writer_at(root):
            check()
            directory = root / "session-indexes"
            if directory.is_symlink():
                raise WorkspaceError("memory session index refused")
            directory.mkdir(exist_ok=True)
            path = directory / (hashlib.sha256(session_id.encode("utf-8")).hexdigest() + ".json")
            if path.is_symlink():
                raise WorkspaceError("memory session index refused")
            if path.exists():
                if path.stat().st_size > MAX_READ_BYTES:
                    raise WorkspaceError("memory session index exceeds its bound")
                record = json.loads(path.read_bytes())
                if not isinstance(record, dict):
                    raise WorkspaceError("memory session index refused")
                digest = record.pop("snapshot_sha256", None)
                snapshot = SessionIndex.model_validate(record)
                if digest != hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest():
                    raise WorkspaceError("memory session index checksum differs")
            else:
                files = {}
                # Ported from hermes-agent@0a374d167424cdc730ce9761368b62255b551e58
                # tools/memory_tool_store.py:load_from_disk, with changes:
                # hard caps on loaded data, a durable combined owner/session
                # snapshot, and the existing scoped revision reader/locks.
                for folder, cap in INDEX_CAPS.items():
                    row = self.memory_read(principal, folder, "MEMORY.md", _check=check)
                    check()
                    content = "" if row is None else row.pop("content")
                    # Scan the entire byte-bounded source before the render cap.
                    if _scan_memory_content(content) is not None:
                        raise WorkspaceError("memory session index refused")
                    files[folder] = IndexFile(revision=row, content=content[:cap], truncated=len(content) > cap)
                snapshot = SessionIndex(format=1, client_id=principal.client_id, tenant_id=principal.tenant_id,
                    subject_id=principal.subject_id, session_id=session_id, **files)
                # Cropping can create a threat pattern absent from the full source.
                # Refuse the complete candidate before it becomes frozen authority.
                for folder in INDEX_CAPS:
                    if _scan_memory_content(getattr(snapshot, folder).content) is not None:
                        raise WorkspaceError("memory session index refused")
                record = snapshot.model_dump(mode="json")
                record["snapshot_sha256"] = hashlib.sha256(snapshot.model_dump_json().encode("utf-8")).hexdigest()
                text = json.dumps(record, ensure_ascii=False)
                if len(text.encode("utf-8")) > MAX_READ_BYTES:
                    raise WorkspaceError("memory session index exceeds its bound")
                _atomic_write(path, text, durable=True, pre_replace=check)
            if (snapshot.client_id, snapshot.tenant_id, snapshot.subject_id, snapshot.session_id) != (
                    principal.client_id, principal.tenant_id, principal.subject_id, session_id):
                raise WorkspaceError("memory session index refused")
            # A legacy, valid-checksum snapshot is still untrusted. Refuse it;
            # never recapture mutable sources to silently repair the session.
            for folder in INDEX_CAPS:
                if _scan_memory_content(getattr(snapshot, folder).content) is not None:
                    raise WorkspaceError("memory session index refused")
            check()
            return snapshot

    @staticmethod
    def _memory_fingerprint(folder, path, content, expected_version):
        return hashlib.sha256(json.dumps([folder, path, content, expected_version],
            ensure_ascii=False).encode("utf-8")).hexdigest()

    def memory_receipt(self, principal, folder, path, content, *, expected_version, key):
        """Observe a prior publication; no new mutation authority is exercised."""
        root = self._memory_root(principal, folder)
        with self._writer_at(root):
            saved = self._memory_manifest(root)["receipts"].get(key)
            if saved is None:
                return None
            if (not isinstance(saved, dict) or saved.get("fingerprint") !=
                    self._memory_fingerprint(folder, path, content, expected_version)):
                raise WorkspaceError("memory receipt binding changed")
            result = saved.get("result")
            if (not isinstance(result, dict) or result.get("client_id") != principal.client_id
                    or result.get("tenant_id") != principal.tenant_id or result.get("person") != principal.subject_id
                    or result.get("folder") != folder or result.get("path") != path):
                raise WorkspaceError("memory receipt binding changed")
            return result

    def memory_commit(self, principal, folder: str, path: str, content: str, *,
                      expected_version, key: str, run_id: str, check):
        """04.65: immutable bytes precede ONE atomic manifest/receipt publication.

        Reuse write_file/_write_proposal's writer and _atomic_write, with the
        04.45 manifest pattern: pre-publication orphan bytes confer no effect.
        Each retained revision records both authenticated person and run. The
        receipt is published with its current-file pointer, never afterwards.
        """
        root = self._memory_root(principal, folder)
        with self._writer_at(root):
            index = self._memory_manifest(root)
            fingerprint = self._memory_fingerprint(folder, path, content, expected_version)
            old_receipt = self.memory_receipt(principal, folder, path, content,
                expected_version=expected_version, key=key)
            if old_receipt is not None:
                return old_receipt
            check()  # fresh host authority AFTER the lock, through publication
            old = index["files"].get(path.casefold())
            if (None if old is None else old["version"]) != expected_version:
                raise WorkspaceError("memory revision changed; read it again")
            encoded = content.encode("utf-8")
            if len(encoded) > _MAX_FILE:
                raise WorkspaceError("memory file exceeds its bound")
            version = hashlib.sha256(key.encode("utf-8")).hexdigest()
            row = {"path": path, "version": version, "sha256": hashlib.sha256(encoded).hexdigest(),
                   "size": len(encoded), "run_id": run_id, "person": principal.subject_id,
                   "client_id": principal.client_id, "tenant_id": principal.tenant_id,
                   "previous": expected_version}
            result = {"folder": folder, **row}
            index["files"][path.casefold()] = row
            index["receipts"][key] = {"fingerprint": fingerprint, "result": result}
            text = json.dumps(index, ensure_ascii=False)
            if len(text.encode("utf-8")) > _MAX_FILE or len(index["files"]) > 200:
                raise WorkspaceError("memory folder exceeds its bound")
            revisions = root / "revisions"
            if revisions.is_symlink():
                raise WorkspaceError("memory revisions refused")
            revisions.mkdir(exist_ok=True)
            _atomic_write(revisions / (version + ".md"), content, durable=True)
            _atomic_write(revisions / (version + ".json"), json.dumps(row), durable=True)
            check()
            _atomic_write(root / "index.json", text, durable=True, pre_replace=check)
            return result

    # ------------------------------------------------------------------ #
    # lifecycle
    # ------------------------------------------------------------------ #
    def create(self, user_id: str = "u_local", *,
               principal: tuple[str, str, str] | None = None) -> str:
        # 05.10 / product-ux section 2 (I11): only the authenticated host
        # supplies this binding. Legacy callers remain unbound.
        if principal is not None and (
                not isinstance(principal, tuple) or len(principal) != 3
                or any(not isinstance(part, str) or not part
                       for part in principal)):
            raise WorkspaceError("principal must bind client, tenant and subject")
        if (not isinstance(user_id, str)
                or not _PATH_PART_RE.fullmatch(user_id)
                or user_id.startswith(".")):
            raise WorkspaceError(
                "user_id must be one non-hidden path component (letters, digits, "
                "dot, underscore, or hyphen)")
        with self._lock:
            while True:
                ws_id = "ws_" + uuid.uuid4().hex[:12]
                reservation = self._workspace_id_reservations / ws_id
                try:
                    reservation.mkdir()
                except FileExistsError:
                    continue
                # Backfill safety for roots created before the reservation
                # index existed. Keep the reservation if a legacy row already
                # owns this ID, then generate another.
                try:
                    self._find(ws_id)
                except KeyError:
                    pass
                else:
                    continue
                d = self._dir(user_id, ws_id, create=True)
                status = {
                    "schema": 1, "workspace_id": ws_id, "user_id": user_id,
                    "stage": "understand",
                    "gates": {}, "dirty": {
                        "needs": False, "design": False,
                        "build": False, "eval": False,
                    },
                    "spec_current": None, "built_specs": {},
                    "updated_at": _now(),
                }
                if principal is not None:
                    status["principal"] = dict(zip(
                        ("client_id", "tenant_id", "subject_id"), principal))
                with self.writer(ws_id):
                    _atomic_write(
                        d / "status.json", json.dumps(status, indent=2))
                    (d / "needs").mkdir()
                    (d / "design" / "spec").mkdir(parents=True)
                    (d / "eval" / "reports").mkdir(parents=True)
                return ws_id

    # ------------------------------------------------------------------ #
    # copying an agent (Issue #111, spec copy-agent section 2); hosts/agent_copy.py is the only caller
    # ------------------------------------------------------------------ #
    def reserve_workspace_id(self) -> str:
        """A fresh `ws_` id, reserved so no create can take it; the workspace itself is published by `publish_import`."""
        with self._lock:
            while True:
                ws_id = "ws_" + uuid.uuid4().hex[:12]
                reservation = self._workspace_id_reservations / ws_id
                try:
                    reservation.mkdir()
                except FileExistsError:
                    continue
                try:
                    self._find(ws_id)
                except KeyError:
                    pass
                else:
                    continue
                return ws_id

    def copy_staging_root(self) -> Path:
        """Where a copy's attempts are staged: under `.platform`, so `_find` never reads one as a workspace."""
        return self.root / ".platform" / "copy-staging"

    def open_import_staging(self, copy_id: str, attempt: int) -> Path:
        """A new empty folder for this attempt (a stale one of the same attempt is discarded first)."""
        if not isinstance(copy_id, str) or not _PATH_PART_RE.fullmatch(copy_id) or type(attempt) is not int or attempt < 1:
            raise WorkspaceError("copy staging needs a copy id and an attempt number")
        root = self.copy_staging_root()
        root.mkdir(parents=True, exist_ok=True)
        staging = root / f"{copy_id}.{attempt}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(mode=0o700)
        _fsync_directory(root)
        return staging

    def stage_import(self, staging: Path, ws_id: str, owner_folder: str, *, status: dict, files: dict) -> Path:
        """Write the new workspace's whole tree into `<staging>/workspace`, durably, nothing outside it: every file name is a
        relative POSIX path the module builds itself. Returns that folder; `publish_import` renames it into place."""
        if staging.parent != self.copy_staging_root() or not _PATH_PART_RE.fullmatch(owner_folder) or owner_folder.startswith("."):
            raise WorkspaceError("copy staging folder is not this store's")
        if status.get("workspace_id") != ws_id or status.get("user_id") != owner_folder:
            raise WorkspaceError("copy status names another workspace")
        tree = staging / "workspace"
        tree.mkdir(mode=0o700)
        for name in ("needs", "design", "design/spec", "design/spec-provenance", "eval", "eval/reports"):
            (tree / name).mkdir(exist_ok=True)
        for rel, content in {"status.json": json.dumps(status, indent=2), **files}.items():
            parts = [part for part in rel.split("/") if part]
            if not parts or any(not _PATH_PART_RE.fullmatch(part) for part in parts):
                raise WorkspaceError("copy file name is not a safe relative path")
            path = tree.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            data = content.encode("utf-8") if isinstance(content, str) else bytes(content)
            with open(path, "xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
        for folder, _, _ in os.walk(tree):
            _fsync_directory(Path(folder))
        return tree

    def publish_import(self, staging: Path, owner_folder: str, ws_id: str) -> None:
        """The copy starts to exist: `os.rename` the staged tree into `<root>/<owner_folder>/<ws_id>` and fsync the parent. Idempotent:
        a retry after the rename finds the workspace in place and its staging gone. Refuses if another tree already holds the id."""
        if staging.parent != self.copy_staging_root():
            raise WorkspaceError("copy staging folder is not this store's")
        tree, target = staging / "workspace", self._dir(owner_folder, ws_id, create=False)
        if target.exists():
            if tree.exists():
                raise WorkspaceError("copy target already exists")
            return
        if not tree.is_dir():
            raise WorkspaceError("copy staging is lost")
        target.parent.mkdir(parents=True, exist_ok=True)
        os.rename(tree, target)
        _fsync_directory(target.parent)

    def restore_import_shell(self, owner_folder: str, ws_id: str, principal: dict) -> None:
        """Issue #111 / (spec copy-agent section 4): an empty workspace folder for a `failed` copy whose rows landed but whose staging was lost,
        so the retirement coordinator can erase them. Idempotent; never touches a tree already there. Only `hosts/agent_copy.py` calls this."""
        if (not isinstance(owner_folder, str) or not _PATH_PART_RE.fullmatch(owner_folder) or owner_folder.startswith(".")
                or not isinstance(ws_id, str) or not _PATH_PART_RE.fullmatch(ws_id)):
            raise WorkspaceError("copy shell needs an owner folder and a workspace id")
        try:
            self._find(ws_id)
            return
        except KeyError:
            pass
        with self._lock:
            d = self._dir(owner_folder, ws_id, create=True)
            status = {"schema": 1, "workspace_id": ws_id, "user_id": owner_folder, "stage": "understand", "gates": {},
                      "dirty": {"needs": False, "design": False, "build": False, "eval": False}, "spec_current": None, "built_specs": {},
                      "updated_at": _now(), "principal": dict(principal)}
            with self.writer(ws_id):
                _atomic_write(d / "status.json", json.dumps(status, indent=2))
                (d / "needs").mkdir(exist_ok=True)
                (d / "design" / "spec").mkdir(parents=True, exist_ok=True)
                (d / "eval" / "reports").mkdir(parents=True, exist_ok=True)

    def discard_import_staging(self, staging: Path) -> None:
        if staging.parent != self.copy_staging_root():
            raise WorkspaceError("copy staging folder is not this store's")
        if staging.exists():
            shutil.rmtree(staging)
            _fsync_directory(staging.parent)

    def import_staging_folders(self) -> list[Path]:
        """Every attempt folder on disk: what the start-up sweep walks."""
        root = self.copy_staging_root()
        return sorted(path for path in root.iterdir() if path.is_dir()) if root.is_dir() else []

    def count_workspace_locations(self, user_id: str) -> int:
        """Count every canonical tenant workspace, readable or damaged.

        Admission must not gain quota by corrupting/removing ``status.json``.
        The directory location is the conservative authority for capacity.
        """
        if (not isinstance(user_id, str)
                or not _PATH_PART_RE.fullmatch(user_id)
                or user_id.startswith(".")):
            raise WorkspaceError("invalid workspace owner")
        account_dir = self.root / user_id
        if account_dir.is_symlink():
            raise WorkspaceError("workspace owner directory is not trusted")
        if not account_dir.is_dir():
            return 0
        # S9: a permanently retired workspace is deleted; its empty shell frees the owner's quota.
        return sum(
            1 for path in account_dir.iterdir()
            if _WORKSPACE_ID_RE.fullmatch(path.name) and not self._permanently_retired(path.name)
        )

    def list(self) -> list[dict]:
        out = []
        for status_file in self.root.glob("*/*/status.json"):
            out.append(self._read_status_document(status_file))
        return out

    def _permanently_retired(self, ws_id: str) -> bool:
        """True once the permanent retirement marker exists (an unreadable namespace is "not retired": the callers
        that decide anything fail closed on the markers themselves)."""
        try:
            marker = self._retirement_marker(ws_id)
            return marker.exists() or marker.is_symlink()
        except WorkspaceError:
            return False

    def list_readable(self, owner: str | None = None) -> tuple[list[dict], int]:
        """Return valid status projections plus a count of unreadable ones.

        `owner`, a path component, limits the scan to that owner's folder (`<root>/<owner>/*`), which is where a product
        workspace lives (`ProductServices.create` derives the folder from the caller's trusted identity); the scan then
        reads nothing of anyone else's workspaces, and its cost does not grow with them.

        The strict ``list()`` contract remains unchanged for callers that need
        corruption to fail the operation. The read-only fleet view uses this
        variant so one damaged workspace cannot hide every healthy tenant,
        while the returned count prevents silently describing the scan as
        complete.
        """
        out: list[dict] = []
        unreadable = 0
        if owner is not None and (not _PATH_PART_RE.fullmatch(owner) or owner.startswith(".")):
            raise WorkspaceError("invalid workspace owner")
        for workspace_dir in self.root.glob("*/*" if owner is None else f"{owner}/*"):
            # Platform-owned siblings (for example .platform/usage.sqlite3)
            # and arbitrary non-workspace debris are outside this scan. A
            # canonical workspace location with a missing/broken status is
            # still counted below.
            if (not _WORKSPACE_ID_RE.fullmatch(workspace_dir.name)
                    or not _PATH_PART_RE.fullmatch(workspace_dir.parent.name)
                    or workspace_dir.parent.name.startswith(".")
                    or self._permanently_retired(workspace_dir.name)):  # S9: a deleted workspace is not listed
                continue
            try:
                out.append(self._status_projection(workspace_dir))
            except (OSError, UnicodeError, ValueError, RecursionError):
                unreadable += 1
        return out, unreadable

    def list_rehydration_statuses(self) -> tuple[list[dict], list[dict]]:
        """Return independently readable startup rows and sanitized faults.

        Startup recovery cannot use strict :meth:`list`: one missing or
        damaged status must not prevent every healthy workspace from booting.
        Fault identities come only from canonical directory names; no field
        from an unreadable status is trusted or reflected.
        """
        out: list[dict] = []
        faults: list[dict] = []
        for workspace_dir in self.root.glob("*/*"):
            if (not _WORKSPACE_ID_RE.fullmatch(workspace_dir.name)
                    or not _PATH_PART_RE.fullmatch(workspace_dir.parent.name)
                    or workspace_dir.parent.name.startswith(".")
                    or self._permanently_retired(workspace_dir.name)):  # never rehydrate a deleted workspace
                continue
            try:
                out.append(self._status_projection(workspace_dir))
            except (OSError, UnicodeError, ValueError, RecursionError) as exc:
                ws_id = workspace_dir.name
                faults.append({
                    "workspace_id": (ws_id
                                     if _WORKSPACE_ID_RE.fullmatch(ws_id)
                                     else ""),
                    "error_type": type(exc).__name__[:80],
                })
        return out, faults

    def _status_projection(self, workspace_dir: Path) -> dict:
        """Read and validate one status row for read-only platform use."""
        account_dir = workspace_dir.parent
        account_id = account_dir.name
        ws_id = workspace_dir.name
        if (account_dir.is_symlink() or workspace_dir.is_symlink()
                or not workspace_dir.is_dir()
                or not _PATH_PART_RE.fullmatch(account_id)
                or account_id.startswith(".")
                or not _WORKSPACE_ID_RE.fullmatch(ws_id)):
            raise ValueError("malformed workspace location")
        status = self._read_status_document(workspace_dir / "status.json")
        if not isinstance(status, dict):
            raise ValueError("malformed workspace status")
        dirty = status.get("dirty", {})
        gates = status.get("gates", {})
        agent_id = status.get("client_agent_id")
        spec_current = status.get("spec_current")
        updated_at = status.get("updated_at")
        if (status.get("schema") != 1
                or status.get("workspace_id") != ws_id
                or status.get("user_id") != account_id
                or status.get("stage") not in _STAGES
                or not isinstance(gates, dict)
                or set(gates) - set(_GATE_EVENTS)
                or any(not isinstance(name, str)
                       or not isinstance(gate, dict)
                       or gate.get("state") not in ("passed", "failed")
                       for name, gate in gates.items())
                or not isinstance(dirty, dict)
                or set(dirty) - {"needs", "design", "build", "eval"}
                or any(not isinstance(value, bool)
                       for value in dirty.values())
                or (agent_id is not None
                    and (not isinstance(agent_id, str)
                         or not agent_id
                         or len(agent_id) > 128
                         or any(ord(ch) < 32 for ch in agent_id)))
                or (spec_current is not None
                    and (isinstance(spec_current, bool)
                         or not isinstance(spec_current, int)
                         or spec_current < 1))
                or not isinstance(updated_at, str)):
            raise ValueError("malformed workspace status")
        time.strptime(updated_at, "%Y-%m-%dT%H:%M:%SZ")
        # Only platform-consumed fields cross this partial-read seam. A
        # valid-but-irrelevant nested value cannot leak or type-break callers.
        return {
            "schema": 1,
            "workspace_id": ws_id,
            "user_id": account_id,
            "stage": status["stage"],
            "client_agent_id": agent_id,
            "spec_current": spec_current,
            "updated_at": updated_at,
            "gates": {
                name: {"state": gate["state"]}
                for name, gate in gates.items()
            },
            "dirty": dict(dirty),
        }

    def status(self, ws_id: str) -> dict:
        status = self._read_status_document(self._find(ws_id) / "status.json")
        self._current_scaffold_gate(ws_id,status['gates'])
        return status

    def _current_scaffold_gate(self, ws_id, gates):
        """05.20: a governed test pass never outlives its source/result proof.

        The event remains durable history. Status/build/export projections fail
        closed if later source changes or an unfinished/failed attempt supersedes
        it; no repair write or new gate state is invented by a read.
        """
        gate = gates.get('tools_tested',{})
        if gate.get('state') != 'passed':
            return
        if 'event_id' not in gate:
            # The operator projection retains only state. Verify its canonical
            # bounded status event pointer before projecting a scaffold pass.
            gate = self._read_status_document(self._find(ws_id)/'status.json')['gates'].get('tools_tested',{})
        event = next((e for e in self._events(ws_id) if e['event_id'] == gate.get('event_id')),None)
        payload = {} if event is None else event.get('payload') or {}
        if payload.get('op_id') is not None:
            from brain.ext.scaffold import _sandbox_tests_passed_for
            if not _sandbox_tests_passed_for(self,ws_id,payload.get('tool'),payload.get('version')):
                gates.pop('tools_tested',None)

    def status_projection(self, ws_id: str) -> dict:
        """Validated, fixed-field status for platform and operator reads."""
        if not isinstance(ws_id, str) or not _WORKSPACE_ID_RE.fullmatch(ws_id):
            raise KeyError(ws_id)
        projected = self._status_projection(self._find(ws_id))
        if projected["workspace_id"] != ws_id:
            raise KeyError(ws_id)
        self._current_scaffold_gate(ws_id,projected['gates'])
        return projected

    # ------------------------------------------------------------------ #
    # retired client-agent archives
    # ------------------------------------------------------------------ #
    def prepare_agent_archive(
        self, ws_id: str, *, agent_id: str, successor_agent_id: str,
        successor_spec_version: int, resolved: dict,
        transcript: list[dict], usage: dict, usage_durable: bool,
        reason: str,
    ) -> str:
        """Durably stage one immutable retirement snapshot before a switch.

        The returned opaque token names a hidden package. It is not a readable
        archive until :meth:`commit_agent_archive` verifies that workspace
        machine truth points at the intended successor and atomically renames
        the package into the final archive namespace.
        """
        self._validate_archive_agent_id("agent_id", agent_id)
        self._validate_archive_agent_id(
            "successor_agent_id", successor_agent_id)
        if agent_id == successor_agent_id:
            raise WorkspaceError("archive successor must be a new agent")
        self._validate_archive_version(
            "successor_spec_version", successor_spec_version)
        if not isinstance(resolved, dict):
            raise WorkspaceError("archived resolved BuildSpec must be an object")
        if not isinstance(usage_durable, bool):
            raise WorkspaceError("usage_durable must be bool")
        if (not isinstance(reason, str) or not reason or len(reason) > 512
                or any(ord(ch) < 32 for ch in reason)):
            raise WorkspaceError(
                "archive reason must be 1-512 printable characters")
        normalized_usage = self._normalize_usage(usage)
        transcript_doc = self._validate_archive_transcript({
            "schema": 1, "agent_id": agent_id,
            "messages": transcript,
        }, expected_agent_id=agent_id)
        transcript_text = _canonical_json(transcript_doc)
        transcript_bytes = transcript_text.encode("utf-8")
        transcript_sha = "sha256:" + hashlib.sha256(
            transcript_bytes).hexdigest()

        with self.writer(ws_id):
            workspace_dir, status = self._trusted_archive_workspace(ws_id)
            spec_version = status.get("spec_current")
            self._validate_archive_version("spec_version", spec_version)
            if status.get("client_agent_id") != agent_id:
                raise WorkspaceError(
                    "only the workspace's currently bound agent can be archived")
            if self.spec_version(ws_id, spec_version) != resolved:
                raise WorkspaceError(
                    "archived BuildSpec must equal the workspace's current "
                    "immutable spec")
            # The successor version must already be an immutable store artifact;
            # recovery can therefore compare status without trusting the caller.
            self.spec_version(ws_id, successor_spec_version)
            account_id = status["user_id"]
            archive_ref = self._archive_ref(agent_id)
            archive_root = self._agent_archive_root(
                workspace_dir, create=True)
            final_dir = archive_root / archive_ref
            if final_dir.exists() or final_dir.is_symlink():
                raise WorkspaceError(
                    f"agent {agent_id!r} already has a committed archive")

            while True:
                token = uuid.uuid4().hex
                pending_dir = archive_root / f".pending-{token}"
                try:
                    pending_dir.mkdir()
                except FileExistsError:
                    continue
                break
            metadata = {
                "schema": 1,
                "archive_ref": archive_ref,
                "commit_token": token,
                "agent_id": agent_id,
                "workspace_id": ws_id,
                "account_id": account_id,
                "retired_at": _now(),
                "reason": reason,
                "spec_version": spec_version,
                "successor_agent_id": successor_agent_id,
                "successor_spec_version": successor_spec_version,
                "resolved": resolved,
                "usage": normalized_usage,
                "usage_durable": usage_durable,
                "transcript_sha256": transcript_sha,
                "transcript_messages": len(transcript_doc["messages"]),
            }
            try:
                metadata = self._validate_archive_metadata(
                    metadata, workspace_dir=workspace_dir,
                    expected_ref=archive_ref)
                metadata_text = _canonical_json(metadata)
                if len(metadata_text.encode("utf-8")) > _MAX_FILE:
                    raise WorkspaceError(
                        "agent archive metadata exceeds the 2 MiB workspace "
                        "limit")
                _durable_write_new(
                    pending_dir / "transcript.json", transcript_text)
                _durable_write_new(
                    pending_dir / "metadata.json", metadata_text)
                _fsync_directory(pending_dir)
                _fsync_directory(archive_root)
            except BaseException:
                shutil.rmtree(pending_dir, ignore_errors=True)
                raise
            return token

    def commit_agent_archive(self, ws_id: str, token: str) -> dict:
        """Publish a staged archive iff status names its intended successor."""
        self._validate_archive_token(token)
        with self.writer(ws_id):
            workspace_dir, status = self._trusted_archive_workspace(ws_id)
            archive_root = self._agent_archive_root(
                workspace_dir, create=False)
            if not archive_root.is_dir():
                raise KeyError(token)
            pending_dir = archive_root / f".pending-{token}"
            if not pending_dir.exists():
                # An acknowledgement can be lost after the atomic rename.
                # Recover idempotently by matching the engine-minted token in
                # already-validated final metadata.
                for child in archive_root.iterdir():
                    if not _AGENT_ARCHIVE_RE.fullmatch(child.name):
                        continue
                    try:
                        metadata = self._read_archive_metadata_dir(
                            workspace_dir, child, expected_ref=child.name)
                    except (OSError, UnicodeError, ValueError,
                            RecursionError):
                        continue
                    if metadata["commit_token"] == token:
                        self._require_archive_successor(status, metadata)
                        return self._archive_descriptor(metadata)
                raise KeyError(token)
            self._require_safe_archive_entry(archive_root, pending_dir)
            metadata = self._read_archive_metadata_dir(
                workspace_dir, pending_dir)
            if metadata["commit_token"] != token:
                raise WorkspaceError("archive staging token does not match")
            self._read_archive_transcript_dir(pending_dir, metadata)
            self._require_archive_successor(status, metadata)
            final_dir = archive_root / metadata["archive_ref"]
            if final_dir.exists() or final_dir.is_symlink():
                existing = self._read_archive_metadata_dir(
                    workspace_dir, final_dir,
                    expected_ref=metadata["archive_ref"])
                self._read_archive_transcript_dir(final_dir, existing)
                if existing != metadata:
                    raise WorkspaceError(
                        "agent archive already exists with different metadata")
                shutil.rmtree(pending_dir)
            else:
                os.replace(pending_dir, final_dir)
            _fsync_directory(archive_root)
            return self._archive_descriptor(metadata)

    def abort_agent_archive(self, ws_id: str, token: str) -> bool:
        """Delete only an unpublished hidden package; final archives are safe."""
        self._validate_archive_token(token)
        with self.writer(ws_id):
            workspace_dir, _ = self._trusted_archive_workspace(ws_id)
            archive_root = self._agent_archive_root(
                workspace_dir, create=False)
            pending_dir = archive_root / f".pending-{token}"
            if not pending_dir.exists() and not pending_dir.is_symlink():
                return False
            self._require_safe_archive_entry(archive_root, pending_dir)
            shutil.rmtree(pending_dir)
            _fsync_directory(archive_root)
            return True

    def recover_agent_archives(self, ws_id: str) -> dict:
        """Resolve crash-left staging packages against current machine truth.

        A valid package whose intended successor is current is finalized. A
        valid package for a switch that never committed is aborted. Malformed
        or symlinked packages are left untouched and reported only by sanitized
        location/error type so recovery never follows attacker-selected paths.
        ``pending`` is the number of hidden packages left after recovery;
        callers must require it and ``faults`` to be empty before beginning a
        later supersession, while the intended successor is still unambiguous.
        """
        finalized: list[dict] = []
        aborted = 0
        faults: list[dict] = []
        with self.writer(ws_id):
            workspace_dir, status = self._trusted_archive_workspace(ws_id)
            archive_root = self._agent_archive_root(
                workspace_dir, create=False)
            if not archive_root.is_dir():
                return {
                    "finalized": [], "aborted": 0,
                    "pending": 0, "faults": [],
                }
            pending_entries = sorted(
                child for child in archive_root.iterdir()
                if child.name.startswith(".pending-")
            )
            for pending_dir in pending_entries:
                try:
                    match = _AGENT_ARCHIVE_PENDING_RE.fullmatch(
                        pending_dir.name)
                    if match is None:
                        raise WorkspaceError(
                            "malformed agent archive staging name")
                    token = match.group(1)
                    self._require_safe_archive_entry(
                        archive_root, pending_dir)
                    metadata = self._read_archive_metadata_dir(
                        workspace_dir, pending_dir)
                    self._read_archive_transcript_dir(
                        pending_dir, metadata)
                    if self._archive_successor_matches(status, metadata):
                        finalized.append(
                            self.commit_agent_archive(ws_id, token))
                    elif self.abort_agent_archive(ws_id, token):
                        aborted += 1
                except (OSError, UnicodeError, ValueError,
                        RecursionError) as exc:
                    faults.append({
                        "workspace_id": ws_id,
                        # Never reflect an attacker-chosen malformed staging
                        # name (or an opaque commit capability) into logs/API.
                        "archive_ref": ".pending",
                        "error_type": type(exc).__name__[:80],
                    })
            pending_count = sum(
                1 for child in archive_root.iterdir()
                if child.name.startswith(".pending-")
            )
        return {
            "finalized": finalized, "aborted": aborted,
            "pending": pending_count, "faults": faults,
        }

    def agent_archive(self, ws_id: str, agent_id: str) -> dict:
        """Lazily read one immutable archive's metadata (not its transcript)."""
        self._validate_archive_agent_id("agent_id", agent_id)
        workspace_dir, _ = self._trusted_archive_workspace(ws_id)
        archive_ref = self._archive_ref(agent_id)
        archive_dir = self._agent_archive_root(
            workspace_dir, create=False) / archive_ref
        if not archive_dir.exists() and not archive_dir.is_symlink():
            raise KeyError(agent_id)
        metadata = self._read_archive_metadata_dir(
            workspace_dir, archive_dir, expected_ref=archive_ref)
        if metadata["agent_id"] != agent_id:
            raise WorkspaceError("agent archive identity does not match its key")
        return self._public_archive_metadata(metadata)

    def agent_archive_transcript(
        self, ws_id: str, agent_id: str,
    ) -> list[dict]:
        """Lazily hash-verify and return one archived wire transcript."""
        self._validate_archive_agent_id("agent_id", agent_id)
        workspace_dir, _ = self._trusted_archive_workspace(ws_id)
        archive_ref = self._archive_ref(agent_id)
        archive_dir = self._agent_archive_root(
            workspace_dir, create=False) / archive_ref
        if not archive_dir.exists() and not archive_dir.is_symlink():
            raise KeyError(agent_id)
        metadata = self._read_archive_metadata_dir(
            workspace_dir, archive_dir, expected_ref=archive_ref)
        if metadata["agent_id"] != agent_id:
            raise WorkspaceError("agent archive identity does not match its key")
        return self._read_archive_transcript_dir(
            archive_dir, metadata)["messages"]

    def list_agent_archives(self) -> tuple[list[dict], list[dict]]:
        """Return lightweight valid descriptors and sanitized isolated faults."""
        descriptors: list[dict] = []
        faults: list[dict] = []
        for workspace_dir in self.root.glob("*/*"):
            if (not _WORKSPACE_ID_RE.fullmatch(workspace_dir.name)
                    or not _PATH_PART_RE.fullmatch(workspace_dir.parent.name)
                    or workspace_dir.parent.name.startswith(".")):
                continue
            ws_id = workspace_dir.name
            try:
                trusted, _ = self._trusted_archive_workspace(ws_id)
                if trusted != workspace_dir:
                    raise WorkspaceError("ambiguous workspace archive location")
                archive_root = self._agent_archive_root(
                    workspace_dir, create=False)
                if not archive_root.exists():
                    continue
                if archive_root.is_symlink() or not archive_root.is_dir():
                    raise WorkspaceError("agent archive root is not trusted")
            except (OSError, UnicodeError, ValueError,
                    RecursionError) as exc:
                faults.append({
                    "workspace_id": ws_id, "archive_ref": "",
                    "error_type": type(exc).__name__[:80],
                })
                continue
            for archive_dir in sorted(archive_root.iterdir()):
                if archive_dir.name.startswith(".pending-"):
                    continue
                if not _AGENT_ARCHIVE_RE.fullmatch(archive_dir.name):
                    if not archive_dir.name.startswith("."):
                        faults.append({
                            "workspace_id": ws_id,
                            # An invalid name is not an engine-minted archive
                            # reference and may contain hostile log content.
                            "archive_ref": "<invalid>",
                            "error_type": "WorkspaceError",
                        })
                    continue
                try:
                    metadata = self._read_archive_metadata_dir(
                        workspace_dir, archive_dir,
                        expected_ref=archive_dir.name)
                    descriptors.append(
                        self._archive_descriptor(metadata))
                except (OSError, UnicodeError, ValueError,
                        RecursionError) as exc:
                    faults.append({
                        "workspace_id": ws_id,
                        "archive_ref": archive_dir.name,
                        "error_type": type(exc).__name__[:80],
                    })
        descriptors.sort(key=lambda item: (
            item["workspace_id"], item["archive_ref"]))
        faults.sort(key=lambda item: (
            item["workspace_id"], item["archive_ref"]))
        return descriptors, faults

    # ------------------------------------------------------------------ #
    # files (authority-enforced public surface)
    # ------------------------------------------------------------------ #
    def read_file(self, ws_id: str, rel: str) -> str:
        p = self._resolve(ws_id, rel)
        if not p.is_file():
            raise WorkspaceFileMissing(f"no such file {rel!r}")
        return p.read_text(encoding="utf-8")

    def _session_mode_path(self, ws_id: str, session_id: str, *, _verified_fresh: bool = False) -> Path:
        # Same trusted designer association as hosts.brain:brain_client_services.
        # Only the host's shared canonical provenance verifier can opt a fresh
        # session into this format/path guard. Direct unbound calls still refuse.
        if not isinstance(session_id, str) or (session_id not in (f"brain:{ws_id}", f"agent:{ws_id}") and not (
            _verified_fresh is True and re.fullmatch(r"session_[0-9a-f]{32}", session_id)
        )):
            raise WorkspaceError("session is not bound to this workspace")
        self.status_projection(ws_id)
        # A short digest stays inside both the store's component cap and Windows
        # MAX_PATH once the existing atomic writer adds its sibling suffix.
        digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
        rel = f"session-modes/{digest}"
        path = self._resolve(ws_id, rel)
        # Reuse _proposal_path's canonical fixed-path check: a contained alias
        # must not turn a host-owned record into a model-writable narrative file.
        if path != self._find(ws_id).resolve() / rel:
            raise WorkspaceError("session mode fixed path cannot use an alias")
        return path

    def session_mode(self, ws_id: str, session_id: str, *, _verified_fresh: bool = False,
                     _initial_mode: str = "work") -> dict:
        """05.30/product-ux section 4: selected mode is separate from runs."""
        path = self._session_mode_path(ws_id, session_id, _verified_fresh=_verified_fresh)
        if not path.exists():
            if _initial_mode not in ("chat", "work"):
                raise WorkspaceError("unknown initial session mode")
            return {"session_id": session_id, "selected_mode": _initial_mode, "updated_at": None}
        try:
            with path.open("rb") as stream:
                raw = stream.read(_MAX_SESSION_MODE_BYTES + 1)
            if len(raw) > _MAX_SESSION_MODE_BYTES:
                raise ValueError()
            record = json.loads(raw)
            if (not isinstance(record, dict)
                    or set(record) != {"session_id", "selected_mode", "updated_at"}
                    or record["session_id"] != session_id
                    or record["selected_mode"] not in ("chat", "work")
                    or not isinstance(record["updated_at"], str)
                    or re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", record["updated_at"]) is None
                    or _canonical_json(record).rstrip("\n").encode("utf-8") != raw):
                raise ValueError()
            time.strptime(record["updated_at"], "%Y-%m-%dT%H:%M:%SZ")
            return record
        except (ValueError, TypeError, UnicodeError, RecursionError) as error:
            raise WorkspaceError("unreadable session mode record") from error

    def set_session_mode(self, ws_id: str, session_id: str, selected_mode: str, *, _verified_fresh: bool = False) -> dict:
        """Host-only selection; no run, model, tool or event admission."""
        if not isinstance(selected_mode, str) or selected_mode not in ("chat", "work"):
            raise WorkspaceError("unknown selected mode")
        path = self._session_mode_path(ws_id, session_id, _verified_fresh=_verified_fresh)
        with self.writer(ws_id):
            path = self._session_mode_path(ws_id, session_id, _verified_fresh=_verified_fresh)
            record = {"session_id": session_id, "selected_mode": selected_mode, "updated_at": _now()}
            # Reuse the store's atomic sibling replacement; Hermes
            # utils.py:atomic_write_text uses the same no-torn-file mechanism.
            _atomic_write(path, _canonical_json(record).rstrip("\n"))
            return record

    @staticmethod
    def _validate_lessons(content):
        """04.68: reuse this custodian's existing strict memory scanner edge."""
        from agentogami.api import scan_memory_content as _scan_memory_content
        from brain.lessons import validate_lessons
        if _scan_memory_content(content) is not None:
            raise WorkspaceError("workspace lessons injection refused")
        return validate_lessons(content)

    @staticmethod
    def _validate_scanned_note(rel, content):
        """The scanned note at `rel` (see _SCANNED_NOTES): the shared scanner first, then its own cap and shape."""
        if rel == "lessons-learned.md":
            return WorkspaceStore._validate_lessons(content)
        from agentogami.api import scan_memory_content as _scan_memory_content
        from brain.knowledge_map import validate_knowledge_map
        if _scan_memory_content(content) is not None:
            raise WorkspaceError("workspace knowledge map injection refused")
        return validate_knowledge_map(content)

    def write_file(self, ws_id: str, rel: str, content: str,
                   authority: str) -> None:
        """The ONE public write path. Refusals are recorded (§2.2).

        Serialized under the store lock (review M5): read-old → append-only
        check → snapshot → write happen atomically so concurrent writers
        cannot act on a stale ``old`` and lose statements."""
        if authority not in AUTHORITIES:
            raise WorkspaceError(f"unknown authority {authority!r}")
        p = self._resolve(ws_id, rel)
        # Select ownership from the same contained destination we will write.
        # normcase follows the platform: Windows aliases fold, POSIX case stays.
        rel = os.path.normcase(p.relative_to(self._find(ws_id).resolve()).as_posix()).replace("\\", "/")
        required = _authority_for(rel)
        if authority != required:
            self._emit(ws_id, "authority_violation",
                       {"path": rel, "caller": authority, "required": required})
            raise AuthorityError(
                f"{rel!r} is {required}-owned; a {authority!r} write is "
                "refused and has been recorded")
        if authority == "engine":
            raise AuthorityError(
                "engine writes go through the typed store methods, never the "
                "file surface")   # engine authority is never issued outward (§2.2)
        if len(content.encode("utf-8")) > _MAX_FILE:
            raise WorkspaceError(f"{rel!r} exceeds the 2 MiB file cap")
        if rel in _SCANNED_NOTES:
            self._validate_scanned_note(rel, content)
        with self.writer(ws_id):
            if rel in _SCANNED_NOTES:
                # Advanced edits use the SAME exact-intent writer and full-input
                # validation as governed note tools, including partial recovery.
                tool, result = _SCANNED_NOTES[rel]
                old = p.read_text(encoding="utf-8") if p.is_file() else None
                pending = self._brain_note_intent(ws_id, rel)
                if pending is not None and self._brain_note_receipt(ws_id, pending["key"], pending["request"]) is None:
                    if pending["content"] != content:
                        raise WorkspaceError("note write is pending recovery")
                    key, old = pending["key"], pending["old"]
                else:
                    if old == content:
                        return
                    key = "advanced-" + tool.removeprefix("update_") + ":" + uuid.uuid4().hex
                self.write_brain_note(ws_id, rel, key,
                    binding=[tool, "1", _brain_note_resource(ws_id, rel)], args={"text": content},
                    preconditions={"note_hash": None if old is None else "sha256:" + hashlib.sha256(old.encode("utf-8")).hexdigest()},
                    prepare=lambda previous: (self._validate_scanned_note(rel, content), result))
                return
            if rel in _BRAIN_NOTE_PATHS:
                pending = self._brain_note_intent(ws_id, rel)
                if pending is not None and self._brain_note_receipt(ws_id, pending["key"], pending["request"]) is None:
                    raise WorkspaceError("note write is pending recovery")
            if rel == "design/proposed-spec.json":
                pending = self._proposal_intent(ws_id)
                if pending is not None and self._proposal_receipt(ws_id, pending["key"], pending["hash"], pending['facts'].get('design_title')) is None:
                    raise WorkspaceError("proposal write is pending recovery")
            old = p.read_text(encoding="utf-8") if p.is_file() else None
            self._check_append_only(rel, old, content)
            if old is not None:                  # §2.4 content snapshots
                vdir = self._find(ws_id) / ".versions" / rel
                vdir.mkdir(parents=True, exist_ok=True)
                _atomic_write(vdir / f"{int(time.time() * 1000)}.md", old)
            p.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(p, content)
            self._emit(ws_id, "file_changed",
                       {"path": rel, "authority": authority})
            if rel == "needs/user-needs.md":
                self._statement_cascade(ws_id, old or "", content)
            # Docs-on-stage re-resolve (§4.3 / TURNKEY §3 "edit-on-stage =
            # requirement change → re-resolve diff"): the system prompt is
            # versioned WITH the spec, so editing it after a build makes the
            # design differ from what runs → design + build dirty, driving the
            # re-resolve diff (written on the next confirmed build).
            elif rel == "design/system-prompt.md" and old is not None \
                    and old != content:
                self.set_dirty(ws_id, ["design", "build"])

    def _brain_note_journal(self, ws_id: str, rel: str) -> Path:
        if rel not in _BRAIN_NOTE_PATHS:
            raise WorkspaceError("unknown brain note")
        token = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:24]
        return self._proposal_path(ws_id, f".brain-notes/{token}.json")

    def _brain_note_intent(self, ws_id: str, rel: str) -> dict | None:
        path = self._brain_note_journal(ws_id, rel)
        if not path.exists():
            return None
        cap = 12 * _MAX_FILE + _MAX_STATUS_BYTES  # same escaping bound as proposal intents
        with path.open("rb") as stream:
            raw = stream.read(cap + 1)
        try:
            value = json.loads(raw) if len(raw) <= cap else None
            if (not isinstance(value, dict)
                    or set(value) != {"schema", "key", "request", "binding", "old", "content", "result", "checksum"}
                    or value["schema"] != 1 or type(value["schema"]) is not int
                    or json.loads(self._proposal_document(value)) != value
                    or not isinstance(value["key"], str) or not 0 < len(value["key"]) <= _MAX_PROPOSAL_KEY_CHARS
                    or not isinstance(value["request"], str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", value["request"])
                    or not isinstance(value["binding"], list) or len(value["binding"]) != 3
                    or value["binding"][2] != _brain_note_resource(ws_id, rel)
                    or not isinstance(value["content"], str) or len(value["content"].encode("utf-8")) > _MAX_FILE
                    or (value["old"] is not None and (not isinstance(value["old"], str)
                        or len(value["old"].encode("utf-8")) > _MAX_FILE))
                    or not isinstance(value["result"], str) or len(value["result"].encode("utf-8")) > _MAX_STATUS_BYTES):
                raise ValueError()
            if rel in _SCANNED_NOTES:
                self._validate_scanned_note(rel, value["content"])
            return value
        except (ValueError, TypeError, KeyError, UnicodeError, RecursionError) as error:
            raise WorkspaceError("unreadable brain note intent") from error

    def _brain_note_receipt(self, ws_id: str, key: str, request: str) -> dict | None:
        for event in self._events(ws_id):
            payload = event.get("payload", {})
            if event.get("type") == "brain_note_written" and payload.get("operation_key") == key:
                if payload.get("request") != request:
                    raise WorkspaceError("note key belongs to different arguments or preconditions")
                if (set(payload) != {"operation_key", "request", "path", "content_hash", "model_result", "checksum"}
                        or json.loads(self._proposal_document(payload)) != payload
                        or payload["path"] not in _BRAIN_NOTE_PATHS
                        or not isinstance(payload["model_result"], str)
                        or len(payload["model_result"].encode("utf-8")) > _MAX_STATUS_BYTES
                        or not isinstance(payload["content_hash"], str)
                        or not re.fullmatch(r"sha256:[0-9a-f]{64}", payload["content_hash"])):
                    raise WorkspaceError("unreadable brain note receipt")
                return payload
        return None

    def write_brain_note(self, ws_id: str, rel: str, key: str, *, binding: list,
                         args: dict, preconditions: dict, prepare, check=None, current_preconditions=None) -> dict:
        """05.17 / design 7.3, 8.3-8.4: exact-intent idempotent note append/replace.

        Adapted from this store's _write_proposal: same writer, fixed-path guard,
        checksum, fsynced atomic replacements, deterministic snapshot and event
        receipt. Never recompute an append after a partial effect or replay a
        committed result over later content. No durable lookup claims absence.

        P83: `current_preconditions` ({"note_hash": ...} read by the caller under this writer, right after a
        `_BrainNoteChanged`) replaces the prepared note hash in the ONE stale-note comparison below, which runs before any
        intent exists. It is not part of the request digest (`preconditions` is), so a re-send of the same key with the
        original preconditions still finds this write's intent or receipt.
        """
        journal = self._brain_note_journal(ws_id, rel)
        path = self._proposal_path(ws_id, rel)
        if (not isinstance(key, str) or not 0 < len(key) <= _MAX_PROPOSAL_KEY_CHARS
                or not isinstance(binding, list) or len(binding) != 3
                or binding[2] != _brain_note_resource(ws_id, rel)):
            raise WorkspaceError("invalid brain note binding")
        def replace(path, text):
            if check is None:
                self._proposal_replace(path, text)
            else:
                _atomic_write(path, text, durable=True, pre_replace=check)
        request = "sha256:" + hashlib.sha256(_canonical_json([binding, args, preconditions]).encode("utf-8")).hexdigest()
        with self.writer(ws_id):
            if check is not None:
                check()
            receipt = self._brain_note_receipt(ws_id, key, request)
            if receipt is not None:
                return receipt
            intent = self._brain_note_intent(ws_id, rel)
            if intent is not None and intent["key"] != key:
                if self._brain_note_receipt(ws_id, intent["key"], intent["request"]) is None:
                    raise WorkspaceError("another note write is pending recovery")
                intent = None
            if intent is not None and (intent["request"] != request or intent["binding"] != binding):
                raise WorkspaceError("note key belongs to different arguments or preconditions")
            if path.exists() and path.stat().st_size > _MAX_FILE:
                raise WorkspaceError("brain note exceeds the 2 MiB file cap")
            current = path.read_text(encoding="utf-8") if path.is_file() else None
            if intent is None:
                expected = None if current is None else "sha256:" + hashlib.sha256(current.encode("utf-8")).hexdigest()
                if (preconditions if current_preconditions is None else current_preconditions).get("note_hash") != expected:
                    raise _BrainNoteChanged("brain note changed since preparation")
                content, result = prepare(current)
                if rel in _SCANNED_NOTES:
                    self._validate_scanned_note(rel, content)
                # The brain's notes are living notes. This governed writer replaces and removes entries by id,
                # so the append-only rule of write_file (PLATFORM-CONTRACTS 3.3) does not apply to it.
                intent = {"schema": 1, "key": key, "request": request, "binding": binding,
                          "old": current, "content": content, "result": result}
                # Validate before persisting even an intent; reject oversized
                # renderings through the identical bounded recovery decoder.
                if (not isinstance(content, str) or len(content.encode("utf-8")) > _MAX_FILE
                        or not isinstance(result, str) or len(result.encode("utf-8")) > _MAX_STATUS_BYTES):
                    raise _BrainNoteRenderRefused("brain note exceeds its bounded record limit")
                replace(journal, self._proposal_document(intent))
                intent = self._brain_note_intent(ws_id, rel)
            if current not in (intent["old"], intent["content"]):
                raise WorkspaceError("brain note changed outside its validated intent")
            if intent["old"] is not None and intent["old"] != intent["content"]:
                token = hashlib.sha256(key.encode("utf-8")).hexdigest()[:32]
                snapshot = self._proposal_path(ws_id, f".versions/{rel}/n_{token}.md")
                if not snapshot.exists():
                    replace(snapshot, intent["old"])
                elif snapshot.stat().st_size > _MAX_FILE or snapshot.read_text(encoding="utf-8") != intent["old"]:
                    raise WorkspaceError("brain note snapshot differs from validated intent")
            if current != intent["content"]:
                replace(path, intent["content"])
            # No legacy dirty cascade for the brain's living notes. The brain's phases are derived from engine
            # records and say what is out of date; a new need must not leave design/build "dirty" beside a passed Design.
            receipt = {"operation_key": key, "request": request, "path": rel,
                       "content_hash": "sha256:" + hashlib.sha256(intent["content"].encode("utf-8")).hexdigest(),
                       "model_result": intent["result"]}
            receipt = json.loads(self._proposal_document(receipt))
            self.record_event(ws_id, "brain_note_written", receipt)
            self._emit(ws_id, "file_changed", {"path": rel, "authority": "brain"})
            return receipt

    def _proposal_path(self, ws_id: str, rel: str) -> Path:
        path = self._resolve(ws_id, rel)
        if path != self._find(ws_id).resolve() / rel:
            raise WorkspaceError("proposal fixed path cannot use an alias")
        return path

    @staticmethod
    def _proposal_document(intent: dict) -> str:
        value = {key: item for key, item in intent.items() if key != "checksum"}
        checksum = hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()
        return json.dumps({**value, "checksum": checksum})

    def _proposal_intent(self, ws_id: str) -> dict | None:
        """One bounded engine-owned validated intent (03.26; design sections 7.3, 8.4)."""
        path = self._proposal_path(ws_id, ".proposal-write.json")
        if not path.exists():
            return None
        # JSON escaping can expand each of two capped file strings sixfold.
        cap = 12 * _MAX_FILE + _MAX_STATUS_BYTES
        with path.open("rb") as stream:
            raw = stream.read(cap + 1)
        if len(raw) > cap:
            raise WorkspaceError("proposal intent exceeds its bounded record limit")
        try:
            value = json.loads(raw)
            if (not isinstance(value, dict)
                    or set(value) != {"schema", "key", "hash", "content", "old", "facts", "result", "notified", "binding", "checksum"}
                    or json.loads(self._proposal_document(value)) != value
                    or type(value["schema"]) is not int or value["schema"] != 1
                    or not isinstance(value["key"], str) or not 0 < len(value["key"]) <= _MAX_PROPOSAL_KEY_CHARS
                    or not isinstance(value["content"], str)
                    or len(value["content"].encode("utf-8")) > _MAX_FILE
                    or (value["old"] is not None and (not isinstance(value["old"], str)
                        or len(value["old"].encode("utf-8")) > _MAX_FILE))
                    or not isinstance(value["facts"], dict) or not isinstance(value["result"], str)
                    or len(value["result"].encode("utf-8")) > _MAX_STATUS_BYTES
                    or type(value["notified"]) is not bool
                    or value["binding"] != ["propose_spec", "1", f"brain:workspace:{ws_id}:proposal", value["key"], value["hash"]]
                    or value["hash"] != "sha256:" + hashlib.sha256(value["content"].encode("utf-8")).hexdigest()
                    or value["facts"].get("hash") != value["hash"]):
                raise ValueError()
            result = json.loads(value["result"])
            title = value['facts'].get('design_title')
            if title is not None and validate_design_title(title) != title:
                raise ValueError()
            if result != {**value["facts"], "workspace_id": ws_id, "spec_hash": value["hash"],
                          "note": result.get("note")}:
                raise ValueError()
            return value
        except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as error:
            raise WorkspaceError("unreadable proposal intent") from error

    def _proposal_receipt(self, ws_id: str, key: str, digest: str,
                          design_title: str | None = None) -> dict | None:
        for event in self._events(ws_id):
            payload = event.get("payload", {})
            if event.get("type") == "spec_proposed" and payload.get("operation_key") == key:
                if payload.get("hash") != digest or payload.get('design_title') != design_title:
                    raise WorkspaceError("proposal key belongs to different content")
                # New receipts retain the exact original result, independent of
                # mutable research packs or a scanner's missing conversation.
                result = payload.get("model_result")
                if not isinstance(result, str) or len(result.encode("utf-8")) > _MAX_STATUS_BYTES:
                    raise WorkspaceError("unreadable proposal receipt")
                try:
                    if design_title is not None and validate_design_title(design_title) != design_title:
                        raise ValueError()
                    shown = json.loads(result)
                    facts = {k: v for k, v in payload.items() if k not in ("operation_key", "model_result")}
                    if (not isinstance(shown, dict) or shown != {**facts, "workspace_id": ws_id,
                            "spec_hash": digest, "note": shown.get("note")}):
                        raise ValueError()
                except (ValueError, TypeError, RecursionError) as error:
                    raise WorkspaceError("unreadable proposal receipt") from error
                return payload
        return None

    def proposal_title(self, ws_id: str) -> str | None:
        """05.24 read-only: only a committed typed proposal receipt supplies a title.

        Never read pending intents, free-form design prose or repair during GET.
        """
        for event in reversed(self._events(ws_id)):
            payload = event.get('payload', {})
            if event.get('type') == 'spec_proposed' and payload.get('design_title') is not None:
                receipt = self._proposal_receipt(ws_id, payload.get('operation_key'),
                    payload.get('hash'), payload['design_title'])
                return receipt['design_title']
        return None

    @staticmethod
    def _proposal_replace(path: Path, content: str) -> None:
        # Reuse the contained writer/replace mechanism; inherit Hermes
        # utils.py:atomic_write_text's file and directory fsync precautions.
        _atomic_write(path, content)
        with path.open("r+b") as stream:
            os.fsync(stream.fileno())
        _fsync_directory(path.parent)

    def _write_proposal(self, ws_id: str, content: str, key: str, *,
                        facts: dict | None = None, result: str | None = None,
                        design_title: str | None = None) -> str | None:
        """Resume only an exact validated intent; absent facts never start an effect.

        The fsynced receipt is the commit point. One deterministic snapshot and
        a single active intent make every earlier phase repeatable. Transient
        hub delivery is at most once: a crash after claiming it can lose it.
        """
        digest = "sha256:" + hashlib.sha256(content.encode("utf-8")).hexdigest()
        if design_title is not None:
            try:
                if validate_design_title(design_title) != design_title:
                    raise ValueError()
            except ValueError:
                raise WorkspaceError('invalid design title') from None
        with self.writer(ws_id):
            receipt = self._proposal_receipt(ws_id, key, digest, design_title)
            if receipt is not None:
                return receipt["model_result"]
            intent = self._proposal_intent(ws_id)
            if intent is not None and intent["key"] != key:
                if self._proposal_receipt(ws_id, intent["key"], intent["hash"], intent['facts'].get('design_title')) is None:
                    raise WorkspaceError("another proposal write is pending recovery")
                intent = None
            if intent is not None and (intent["hash"] != digest or intent['facts'].get('design_title') != design_title):
                raise WorkspaceError("proposal key belongs to different content")
            path = self._proposal_path(ws_id, "design/proposed-spec.json")
            journal = self._proposal_path(ws_id, ".proposal-write.json")
            if intent is None:
                if facts is None:
                    return None
                if facts.get('design_title') != design_title:
                    raise WorkspaceError('proposal title differs from validated facts')
                if (not isinstance(key, str) or not 0 < len(key) <= _MAX_PROPOSAL_KEY_CHARS
                        or len(content.encode("utf-8")) > _MAX_FILE):
                    raise WorkspaceError("proposal exceeds its bounded record limit")
                if path.exists() and path.stat().st_size > _MAX_FILE:
                    raise WorkspaceError("previous proposal exceeds the 2 MiB file cap")
                intent = {"schema": 1, "key": key, "hash": digest, "content": content,
                          "old": path.read_text(encoding="utf-8") if path.is_file() else None,
                          "facts": facts, "result": result, "notified": False,
                          "binding": ["propose_spec", "1", f"brain:workspace:{ws_id}:proposal", key, digest]}
                self._proposal_replace(journal, self._proposal_document(intent))
                intent = self._proposal_intent(ws_id)  # same schema/bounds on write and recovery
            if path.exists() and path.stat().st_size > _MAX_FILE:
                raise WorkspaceError("current proposal exceeds the 2 MiB file cap")
            current = path.read_text(encoding="utf-8") if path.is_file() else None
            if current not in (intent["old"], content):
                raise WorkspaceError("proposal changed outside its validated intent")
            if intent["old"] is not None:
                token = hashlib.sha256(key.encode("utf-8")).hexdigest()
                snapshot = self._proposal_path(ws_id, f".versions/design/proposed-spec.json/p_{token[:56]}.md")
                if not snapshot.exists():
                    self._proposal_replace(snapshot, intent["old"])
                elif snapshot.stat().st_size > _MAX_FILE or snapshot.read_text(encoding="utf-8") != intent["old"]:
                    raise WorkspaceError("proposal snapshot differs from validated intent")
            # No subsequent proposal can pass the pending-intent fence. A
            # restarted writer can therefore only complete this same content.
            if current != content:
                self._proposal_replace(path, content)
            self.record_event(ws_id, "spec_proposed", {**intent["facts"], "operation_key": key,
                                                       "model_result": intent["result"]})
            if not intent["notified"]:
                intent["notified"] = True
                self._proposal_replace(journal, self._proposal_document(intent))
                self._emit(ws_id, "file_changed", {"path": "design/proposed-spec.json", "authority": "brain"})
                self.hub.publish(f"brain:{ws_id}", "proposal", ws_id, intent["facts"])
            return intent["result"]

    # ------------------------------------------------------------------ #
    # events & gates (engine authority — internal, typed)
    # ------------------------------------------------------------------ #
    def record_weekly_approval(self, ws_id: str, payload: dict) -> str:
        """The weekly check's switch. Its one caller is the Quality tab route's handler (through
        agentogami.hosts.quality_weekly_start.record_approval, pinned by tests/hosts/test_quality_weekly_ledger.py)."""
        return self.record_event(ws_id, "quality_weekly_approval", payload, subject="quality-weekly", _internal=True)

    def record_weekly_start(self, ws_id: str, payload: dict) -> str:
        """The record of one week's weekly check (the evaluation it started, or its refusal), by the quality scanner."""
        return self.record_event(ws_id, "quality_weekly_start", payload, subject="quality-weekly", _internal=True)

    def record_event(self, ws_id: str, event_type: str, payload: dict | None = None,
                     *, subject: str | None = None, _internal: bool = False) -> str:
        """Record a VERIFIED event; update any gate it is allowed to set.

        ``user_confirmed`` / ``user_rejected`` are produced ONLY via
        :meth:`record_user_confirmation` (review: record_event was public and
        could forge the user's confirmation) — the ``_internal`` gate makes
        the "one producer" rule true at the store API layer, not just by
        convention."""
        if event_type in ("user_confirmed", "user_rejected") and not _internal:
            raise WorkspaceError(
                f"{event_type!r} may be produced only by "
                "record_user_confirmation() — never record_event() directly")
        if event_type in _WEEKLY_EVENTS and not _internal:
            # review 1: the weekly check's switch authorizes recurring spend without a click, so it (and the record of
            # each week's start) has one producer each, never a generic record_event
            raise WorkspaceError(
                f"{event_type!r} may be produced only by "
                "record_weekly_approval() or record_weekly_start() — never record_event() directly")
        event_id = "ev_" + uuid.uuid4().hex[:12]
        entry = {"event_id": event_id, "type": event_type,
                 "subject": subject, "payload": payload or {}, "at": _now()}
        with self.writer(ws_id):
            d = self._find(ws_id)
            prior = None
            if event_type in ("user_confirmed", "user_rejected"):
                # An event append can survive a crash before its status/ledger
                # projections. Recover that event, never append a second one.
                for candidate in self._events(ws_id):
                    if candidate.get("type") in ("user_confirmed", "user_rejected") \
                            and candidate.get("payload", {}).get("request_id") == (payload or {}).get("request_id"):
                        if (candidate["type"], candidate.get("subject"), candidate.get("payload")) != (event_type, subject, payload):
                            raise WorkspaceError("request_id belongs to another confirmation")
                        prior = candidate
                        break
            if prior is None:
                with (d / "events.jsonl").open("a", encoding="utf-8") as f:
                    f.write(json.dumps(entry) + "\n")
                    f.flush()
                    os.fsync(f.fileno())
            else:
                entry = prior
                event_id = entry["event_id"]
            status = self.status(ws_id)
            if event_type == 'sandbox_tests_started' and (payload or {}).get('op_id') is not None:
                status['gates'].pop('tools_tested',None)
            for gate, (etype, esubject) in _GATE_EVENTS.items():
                if event_type == etype and (esubject is None
                                            or subject == esubject):
                    status["gates"][gate] = {
                        "state": "passed", "verified_by": event_type,
                        "event_id": event_id, "at": entry["at"]}
                    self._emit(ws_id, "gate_update",
                               {"gate": gate, "state": "passed",
                                "verified_by": event_type,
                                "event_id": event_id})
                    if gate == "spec_confirmed":
                        status["dirty"]["design"] = False
                    if gate == "eval_accepted":
                        status["dirty"]["eval"] = False
            failed = event_type.endswith("_failed")
            if failed:
                for gate, (etype, _s) in _GATE_EVENTS.items():
                    if etype == event_type.replace("_failed", "_passed"):
                        status["gates"][gate] = {
                            "state": "failed", "verified_by": event_type,
                            "event_id": event_id, "at": entry["at"]}
            self._write_status(ws_id, status)
        return event_id

    def record_user_confirmation(self, ws_id: str, *, subject: str,
                                 subject_ref: str, decision: str,
                                 request_id: str, grant_id: str | None = None) -> dict:
        """THE only producer of ``user_confirmed`` (§4.2).

        Idempotent AND persisted (review M8): the whole check→record→remember
        sequence is under one lock hold (no check-release-recheck race), and
        the ledger lives in ``confirmations.json`` so a server restart still
        deduplicates a client retry. Callers that enrich the result (the
        server's build) persist the enriched form via :meth:`remember_result`
        BEFORE responding, so a replay returns the enriched result (review
        M1) — never a second side-effect."""
        if decision not in ("confirm", "reject"):
            raise WorkspaceError("decision must be 'confirm' or 'reject'")
        with self.writer(ws_id):
            prior = self._confirmations(ws_id).get(request_id)
            if prior is not None:
                return prior
            etype = "user_confirmed" if decision == "confirm" else "user_rejected"
            event_id = self.record_event(
                ws_id, etype, {"subject_ref": subject_ref,
                               "request_id": request_id,
                               **({"grant_id": grant_id} if grant_id is not None else {})},
                subject=subject, _internal=True)
            result = {"event_id": event_id, "subject": subject,
                      "decision": decision}
            # Ratchet 2026-07-11 (adversarial review): the ledger entry is
            # marked _pending until the caller's enrichment (build/register/
            # append) lands via remember_result — a same-request_id retry in
            # that window must NOT be handed this bare result as if it were
            # the outcome (it has no built/registered/case_id truth in it).
            self._remember(ws_id, request_id, {**result, "_pending": True})
            return result

    def recall_result(self, ws_id: str, request_id: str) -> dict | None:
        """The persisted (possibly enriched) result for a request_id."""
        with self.writer(ws_id):
            return self._confirmations(ws_id).get(request_id)

    def confirmed_ref(self, ws_id: str, subject: str) -> str | None:
        """The ``subject_ref`` of the latest ``user_confirmed`` for ``subject``
        — the content hash of the artifact the user actually approved. Intake's
        ``make_knowledgebase`` compares the current proposed URL list against
        this so a list rewritten AFTER approval is refused (TOCTOU; hard-rule 2,
        confirmation binds to content)."""
        p = self._find(ws_id) / "events.jsonl"
        if not p.is_file():
            return None
        ref = None
        for line in p.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            e = json.loads(line)
            if e.get("type") == "user_confirmed" and e.get("subject") == subject:
                ref = (e.get("payload") or {}).get("subject_ref")
        return ref

    def remember_result(self, ws_id: str, request_id: str, result: dict) -> None:
        """Persist an enriched confirmation result (build outcome)."""
        with self.writer(ws_id):
            self._remember(ws_id, request_id, result)

    def build_lock(self, ws_id: str) -> threading.Lock:
        """Per-workspace build mutex (review follow-up): the caller holds it
        across check-hash → build → record so two SIMULTANEOUS confirms with
        different request_ids cannot both pass ``built_for_hash`` and
        double-build. Serializing builds per workspace is correct — there is
        one proposal per workspace at a time."""
        with self._lock:
            return self._build_locks.setdefault(ws_id, threading.Lock())

    def built_for_hash(self, ws_id: str, spec_hash: str) -> dict | None:
        """The build outcome for a proposal content-hash, if already built —
        so two clicks with different request_ids but the SAME reviewed design
        never build twice (review M3)."""
        return self.status(ws_id).get("built_specs", {}).get(spec_hash)

    def record_built(self, ws_id: str, spec_hash: str, outcome: dict) -> None:
        with self.writer(ws_id):
            status = self.status(ws_id)
            status.setdefault("built_specs", {})[spec_hash] = outcome
            self._write_status(ws_id, status)

    # ------------------------------------------------------------------ #
    # golden set + eval reports (EVAL-CONTRACT §§1, 5, 7 — engine-typed)
    # ------------------------------------------------------------------ #
    def golden_set(self, ws_id: str) -> dict:
        """The golden set. Stored as JSON content in golden-set.yaml — JSON
        is a valid YAML subset, so the contract filename holds while the
        stdlib-only core needs no YAML parser (decision recorded here)."""
        p = self._find(ws_id) / "eval" / "golden-set.yaml"
        if not p.is_file():
            return {"schema": 1, "workspace_id": ws_id, "cases": []}
        return json.loads(p.read_text(encoding="utf-8"))

    def append_golden_case(self, ws_id: str, case: dict,
                           *, approved_by: str) -> str:
        """ENGINE appends on user approval (EVAL-CONTRACT §1: every case
        carries the user_confirmed event id; the brain only proposes)."""
        for field_ in ("kind", "input", "expected", "difficulty", "privacy"):
            if field_ not in case:
                raise WorkspaceError(f"golden case missing {field_!r}")
        if case["privacy"] not in ("normal", "sensitive"):
            raise WorkspaceError(
                "golden case privacy must be 'normal' or 'sensitive'")
        with self.writer(ws_id):
            gs = self.golden_set(ws_id)
            n = 1 + max((int(c["id"][1:]) for c in gs["cases"]), default=0)
            stored = {**case, "id": f"G{n}", "approved_by": approved_by,
                      "added_at": _now()}
            gs["cases"].append(stored)
            _atomic_write(self._find(ws_id) / "eval" / "golden-set.yaml",
                          json.dumps(gs, indent=2))
        self._emit(ws_id, "golden_case_added",
                   {"id": stored["id"], "difficulty": case["difficulty"]})
        return stored["id"]

    def record_feedback(self, ws_id: str, *, rating: str,
                        comment: str = "", run_ref: str | None = None) -> str:
        """Record a client feedback item (EVAL-CONTRACT §7 P3.5 — the moat's
        raw input). Engine-typed + append-only (feedback/items.jsonl,
        engine-owned): a 👎/👍 is telemetry the platform records, never
        LLM-written. The comment is HOSTILE third-party content (§7 / BRAIN-SPEC
        §3.5): stored verbatim as data — a reader must quote it, never obey it.
        Returns the stable ``fb_…`` source_ref a promoted eval case cites."""
        if rating not in ("up", "down"):
            raise WorkspaceError("feedback rating must be 'up' or 'down'")
        fb_id = "fb_" + uuid.uuid4().hex[:12]
        entry = {"id": fb_id, "rating": rating, "comment": comment,
                 "run_ref": run_ref, "at": _now(), "promoted": False}
        with self.writer(ws_id):
            d = self._find(ws_id) / "feedback"
            d.mkdir(parents=True, exist_ok=True)
            with (d / "items.jsonl").open("a", encoding="utf-8") as f:
                f.write(json.dumps(entry) + "\n")
        self._emit(ws_id, "feedback_recorded",
                   {"id": fb_id, "rating": rating})
        return fb_id

    def feedback(self, ws_id: str) -> list[dict]:
        p = self._find(ws_id) / "feedback" / "items.jsonl"
        if not p.is_file():
            return []
        return [json.loads(line) for line in
                p.read_text(encoding="utf-8").splitlines() if line.strip()]

    def mark_feedback_promoted(self, ws_id: str, fb_id: str) -> bool:
        """Flag a feedback item as promoted (EVAL-CONTRACT §7) — called by the
        engine when a promoted-feedback golden case is confirmed, so the moat
        telemetry counter is accurate. Engine-typed; rewrites the engine-owned
        log atomically (the flag is engine machine-truth, not the brain's)."""
        with self.writer(ws_id):
            p = self._find(ws_id) / "feedback" / "items.jsonl"
            if not p.is_file():
                return False
            items = [json.loads(line) for line in
                     p.read_text(encoding="utf-8").splitlines() if line.strip()]
            hit = False
            for it in items:
                if it.get("id") == fb_id and not it.get("promoted"):
                    it["promoted"] = True
                    hit = True
            if hit:
                _atomic_write(p, "\n".join(json.dumps(it) for it in items)
                              + "\n")
        if hit:
            self._emit(ws_id, "feedback_promoted", {"id": fb_id})
        return hit

    def write_eval_report(self, ws_id: str, report: dict) -> str:
        """ENGINE writes the before/after report (EVAL-CONTRACT §5)."""
        with self.writer(ws_id):
            rid = (f"v{report.get('spec_version', 0)}-{time.time_ns()}-"
                   f"{uuid.uuid4().hex[:8]}")
            target = self._find(ws_id) / "eval" / "reports" / f"{rid}.json"
            # Materialize the report before announcing its durable event. A
            # failed first write must never leave an event pointing at no file.
            _atomic_write(target, json.dumps(report, indent=2))
            event_id = self.record_event(ws_id, "eval_report", {
                "report_ref": rid,
                "spec_version": report.get("spec_version", 0),
                "passed": report["totals"]["passed"],
                "total": report["totals"]["of"],
                "still_failing": report["still_failing"],
            })
            report["report_event"] = event_id
            _atomic_write(target, json.dumps(report, indent=2))
        self._emit(ws_id, "eval_report",
                   {"report": rid, "report_ref": rid,
                    "spec_version": report.get("spec_version", 0),
                    "passed": report["totals"]["passed"],
                    "of": report["totals"]["of"],
                    "total": report["totals"]["of"],
                    "still_failing": report["still_failing"]})
        return rid

    def eval_reports(self, ws_id: str, *, repair: bool = True) -> list[dict]:
        """All reports, oldest→newest, each carrying its ``report_ref`` (the
        engine-assigned artifact id = the filename stem) — the ref an
        eval-report confirmation binds to (ratchet 2026-07-11: the persisted
        file never contained it, so no client could bind honestly)."""
        with self.writer(ws_id):
            d = self._find(ws_id) / "eval" / "reports"
            if not d.is_dir():
                return []
            event_by_report = {}
            for event in self._events(ws_id):
                if event.get("type") == "eval_report":
                    report_ref = (event.get("payload") or {}).get("report_ref")
                    if isinstance(report_ref, str):
                        event_by_report.setdefault(report_ref, event)
            reports = []
            for path in d.glob("*.json"):
                report = json.loads(path.read_text(encoding="utf-8"))
                report_ref = path.stem
                if _NEW_EVAL_REPORT_RE.fullmatch(report_ref):
                    event = event_by_report.get(report_ref)
                    if event is None:
                        # First report write succeeded but the durable event did
                        # not: the orphan is not visible or confirmable.
                        continue
                    if report.get("report_event") != event["event_id"]:
                        # Crash after event append but before the second report
                        # write: the event repairs this rebuildable cross-ref.
                        # Read-only operator projections can request the same
                        # authoritative in-memory view without writing repair
                        # output as a side effect of their GET.
                        report["report_event"] = event["event_id"]
                        if repair:
                            _atomic_write(path, json.dumps(report, indent=2))
                reports.append({**report, "report_ref": report_ref})
        # Version prefixes sort lexically (v10 before v2), so report time is
        # the cross-version authority. Legacy reports without `at` stay first.
        return sorted(reports, key=lambda report: (
            report.get("at", ""), report["report_ref"],
        ))

    def confirm_latest_eval_report(
        self, ws_id: str, *, report_ref: str, request_id: str,
    ) -> dict:
        """Atomically bind user confirmation to the latest complete report."""
        with self.writer(ws_id):
            prior = self._confirmations(ws_id).get(request_id)
            if prior is not None:
                return prior
            reports = self.eval_reports(ws_id)
            if not reports:
                raise WorkspaceError(
                    "no eval report exists yet — run the test set first")
            if report_ref != reports[-1]["report_ref"]:
                raise WorkspaceError(
                    "a newer report exists (or this ref names no report) — "
                    "review the current report and accept that one")
            return self.record_user_confirmation(
                ws_id, subject="eval-report", subject_ref=report_ref,
                decision="confirm", request_id=request_id,
            )

    def project_eval_acceptance(
        self, ws_id: str, report_ref: str, accepted_event_id: str,
    ) -> list[dict]:
        """Project one durable report acceptance into calibration metadata.

        The user event remains authoritative. This file is a rebuildable,
        prompt-free projection and never sets a gate.
        """
        event = next((item for item in self._events(ws_id)
                      if item.get("event_id") == accepted_event_id), None)
        if event is None or event.get("type") != "user_confirmed" \
                or event.get("subject") != "eval-report" \
                or (event.get("payload") or {}).get("subject_ref") != report_ref:
            raise WorkspaceError(
                "calibration projection requires the matching durable "
                "user_confirmed eval-report event")
        return self._reconcile_judge_calibration(ws_id)

    def judge_calibration(
        self, ws_id: str, judge_model: str, *, repair: bool = True,
    ) -> list[dict]:
        if not isinstance(judge_model, str) or not judge_model:
            raise WorkspaceError("judge_model must be a non-empty string")
        return [row for row in self._reconcile_judge_calibration(
                    ws_id, repair=repair)
                if row["judge_model"] == judge_model]

    def judge_calibration_status(
        self, ws_id: str, judge_model: str, *, repair: bool = True,
        case_ids: set[str] | frozenset[str] | None = None,
    ) -> dict:
        rows = self.judge_calibration(ws_id, judge_model, repair=repair)
        if case_ids is not None:
            rows = [row for row in rows if row["case_id"] in case_ids]
        # DECISION-NEEDED (P3-DESIGN item 3): accepted reports do not define a
        # human disagreement label, and the numeric thresholds are founder-
        # owned. Recording samples is safe; claiming calibration is not.
        return {
            "model": judge_model,
            "sample_count": len(rows),
            "agreement": None,
            "calibrated": False,
            "min_cases": judge_limits.JUDGE_CALIBRATION_MIN_CASES,
            "min_agreement": judge_limits.JUDGE_CALIBRATION_MIN_AGREEMENT,
            "decision_needed": (
                "define per-verdict human agreement semantics and approve "
                "JUDGE_CALIBRATION_MIN_CASES/MIN_AGREEMENT"),
        }

    def _events(self, ws_id: str) -> list[dict]:
        path = self._find(ws_id) / "events.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in
                path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _reconcile_judge_calibration(
        self, ws_id: str, *, repair: bool = True,
    ) -> list[dict]:
        """Derive accepted judge evidence and optionally repair its projection."""
        with self.writer(ws_id):
            accepted: dict[str, dict] = {}
            for event in self._events(ws_id):
                if event.get("type") == "user_confirmed" \
                        and event.get("subject") == "eval-report":
                    report_ref = (event.get("payload") or {}).get("subject_ref")
                    if isinstance(report_ref, str):
                        accepted.setdefault(report_ref, event)
            reports = {report["report_ref"]: report
                       for report in self.eval_reports(ws_id, repair=repair)}
            expected = []
            for report_ref, event in accepted.items():
                report = reports.get(report_ref)
                if report is None:
                    continue
                model = (report.get("judge") or {}).get("model")
                if not isinstance(model, str) or not model:
                    continue
                for case in report.get("cases", []):
                    judge_ref = case.get("judge_ref")
                    if not isinstance(judge_ref, str) \
                            or case.get("result") not in ("passed", "failed"):
                        continue
                    expected.append({
                        "schema": 1,
                        "accepted_event_id": event["event_id"],
                        "report_ref": report_ref,
                        "judge_model": model,
                        "case_id": case["id"],
                        "judge_ref": judge_ref,
                        "verdict": case["result"],
                        "accepted_at": event["at"],
                    })

            canonical = []
            seen = set()
            for row in expected:
                key = (row["report_ref"], row["case_id"], row["judge_ref"])
                if key not in seen:
                    canonical.append(row)
                    seen.add(key)
            path = self._find(ws_id) / "eval" / "judge-calibration.jsonl"
            existing = None
            malformed = False
            if path.is_file():
                try:
                    existing = [json.loads(line) for line in
                                path.read_text(encoding="utf-8").splitlines()
                                if line.strip()]
                except (json.JSONDecodeError, UnicodeDecodeError):
                    existing = []
                    malformed = True
            if repair and (malformed or (existing != canonical
                                         and (existing is not None
                                              or canonical))):
                _atomic_write(path, "".join(
                    json.dumps(row, sort_keys=True) + "\n"
                    for row in canonical))
            return list(canonical)

    def consume_proposed_case(self, ws_id: str, *, event_id: str) -> None:
        """Engine-typed: retire ``eval/proposed-case.json`` once its case is
        appended (ratchet 2026-07-11: the proposal outliving its approval let
        a remounted card re-approve the same content into a DUPLICATE golden
        case). The content survives in the golden set + the confirmation
        event; the file itself is consumed exactly once per approval."""
        with self.writer(ws_id):
            p = self._find(ws_id) / "eval" / "proposed-case.json"
            if p.is_file():
                p.unlink()
        self._emit(ws_id, "file_changed",
                   {"path": "eval/proposed-case.json", "authority": "engine",
                    "consumed_by": event_id})

    # P3 Phase 1's canonical fields. Each completed run is one immutable row;
    # aggregates are queries, never a second persisted counter.
    _USAGE_FIELDS = ("cost_usd", "prompt_tokens", "completion_tokens",
                     "cache_read_tokens", "turns")
    # Optional on a run's usage (absent = 0), validated and kept on the record as given (an
    # archive keeps the whole Usage shape; the legacy fold keeps _USAGE_FIELDS). A ledger
    # column since next-round item j (G7-R7's DECISION-NEEDED, Review 17): rows written with
    # it carry ``schema`` 2; rows from before the column keep ``schema`` 1 and 0.
    _USAGE_OPTIONAL_FIELDS = ("cache_write_tokens",)
    _LEDGER_FIELDS = _USAGE_FIELDS + _USAGE_OPTIONAL_FIELDS
    _LEDGER_SCHEMA = 2
    _LEDGER_SUMS = ", ".join(f"SUM({name})" for name in _LEDGER_FIELDS) + ", SUM(runs)"

    def initialize_usage_ledger(self) -> None:
        """Create the one durable ledger at composition time, never on GET."""
        self._usage_connection().close()

    def begin_usage_run(
        self, *, run_ref: str, account_id: str, workspace_id: str | None,
        agent_id: str, source: str, started_at: str | None = None,
    ) -> bool:
        """Durably mark provider work as pending before the provider is called.

        A matching replay leaves the original start time untouched. A completed
        run is also a successful replay and never recreates a pending intent.
        """
        self._validate_usage_scope(
            run_ref=run_ref, account_id=account_id, workspace_id=workspace_id,
            agent_id=agent_id, source=source)
        at = started_at or _now()
        self._validate_usage_time(at)
        expected = (account_id, workspace_id, agent_id, source)
        conn = self._usage_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            completed = conn.execute(
                "SELECT account_id, workspace_id, agent_id, source "
                "FROM usage_deltas WHERE run_ref = ?", (run_ref,)).fetchone()
            if completed is not None:
                if completed != expected:
                    raise WorkspaceError(
                        f"usage run_ref {run_ref!r} already has different scope")
                conn.commit()
                return False
            inserted = conn.execute(
                "INSERT INTO usage_run_intents "
                "(schema, run_ref, account_id, workspace_id, agent_id, source, "
                "started_at) VALUES (?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(run_ref) DO NOTHING",
                (1, run_ref, account_id, workspace_id, agent_id, source, at),
            ).rowcount
            if not inserted:
                prior = conn.execute(
                    "SELECT account_id, workspace_id, agent_id, source "
                    "FROM usage_run_intents WHERE run_ref = ?",
                    (run_ref,)).fetchone()
                if prior != expected:
                    raise WorkspaceError(
                        f"usage run_ref {run_ref!r} already has different scope")
            conn.commit()
            return bool(inserted)
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def abort_usage_run(
        self, *, run_ref: str, account_id: str, workspace_id: str | None,
        agent_id: str, source: str,
    ) -> bool:
        """Cancel an intent when its provider call was never scheduled.

        This is a narrow host-recovery seam, not a general reconciliation
        mechanism.  The accepting host may call it only while handling a
        failed ``begin_usage_run`` acknowledgement, before it has submitted
        provider work.  Exact scope matching prevents one host from retiring
        another run's debt, and a completed delta is never removed.
        """
        self._validate_usage_scope(
            run_ref=run_ref, account_id=account_id, workspace_id=workspace_id,
            agent_id=agent_id, source=source)
        expected = (account_id, workspace_id, agent_id, source)
        conn = self._usage_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            completed = conn.execute(
                "SELECT account_id, workspace_id, agent_id, source "
                "FROM usage_deltas WHERE run_ref = ?", (run_ref,)).fetchone()
            if completed is not None:
                if completed != expected:
                    raise WorkspaceError(
                        f"usage run_ref {run_ref!r} already has different scope")
                conn.commit()
                return False
            pending = conn.execute(
                "SELECT account_id, workspace_id, agent_id, source "
                "FROM usage_run_intents WHERE run_ref = ?",
                (run_ref,)).fetchone()
            if pending is None:
                conn.commit()
                return False
            if pending != expected:
                raise WorkspaceError(
                    f"usage run_ref {run_ref!r} already has different scope")
            deleted = conn.execute(
                "DELETE FROM usage_run_intents WHERE run_ref = ?", (run_ref,),
            ).rowcount
            conn.commit()
            return bool(deleted)
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def record_usage_delta(
        self, *, run_ref: str, account_id: str, workspace_id: str | None,
        agent_id: str, source: str, usage: dict,
        recorded_at: str | None = None,
    ) -> bool:
        """Persist one completed host run exactly once.

        The accepting host mints ``run_ref``. Replaying the same record is
        idempotent; reusing a ref for different usage is an integrity error.
        The transaction commits before the host can publish run completion.
        """
        normalized = self._normalize_usage(usage)
        self._validate_usage_scope(
            run_ref=run_ref, account_id=account_id, workspace_id=workspace_id,
            agent_id=agent_id, source=source)
        at = recorded_at or _now()
        self._validate_usage_time(at)
        expected_scope = (account_id, workspace_id, agent_id, source)
        conn = self._usage_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            intent = conn.execute(
                "SELECT account_id, workspace_id, agent_id, source "
                "FROM usage_run_intents WHERE run_ref = ?", (run_ref,)).fetchone()
            if intent is not None and intent != expected_scope:
                raise WorkspaceError(
                    f"usage run_ref {run_ref!r} already has different scope")
            inserted = self._insert_usage_delta(
                conn, run_ref=run_ref, account_id=account_id,
                workspace_id=workspace_id, agent_id=agent_id,
                source=source, usage=normalized, recorded_at=at, runs=1)
            conn.execute(
                "DELETE FROM usage_run_intents WHERE run_ref = ?", (run_ref,))
            conn.commit()
            return inserted
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def usage_totals(
        self, *, account_id: str | None = None,
        workspace_id: str | None = None, since: str | None = None,
    ) -> dict:
        """Derive totals from the one append-only usage authority.

        ``since`` supports Phase-2 admission. Every included row has a
        canonical completion timestamp; unfinished run intents are counted
        separately and never contribute guessed usage.
        """
        if since is not None:
            self._validate_usage_time(since)
        if workspace_id is not None:
            status = self.status(workspace_id)
            if account_id is not None and status.get("user_id") != account_id:
                raise WorkspaceError(
                    "workspace usage account does not match workspace owner")

        conn = self._usage_connection()
        try:
            conditions: list[str] = []
            params: list[object] = []
            if account_id is not None:
                conditions.append("account_id = ?")
                params.append(account_id)
            if workspace_id is not None:
                conditions.append("workspace_id = ?")
                params.append(workspace_id)
            if since is not None:
                conditions.append("recorded_at >= ?")
                params.append(since)
            where = " WHERE " + " AND ".join(conditions) if conditions else ""
            pending_conditions = [
                "started_at >= ?" if condition == "recorded_at >= ?"
                else condition for condition in conditions]
            pending_where = (
                " WHERE " + " AND ".join(pending_conditions)
                if pending_conditions else "")
            # Python sqlite3 does not open a transaction for SELECT. An
            # explicit read transaction keeps all projections on one snapshot.
            conn.execute("BEGIN")

            total_row = conn.execute(
                "SELECT " + self._LEDGER_SUMS + " FROM usage_deltas" + where,
                params).fetchone()
            usage_total, run_count = self._usage_sum(total_row)

            by_agent = []
            for row in conn.execute(
                    "SELECT workspace_id, agent_id, source, " +
                    self._LEDGER_SUMS + " FROM usage_deltas" + where +
                    " GROUP BY workspace_id, agent_id, source "
                    "ORDER BY workspace_id, agent_id, source", params):
                agent_usage, agent_runs = self._usage_sum(row[3:])
                by_agent.append({
                    "workspace_id": row[0], "agent_id": row[1],
                    "source": row[2], "usage": agent_usage,
                    "run_count": agent_runs,
                })

            workspace_conditions = [*conditions, "workspace_id IS NOT NULL"]
            workspace_where = " WHERE " + " AND ".join(workspace_conditions)
            by_workspace = []
            for row in conn.execute(
                    "SELECT workspace_id, " + self._LEDGER_SUMS +
                    " FROM usage_deltas" + workspace_where + " GROUP BY workspace_id "
                    "ORDER BY workspace_id", params):
                workspace_usage, workspace_runs = self._usage_sum(row[1:])
                by_workspace.append({
                    "workspace_id": row[0], "usage": workspace_usage,
                    "run_count": workspace_runs,
                })

            by_account = []
            for row in conn.execute(
                    "SELECT account_id, " + self._LEDGER_SUMS +
                    " FROM usage_deltas" + where +
                    " GROUP BY account_id ORDER BY account_id", params):
                account_usage, account_runs = self._usage_sum(row[1:])
                by_account.append({
                    "account_id": row[0], "usage": account_usage,
                    "run_count": account_runs,
                })
            pending_by_account = [
                {"account_id": row[0], "run_count": row[1]}
                for row in conn.execute(
                    "SELECT account_id, COUNT(*) FROM usage_run_intents" +
                    pending_where + " GROUP BY account_id ORDER BY account_id",
                    params)
            ]
            pending_workspace_conditions = [
                *pending_conditions, "workspace_id IS NOT NULL"]
            pending_workspace_where = (
                " WHERE " + " AND ".join(pending_workspace_conditions))
            pending_by_workspace = [
                {"workspace_id": row[0], "run_count": row[1]}
                for row in conn.execute(
                    "SELECT workspace_id, COUNT(*) FROM usage_run_intents" +
                    pending_workspace_where +
                    " GROUP BY workspace_id ORDER BY workspace_id", params)
            ]
            pending_run_count = conn.execute(
                "SELECT COUNT(*) FROM usage_run_intents" + pending_where,
                params).fetchone()[0]
            return {"usage_total": usage_total, "run_count": run_count,
                    "pending_run_count": pending_run_count,
                    "by_agent": by_agent, "by_workspace": by_workspace,
                    "by_account": by_account,
                    "pending_by_account": pending_by_account,
                    "pending_by_workspace": pending_by_workspace}
        finally:
            conn.close()

    def accrue_usage(self, ws_id: str, usage: dict) -> None:
        """Legacy single-tenant fold for an unhooked superseded agent.

        Hosted metering never reads or writes this compatibility counter.
        It remains only so ``usage_ledger=None`` preserves the existing wire
        and read/write behavior exactly.
        """
        if not usage:
            return
        with self.writer(ws_id):
            p = self._find(ws_id) / "billing-cumulative.json"
            current = json.loads(p.read_text(encoding="utf-8")) \
                if p.is_file() else {field_name: 0
                                     for field_name in self._USAGE_FIELDS}
            for field_name in self._USAGE_FIELDS:
                current[field_name] = (
                    current.get(field_name, 0) + (usage.get(field_name) or 0))
            _atomic_write(p, json.dumps(current, indent=2))

    def cumulative_usage(self, ws_id: str) -> dict:
        """Legacy folded total; the hosted ledger never reads this file."""
        p = self._find(ws_id) / "billing-cumulative.json"
        if not p.is_file():
            return {field_name: 0 for field_name in self._USAGE_FIELDS}
        return json.loads(p.read_text(encoding="utf-8"))

    @classmethod
    def _normalize_usage(cls, usage: dict) -> dict:
        if not isinstance(usage, dict):
            raise WorkspaceError("usage must be an object")
        unknown = sorted(
            set(usage) - set(cls._LEDGER_FIELDS))
        if unknown:
            raise WorkspaceError(f"unknown usage fields: {unknown}")
        out: dict[str, int | float] = {}
        cost = usage.get("cost_usd", 0)
        if isinstance(cost, bool) or not isinstance(cost, (int, float)) \
                or not math.isfinite(cost) or cost < 0:
            raise WorkspaceError("cost_usd must be finite and nonnegative")
        out["cost_usd"] = float(cost)
        for field_name in cls._USAGE_FIELDS[1:]:
            value = usage.get(field_name, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise WorkspaceError(
                    f"{field_name} must be a nonnegative integer")
            out[field_name] = value
        for field_name in cls._USAGE_OPTIONAL_FIELDS:
            if field_name not in usage:
                continue
            value = usage[field_name]
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise WorkspaceError(
                    f"{field_name} must be a nonnegative integer")
            out[field_name] = value
        return out

    @staticmethod
    def _validate_usage_time(value: str) -> None:
        pattern = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z"
        if not isinstance(value, str) or re.fullmatch(pattern, value) is None:
            raise WorkspaceError("usage timestamp must be UTC ISO-8601")
        try:
            parsed = time.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
        except ValueError as exc:
            raise WorkspaceError(
                "usage timestamp must be UTC ISO-8601 (YYYY-MM-DDTHH:MM:SSZ)"
            ) from exc
        if time.strftime("%Y-%m-%dT%H:%M:%SZ", parsed) != value:
            raise WorkspaceError(
                "usage timestamp must be canonical UTC ISO-8601")

    def _validate_usage_scope(
        self, *, run_ref: str, account_id: str,
        workspace_id: str | None, agent_id: str, source: str,
    ) -> None:
        if not isinstance(run_ref, str) or not run_ref or len(run_ref) > 200:
            raise WorkspaceError("run_ref must be a non-empty string <= 200 chars")
        if not isinstance(account_id, str) or not account_id:
            raise WorkspaceError("account_id is required for usage")
        if not isinstance(agent_id, str) or not agent_id:
            raise WorkspaceError("agent_id is required for usage")
        if source not in ("client", "brain"):
            raise WorkspaceError("usage source must be 'client' or 'brain'")
        if source == "brain" and workspace_id is None:
            raise WorkspaceError("brain usage requires a workspace_id")
        if workspace_id is not None:
            owner = self.status(workspace_id).get("user_id")
            if owner != account_id:
                raise WorkspaceError(
                    "workspace usage account does not match workspace owner")

    def _usage_connection(self) -> sqlite3.Connection:
        d = self.root / ".platform"
        d.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(d / "usage.sqlite3", timeout=30.0)
        conn.execute("PRAGMA busy_timeout = 30000")
        conn.execute("PRAGMA synchronous = FULL")
        if not self._usage_schema_ready:
            with self._usage_schema_lock:
                if not self._usage_schema_ready:
                    self._enable_usage_wal(conn)
                    conn.executescript("""
                        CREATE TABLE IF NOT EXISTS usage_run_intents (
                            schema INTEGER NOT NULL,
                            run_ref TEXT PRIMARY KEY,
                            account_id TEXT NOT NULL,
                            workspace_id TEXT,
                            agent_id TEXT NOT NULL,
                            source TEXT NOT NULL
                                CHECK (source IN ('client', 'brain')),
                            started_at TEXT NOT NULL
                        );
                        CREATE TABLE IF NOT EXISTS usage_deltas (
                            schema INTEGER NOT NULL,
                            run_ref TEXT PRIMARY KEY,
                            account_id TEXT NOT NULL,
                            workspace_id TEXT,
                            agent_id TEXT NOT NULL,
                            source TEXT NOT NULL
                                CHECK (source IN ('client', 'brain')),
                            recorded_at TEXT NOT NULL,
                            day_utc TEXT NOT NULL,
                            cost_usd REAL NOT NULL CHECK (cost_usd >= 0),
                            prompt_tokens INTEGER NOT NULL
                                CHECK (prompt_tokens >= 0),
                            completion_tokens INTEGER NOT NULL
                                CHECK (completion_tokens >= 0),
                            cache_read_tokens INTEGER NOT NULL
                                CHECK (cache_read_tokens >= 0),
                            turns INTEGER NOT NULL CHECK (turns >= 0),
                            runs INTEGER NOT NULL CHECK (runs >= 0),
                            cache_write_tokens INTEGER NOT NULL DEFAULT 0
                                CHECK (cache_write_tokens >= 0)
                        );
                        CREATE INDEX IF NOT EXISTS usage_by_account_time
                            ON usage_deltas(account_id, recorded_at);
                        CREATE INDEX IF NOT EXISTS usage_by_account_day
                            ON usage_deltas(account_id, day_utc);
                        CREATE INDEX IF NOT EXISTS usage_by_workspace
                            ON usage_deltas(workspace_id);
                        CREATE INDEX IF NOT EXISTS usage_by_agent
                            ON usage_deltas(agent_id);
                        CREATE INDEX IF NOT EXISTS usage_intents_by_account_time
                            ON usage_run_intents(account_id, started_at);
                        CREATE INDEX IF NOT EXISTS usage_intents_by_workspace
                            ON usage_run_intents(workspace_id);
                        CREATE INDEX IF NOT EXISTS usage_intents_by_agent
                            ON usage_run_intents(agent_id);
                    """)
                    self._migrate_usage_ledger(conn)
                    self._usage_schema_ready = True
        return conn

    @staticmethod
    def _migrate_usage_ledger(conn: sqlite3.Connection) -> bool:
        """Next-round item j: a ledger created before the ``cache_write_tokens``
        column gains it, default 0, its rows kept. The check and the ALTER run in
        one write transaction, so two processes opening the same old ledger
        migrate it once; a ledger that has the column is left alone."""
        conn.execute("BEGIN IMMEDIATE")
        try:
            names = {row[1] for row in
                     conn.execute("PRAGMA table_info(usage_deltas)")}
            added = "cache_write_tokens" not in names
            if added:
                conn.execute(
                    "ALTER TABLE usage_deltas ADD COLUMN cache_write_tokens "
                    "INTEGER NOT NULL DEFAULT 0 CHECK (cache_write_tokens >= 0)")
            conn.commit()
            return added
        except BaseException:
            conn.rollback()
            raise

    @staticmethod
    def _enable_usage_wal(conn: sqlite3.Connection) -> None:
        deadline = time.monotonic() + 30.0
        while True:
            try:
                mode = conn.execute(
                    "PRAGMA journal_mode = WAL").fetchone()[0]
                if str(mode).lower() == "wal":
                    return
                raise WorkspaceError(
                    f"usage ledger refused WAL journal mode: {mode!r}")
            except sqlite3.OperationalError as exc:
                code = getattr(exc, "sqlite_errorcode", None)
                if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) \
                        or time.monotonic() >= deadline:
                    raise
                time.sleep(0.05)

    def _insert_usage_delta(
        self, conn: sqlite3.Connection, *, run_ref: str, account_id: str,
        workspace_id: str | None, agent_id: str, source: str, usage: dict,
        recorded_at: str, runs: int,
    ) -> bool:
        ledger = tuple(usage.get(field_name, 0)
                       for field_name in self._LEDGER_FIELDS)
        values = (
            self._LEDGER_SCHEMA, run_ref, account_id, workspace_id, agent_id,
            source, recorded_at, recorded_at[:10], *ledger, runs,
        )
        inserted = conn.execute(
            "INSERT INTO usage_deltas "
            "(schema, run_ref, account_id, workspace_id, agent_id, source, "
            "recorded_at, day_utc, " + ", ".join(self._LEDGER_FIELDS) +
            ", runs) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(run_ref) DO NOTHING", values
        ).rowcount
        if inserted:
            return True
        row = conn.execute(
            "SELECT schema, account_id, workspace_id, agent_id, source, " +
            ", ".join(self._LEDGER_FIELDS) + ", runs "
            "FROM usage_deltas WHERE run_ref = ?", (run_ref,)).fetchone()
        prior = row[1:]
        expected = (account_id, workspace_id, agent_id, source, *ledger, runs)
        if row[0] < self._LEDGER_SCHEMA:
            # written before the column: the run's write count was never stored,
            # so it cannot differ; every other field is still compared
            drop = 4 + len(self._USAGE_FIELDS)
            prior, expected = (prior[:drop] + prior[drop + 1:],
                               expected[:drop] + expected[drop + 1:])
        if prior != expected:
            raise WorkspaceError(
                f"usage run_ref {run_ref!r} already has different content")
        return False

    @classmethod
    def _usage_sum(cls, row) -> tuple[dict, int]:
        values = row or (None,) * (len(cls._LEDGER_FIELDS) + 1)
        usage = {
            "cost_usd": float(values[0] or 0),
            **{field_name: int(values[index] or 0)
               for index, field_name in enumerate(cls._LEDGER_FIELDS[1:], 1)},
        }
        return usage, int(values[len(cls._LEDGER_FIELDS)] or 0)

    def write_sandbox_report(self, ws_id: str, name: str, version: int,
                             report: dict) -> str:
        """Engine-typed: persist a scaffolded tool's sandbox-test transcript
        (SCAFFOLD-SAFETY §4 "transcript attached" — hardening 2026-07-11). One
        report per (tool, version); the latest run overwrites (versions are
        immutable, but a re-run of the same version's tests is legitimate).
        Engine-owned, under the tool's version dir; readable by the approval
        card, never a public write path."""
        with self.writer(ws_id):
            d = self._find(ws_id) / "tools" / name / f"v{version}"
            d.mkdir(parents=True, exist_ok=True)
            _atomic_write(d / "sandbox-report.json",
                          json.dumps({**report, "at": _now()}, indent=2))
        return f"tools/{name}/v{version}/sandbox-report.json"

    def sandbox_report(self, ws_id: str, name: str, version: int) -> dict | None:
        p = (self._find(ws_id) / "tools" / name / f"v{version}"
             / "sandbox-report.json")
        if not p.is_file():
            return None
        report = json.loads(p.read_text(encoding="utf-8"))
        if report.get('ok') is True and any((event.get('payload') or {}).get('op_id') is not None
                and (event.get('payload') or {}).get('tool') == name
                and (event.get('payload') or {}).get('version') == version for event in self._events(ws_id)):
            from brain.ext.scaffold import _sandbox_tests_passed_for
            if not _sandbox_tests_passed_for(self,ws_id,name,version):
                return None
        return report

    def write_tool_registry(self, ws_id: str, registry: dict) -> None:
        """Typed engine write for the tool registry (review M4): rollback
        integrity checks it, so it is machine truth, never a public file."""
        with self.writer(ws_id):
            p = self._find(ws_id) / "tools" / "registry.json"
            p.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(p, json.dumps(registry, indent=2))
        self._emit(ws_id, "tool_registry_changed", {"tools": list(registry)})

    # ------------------------------------------------------------------ #
    # resources (intake pipeline — TOOLS authority, VAULT §8 caps)
    # ------------------------------------------------------------------ #
    def write_resource(self, ws_id: str, rel: str, data: str) -> None:
        """Typed TOOLS-pipeline write for ``resources/`` — intake evidence
        (crawled pages, the KB chunk store, the knowledge manifest).

        This is the "uploads exempt" path the 2 MiB narrative cap anticipates
        (§2.1 comment): it bypasses that cap and enforces the VAULT §8.3
        per-file cap instead. Restricted to ``resources/`` — an engine/brain
        path is refused, so this never becomes a machine-truth bypass."""
        p = self._resolve(ws_id, rel)
        rel = os.path.normcase(p.relative_to(self._find(ws_id).resolve()).as_posix()).replace("\\", "/")
        if not (rel == "resources" or rel.startswith("resources/")):
            raise WorkspaceError(
                f"write_resource is for resources/ only — {rel!r} is "
                f"{_authority_for(rel)}-owned")
        if len(data.encode("utf-8")) > ingest_limits.INGEST_MAX_FILE_BYTES:
            raise WorkspaceError(
                f"{rel!r} exceeds the {ingest_limits.INGEST_MAX_FILE_BYTES}-byte "
                "per-file cap (VAULT §8.3)")
        with self.writer(ws_id):
            p.parent.mkdir(parents=True, exist_ok=True)
            _atomic_write(p, data)
            self._emit(ws_id, "file_changed",
                       {"path": rel, "authority": "tools"})

    def _confirmations(self, ws_id: str) -> dict:
        p = self._find(ws_id) / "confirmations.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}

    def _remember(self, ws_id: str, request_id: str, result: dict) -> None:
        ledger = self._confirmations(ws_id)
        ledger[request_id] = result
        _atomic_write(self._find(ws_id) / "confirmations.json",
                      json.dumps(ledger, indent=2))

    def set_dirty(self, ws_id: str, flags: list[str]) -> None:
        with self.writer(ws_id):
            status = self.status(ws_id)
            for f in flags:
                status["dirty"][f] = True
            self._write_status(ws_id, status)
        self._emit(ws_id, "dirty_cascade", {"flags": flags})

    def brain_transcript_path(self, ws_id: str) -> str:
        """Where the brain's flight recorder persists (BRAIN-SPEC §3.7:
        auditable like any agent; EVAL-CONTRACT §8: sessions recorded for
        scoring). Inside the workspace tree so it dies with the workspace
        (§6 erasure unit); under transcripts/ which is ENGINE-owned in the
        authority map — no brain/tools write can falsify the record. The
        kernel's JsonlTranscriptStore is the writer (engine machinery, same
        class as events.jsonl)."""
        return str(self._find(ws_id) / "transcripts" / "brain.jsonl")

    def set_agent_name(self, ws_id: str, *, name: str, principal: dict[str, str]) -> str:
        """05.24 person-owned label only; the existing writer preserves authority.

        Host verifies current USER/ownership before entry; repeat that durable
        binding check under the same status writer used by build profile choice.
        """
        if (not isinstance(name, str) or not name.strip() or len(name) > MAX_AGENT_NAME_CHARS
                or any(ord(char) < 32 for char in name)):
            raise WorkspaceError('invalid agent name')
        try:
            name.encode('utf-8')
        except UnicodeEncodeError:
            raise WorkspaceError('invalid agent name') from None
        with self.writer(ws_id):
            status = self.status(ws_id)
            if status.get('principal') != principal:
                raise WorkspaceError('agent name owner differs')
            status['agent_name'] = name.strip()
            self._write_status(ws_id, status)
            return status['agent_name']

    def build_profile(self, ws_id: str) -> dict:
        """05.18 / person-owned candidate metadata, never a grant.

        An absent record means ASSIST revision zero, without creating a file.
        The digest binds workspace, exact actor and revision for build approval.
        """
        status = self.status(ws_id)
        record = status.get("build_profile", {"profile": "assist", "revision": 0, "actor": None})
        if (not isinstance(record, dict) or set(record) != {"profile", "revision", "actor"}
                or record["profile"] not in ("assist", "act")
                or type(record["revision"]) is not int or record["revision"] < 0
                or (record["revision"] == 0 and record != {"profile": "assist", "revision": 0, "actor": None})
                or (record["revision"] > 0 and (not isinstance(record["actor"], dict)
                    or record["actor"] != status.get("principal")))):
            raise WorkspaceError("unreadable build profile record")
        payload = {"workspace_id": ws_id, **record}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {**record, "content_hash": "sha256:" + digest}

    def set_build_profile(self, ws_id: str, *, expected_revision: int,
                          profile: str, principal: dict[str, str]) -> dict:
        """Host-only CAS; caller checks current USER authority and deployment.

        Reuses the status writer/atomic replacement. No live binding, policy,
        session grant or approval is changed by this candidate choice.
        """
        if (type(expected_revision) is not int or expected_revision < 0
                or not isinstance(profile, str) or profile not in ("assist", "act")
                or not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or not all(isinstance(value, str) and value for value in principal.values())):
            raise WorkspaceError("invalid build profile choice")
        with self.writer(ws_id):
            status = self.status(ws_id)
            if status.get("principal") != principal:
                raise WorkspaceError("build profile owner differs")
            current = self.build_profile(ws_id)
            if current["revision"] != expected_revision:
                raise WorkspaceError("build profile revision changed")
            status["build_profile"] = {"profile": profile, "revision": expected_revision + 1,
                                       "actor": dict(principal)}
            self._write_status(ws_id, status)
            return self.build_profile(ws_id)

    def build_audience(self, ws_id: str) -> dict:
        """The designed agent's audience is the OWNER's build-time choice, recorded like the build profile.

        Absent means `customer` revision zero. `internal` exists only after a person chose it; no BuildSpec key,
        draft or tool can set it. The digest binds workspace, exact actor and revision for the build approval."""
        status = self.status(ws_id)
        record = status.get("build_audience", {"audience": "customer", "revision": 0, "actor": None})
        if (not isinstance(record, dict) or set(record) != {"audience", "revision", "actor"}
                or record["audience"] not in ("customer", "internal")
                or type(record["revision"]) is not int or record["revision"] < 0
                or (record["revision"] == 0 and record != {"audience": "customer", "revision": 0, "actor": None})
                or (record["revision"] > 0 and (not isinstance(record["actor"], dict)
                    or record["actor"] != status.get("principal")))):
            raise WorkspaceError("unreadable build audience record")
        payload = {"workspace_id": ws_id, **record}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {**record, "content_hash": "sha256:" + digest}

    def set_build_audience(self, ws_id: str, *, expected_revision: int,
                           audience: str, principal: dict[str, str]) -> dict:
        """Host-only CAS; the caller has established the current human owner. Changes no live binding or approval."""
        if (type(expected_revision) is not int or expected_revision < 0
                or not isinstance(audience, str) or audience not in ("customer", "internal")
                or not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or not all(isinstance(value, str) and value for value in principal.values())):
            raise WorkspaceError("invalid build audience choice")
        with self.writer(ws_id):
            status = self.status(ws_id)
            if status.get("principal") != principal:
                raise WorkspaceError("build audience owner differs")
            if self.build_audience(ws_id)["revision"] != expected_revision:
                raise WorkspaceError("build audience revision changed")
            status["build_audience"] = {"audience": audience, "revision": expected_revision + 1, "actor": dict(principal)}
            self._write_status(ws_id, status)
            return self.build_audience(ws_id)

    def build_autopilot(self, ws_id: str) -> dict:
        """RF-21 (owner 2026-11-13, amends ): whether the next build card authorizes the autopilot window (the designer
        fixes the agent's instructions and retests by itself, up to the improvement loop's rounds, within the card's testing
        cap). The owner's choice, recorded like the audience: absent means `off` revision zero (offered, not automatic: a
        build stops at its test report and the person asks for fixes, or turns this on on the build card); only a person
        turns it on. The digest binds workspace, exact actor and revision for the build approval."""
        status = self.status(ws_id)
        record = status.get("build_autopilot", {"autopilot": "off", "revision": 0, "actor": None})
        if (not isinstance(record, dict) or set(record) != {"autopilot", "revision", "actor"}
                or record["autopilot"] not in ("on", "off")
                or type(record["revision"]) is not int or record["revision"] < 0
                or (record["revision"] == 0 and record != {"autopilot": "off", "revision": 0, "actor": None})
                or (record["revision"] > 0 and (not isinstance(record["actor"], dict)
                    or record["actor"] != status.get("principal")))):
            raise WorkspaceError("unreadable build autopilot record")
        payload = {"workspace_id": ws_id, **record}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {**record, "content_hash": "sha256:" + digest}

    def set_build_autopilot(self, ws_id: str, *, expected_revision: int,
                            autopilot: str, principal: dict[str, str]) -> dict:
        """Host-only CAS; the caller has established the current human owner. Changes no live binding or approval: a build
        card already approved keeps the window it bound."""
        if (type(expected_revision) is not int or expected_revision < 0
                or not isinstance(autopilot, str) or autopilot not in ("on", "off")
                or not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or not all(isinstance(value, str) and value for value in principal.values())):
            raise WorkspaceError("invalid build autopilot choice")
        with self.writer(ws_id):
            status = self.status(ws_id)
            if status.get("principal") != principal:
                raise WorkspaceError("build autopilot owner differs")
            if self.build_autopilot(ws_id)["revision"] != expected_revision:
                raise WorkspaceError("build autopilot revision changed")
            status["build_autopilot"] = {"autopilot": autopilot, "revision": expected_revision + 1,
                                         "actor": dict(principal)}
            self._write_status(ws_id, status)
            return self.build_autopilot(ws_id)

    # The client's conversation tags, the person's own setting (agentogami/hosts/conversation_tags.py makes the list; this
    # store keeps it). Each entry exactly {id, label, meaning, removed}; ids are unique and well-formed.
    _TAG_ID = re.compile(r"^[a-z][a-z0-9_]{0,31}$")

    @classmethod
    def _tag_entries_ok(cls, tags: object) -> bool:
        if not isinstance(tags, list):
            return False
        ids = set()
        for tag in tags:
            if (not isinstance(tag, dict) or set(tag) != {"id", "label", "meaning", "removed"}
                    or not isinstance(tag["id"], str) or not cls._TAG_ID.fullmatch(tag["id"]) or tag["id"] in ids
                    or not isinstance(tag["label"], str) or not tag["label"] or not isinstance(tag["meaning"], str)
                    or "\n" in tag["label"] + tag["meaning"] or type(tag["removed"]) is not bool):
                return False
            ids.add(tag["id"])
        return True

    def conversation_tags(self, ws_id: str) -> dict:
        """The agent's conversation tags as the person wrote them in Settings, removed ones included (marked), with the
        revision and the exact actor; absent means none, revision zero, without creating a file. The build compiles the live ones
        into the agent; no BuildSpec key, draft, tool or model sets them."""
        status = self.status(ws_id)
        record = status.get("conversation_tags", {"tags": [], "revision": 0, "actor": None})
        if (not isinstance(record, dict) or set(record) != {"tags", "revision", "actor"}
                or not self._tag_entries_ok(record["tags"])
                or type(record["revision"]) is not int or record["revision"] < 0
                or (record["revision"] == 0 and record != {"tags": [], "revision": 0, "actor": None})
                or (record["revision"] > 0 and (not isinstance(record["actor"], dict)
                    or record["actor"] != status.get("principal")))):
            raise WorkspaceError("unreadable conversation tags record")
        payload = {"workspace_id": ws_id, **record}
        digest = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()
        return {**record, "content_hash": "sha256:" + digest}

    def set_conversation_tags(self, ws_id: str, *, expected_revision: int, tags: list, principal: dict[str, str]) -> dict:
        """Host-only CAS; the caller has established the current human owner and made `tags` (hosts/conversation_tags.merged).
        Changes no live binding or approval: the tags reach the agent with its next build."""
        if (type(expected_revision) is not int or expected_revision < 0 or not self._tag_entries_ok(tags)
                or not isinstance(principal, dict)
                or set(principal) != {"client_id", "tenant_id", "subject_id"}
                or not all(isinstance(value, str) and value for value in principal.values())):
            raise WorkspaceError("invalid conversation tags")
        with self.writer(ws_id):
            status = self.status(ws_id)
            if status.get("principal") != principal:
                raise WorkspaceError("conversation tags owner differs")
            if self.conversation_tags(ws_id)["revision"] != expected_revision:
                raise WorkspaceError("conversation tags revision changed")
            status["conversation_tags"] = {"tags": [dict(tag) for tag in tags], "revision": expected_revision + 1,
                                           "actor": dict(principal)}
            self._write_status(ws_id, status)
            return self.conversation_tags(ws_id)

    def commit_agent_binding(
        self, ws_id: str, *, expected_version: int | None,
        expected_agent_id: str | None, version: int, agent_id: str,
        reason: str, spec_hash: str | None = None,
        built: dict | None = None, key: str | None = None,
        spec_ref=None, _kernel_manifest: dict | None = None,
    ) -> dict:
        """Atomically replace the authoritative workspace agent binding.

        ``status.json`` carries current+agent as one atomic replacement, so
        no failure can persist half of the pair. The small ``current``
        projection is written first under the same store lock and restored
        byte-for-byte if the authoritative status replacement fails.
        Immutable spec/diff artifacts are intentionally never deleted by
        compensation.
        """

        if reason not in ("build", "rollback"):
            raise ValueError("agent binding reason must be build or rollback")
        if spec_hash is not None and built is None:
            raise ValueError("built outcome is required with spec_hash")
        if spec_ref is not None:
            from agentogami.api import SpecRef
            spec_ref = SpecRef.model_validate(spec_ref).model_dump(mode="json")
            if (_kernel_manifest is None or _kernel_manifest.get("spec_ref") != spec_ref
                    or _kernel_manifest.get("source_hash") != spec_hash):
                raise WorkspaceError("kernel binding requires its exact build manifest")
        with self.writer(ws_id):
            status = self.status(ws_id)
            if key is not None and key in status.get("build_keys", {}):
                return {"receipt": status["build_keys"][key], "replayed": True}
            if status.get("spec_current") != expected_version \
                    or status.get("client_agent_id") != expected_agent_id:
                raise WorkspaceError(
                    "workspace agent binding changed while the replacement "
                    "was being prepared; retry against the current design")
            if spec_ref is not None:
                if status.get("principal", {}).get("client_id") != spec_ref["client_id"]:
                    raise WorkspaceError("kernel spec belongs to another client")
                encoded = json.dumps(_kernel_manifest, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
                digest = hashlib.sha256(encoded.encode()).hexdigest()
                # Full content is checked below; a short, collision-refusing
                # filename and durable temporary name fit Windows workspaces.
                manifest_path = self._find(ws_id) / "design" / "spec-provenance" / f"k-{digest[:16]}.json"
                manifest_path.parent.mkdir(parents=True, exist_ok=True)
                if manifest_path.exists():
                    if manifest_path.read_text(encoding="utf-8") != encoded:
                        raise WorkspaceError("immutable kernel build manifest changed")
                else:
                    _atomic_write(manifest_path, encoded, durable=True)
            current_path = (
                self._find(ws_id) / "design" / "spec" / "current")
            prior_pointer = (current_path.read_text(encoding="utf-8")
                             if current_path.is_file() else None)
            prior_dirty_eval = status.get("dirty", {}).get("eval")
            prior_built = status.get("built_specs", {}).get(spec_hash) \
                if spec_hash is not None else None
            had_prior_built = bool(
                spec_hash is not None
                and spec_hash in status.get("built_specs", {}))
            _atomic_write(
                current_path,
                json.dumps({"version": version, "reason": reason}))
            status["spec_current"] = version
            status["client_agent_id"] = agent_id
            if spec_ref is None:
                status.pop("spec_ref", None)
                status.pop("spec_manifest", None)
            else:
                status["spec_ref"] = spec_ref
                # Review HIGH-2: the binding names its own immutable build manifest, so the same spec_ref built again
                # with another manifest (a changed purpose, cap or sources) is never ambiguous.
                status["spec_manifest"] = "sha256:" + digest
            if reason == "rollback":
                status.setdefault("dirty", {})["eval"] = True
            if spec_hash is not None:
                status.setdefault("built_specs", {})[spec_hash] = built
            receipt = {"version": version, "agent_id": agent_id, "spec_hash": spec_hash}
            if spec_ref is not None:
                receipt["spec_ref"] = spec_ref
                receipt["manifest_sha256"] = "sha256:" + digest
            if key is not None:
                status.setdefault("build_keys", {})[key] = receipt
            try:
                self._write_status(ws_id, status)
            except BaseException:
                # Replacement may have landed before its acknowledgement was
                # lost. Restore the projection ONLY if the authoritative read
                # proves the old binding remains; unreadable is not absence.
                try:
                    durable = self.status(ws_id)
                except Exception:
                    durable = None
                if durable is not None and (
                        durable.get("spec_current"), durable.get("client_agent_id")) == (
                        expected_version, expected_agent_id):
                    if prior_pointer is None:
                        try:
                            current_path.unlink()
                        except FileNotFoundError:
                            pass
                    else:
                        _atomic_write(current_path, prior_pointer)
                raise
            committed = {
                "receipt": receipt, "replayed": False,
                "old_version": expected_version,
                "old_agent_id": expected_agent_id,
                "new_version": version,
                "new_agent_id": agent_id,
                "reason": reason,
                "prior_pointer": prior_pointer,
                "prior_dirty_eval": prior_dirty_eval,
                "spec_hash": spec_hash,
                "had_prior_built": had_prior_built,
                "prior_built": prior_built,
            }
        # The binding is durable: tell the open workspace views (the blueprint re-reads on these two events). A kernel
        # build (hosts/buildspec_destination) and a rollback reach the binding only here, so this is their one announcement;
        # same events and payloads as the legacy set_client_agent / set_current. A replay returned above emits nothing.
        self._emit(ws_id, "spec_current_changed", {"version": version, "reason": reason})
        if reason == "build":
            self._emit(ws_id, "agent_built", {"agent_id": agent_id})
        return committed

    def set_client_agent(self, ws_id: str, agent_id: str) -> None:
        """Engine-typed: link the built client agent to the workspace."""
        with self.writer(ws_id):
            status = self.status(ws_id)
            status["client_agent_id"] = agent_id
            self._write_status(ws_id, status)
        self._emit(ws_id, "agent_built", {"agent_id": agent_id})

    def set_stage(self, ws_id: str, stage: str) -> None:
        if stage not in _STAGES:
            raise WorkspaceError(f"unknown stage {stage!r}; one of {_STAGES}")
        with self.writer(ws_id):
            status = self.status(ws_id)
            status["stage"] = stage
            self._write_status(ws_id, status)
        self._emit(ws_id, "status_changed", {"stage": stage})

    # ------------------------------------------------------------------ #
    # spec versions (§6 — engine authority, typed)
    # ------------------------------------------------------------------ #
    def write_spec_version(self, ws_id: str, resolved: dict, *, spec_hash: str | None = None) -> int:
        """Engine-typed write of ``design/spec/v{n}.json`` (the confirmed
        content, byte-for-byte what every reader saw before) plus its engine
        stamp ``design/spec-provenance/v{n}.json`` — engine version and
        commit, the resolved defaults, and the research the design cites
        checked against the active pack and the recorded corrections
        (RESEARCH-BRIDGE G5; FIRST-SLICE step 3/5). The stamp is a sibling
        file like ``spec-diffs/`` so the ``resolved`` wires (public GET, admin
        detail) and the confirmation hash are unchanged. A design that cites
        research is REFUSED (nothing written) while the corrections history
        cannot be read; one that cites none is still written and its stamp
        says what could not be read."""
        from brain.ext import research as _research     # platform plumbing
        try:
            provenance = _research.spec_provenance(
                resolved, platform_dir=self.root / ".platform")
        except _research.ResearchError as exc:
            raise WorkspaceError(f"spec version refused: {exc}") from None
        with self.writer(ws_id):
            spec_dir = self._find(ws_id) / "design" / "spec"
            if spec_hash is not None:
                for saved in sorted(spec_dir.glob("v*.json")):
                    version = int(saved.stem[1:])
                    # Pre-bridge versions have no stamp. Inspect the entry itself
                    # so broken links/junctions remain corrupt evidence rather
                    # than apparent legacy absence; other I/O errors still refuse.
                    # Ported from hermes-agent@0a374d167 tools/spill_safety.py:open_exclusive (with changes).
                    try:
                        os.lstat(spec_dir.parent / "spec-provenance" / f"v{version}.json")
                    except FileNotFoundError:
                        continue
                    stamp = self.spec_provenance(ws_id, version)
                    if stamp.get("proposal_hash") == spec_hash:
                        if self.spec_version(ws_id, version) != resolved:
                            raise WorkspaceError("same proposal has different resolved content")
                        return version
            n = 1 + max((int(p.stem[1:]) for p in spec_dir.glob("v*.json")),
                        default=0)
            target = spec_dir / f"v{n}.json"
            # stamp first: a version never exists without its provenance
            prov_dir = spec_dir.parent / "spec-provenance"
            prov_dir.mkdir(parents=True, exist_ok=True)
            _atomic_write(prov_dir / f"v{n}.json",
                          json.dumps({"version": n, **provenance,
                                      **({"proposal_hash": spec_hash} if spec_hash is not None else {})}, indent=2))
            _atomic_write(target, json.dumps(resolved, indent=2))
        self._emit(ws_id, "spec_version_created", {"version": n})
        return n

    def spec_provenance(self, ws_id: str, n: int) -> dict:
        """The engine stamp written beside spec ``v{n}`` (RESEARCH-BRIDGE G5):
        ``engine`` {version, commit}, ``resolved_defaults``, ``research``
        {snapshot_id, recommendations, active_snapshot_id, stale,
        corrections_known, corrected[, status]}. Versions saved before the
        bridge have none — a WorkspaceError, not a guess."""
        p = (self._find(ws_id) / "design" / "spec-provenance" / f"v{n}.json")
        if not p.is_file():
            raise WorkspaceError(f"no provenance for spec v{n} (saved before the "
                                 "research bridge, or no such version)")
        return json.loads(p.read_text(encoding="utf-8"))

    def spec_version(self, ws_id: str, n: int) -> dict:
        p = self._find(ws_id) / "design" / "spec" / f"v{n}.json"
        if not p.is_file():
            raise WorkspaceError(f"no spec v{n}")
        return json.loads(p.read_text(encoding="utf-8"))

    def write_spec_diff(self, ws_id: str, from_v: int, to_v: int,
                        diff: dict) -> str:
        """Engine-typed write of the §6.4 diff artifact
        (``design/spec-diffs/v{N}-v{M}.json``): added/removed cards + changed
        dials + evidence refs — the artifact behind the re-resolve/rollback UX
        (Part 5 §5.1.5). Engine authority (like spec versions)."""
        rid = f"v{from_v}-v{to_v}"
        with self.writer(ws_id):
            d = self._find(ws_id) / "design" / "spec-diffs"
            d.mkdir(parents=True, exist_ok=True)
            target = d / f"{rid}.json"
            value = {"from": from_v, "to": to_v, **diff}
            if target.exists():
                prior = json.loads(target.read_text(encoding="utf-8"))
                # A later approval can reuse an already prepared version. Its
                # first diff remains immutable, including the first evidence.
                if {k: v for k, v in prior.items() if k != "evidence"} != {
                        k: v for k, v in value.items() if k != "evidence"}:
                    raise WorkspaceError("immutable spec diff has different content")
                return rid
            _atomic_write(target, json.dumps(value, indent=2))
        self._emit(ws_id, "spec_diff_created", {"from": from_v, "to": to_v})
        return rid

    def spec_diff(self, ws_id: str, from_v: int, to_v: int) -> dict:
        p = (self._find(ws_id) / "design" / "spec-diffs"
             / f"v{from_v}-v{to_v}.json")
        if not p.is_file():
            raise WorkspaceError(f"no spec diff v{from_v}-v{to_v}")
        return json.loads(p.read_text(encoding="utf-8"))

    def list_spec_diffs(self, ws_id: str) -> list[str]:
        d = self._find(ws_id) / "design" / "spec-diffs"
        if not d.is_dir():
            return []
        return sorted(p.stem for p in d.glob("v*-v*.json"))

    def current_spec(self, ws_id: str) -> dict | None:
        status = self.status(ws_id)
        n = status.get("spec_current")
        return None if n is None else self.spec_version(ws_id, n)

    def set_current(self, ws_id: str, n: int, *, reason: str) -> None:
        """Forward on build, backward on rollback (pointer flip + event)."""
        spec = self.spec_version(ws_id, n)          # must exist
        if reason == "rollback":
            registry = self._tool_registry(ws_id)
            for tool in spec.get("registered_tools", []):
                rec = registry.get(tool["name"])
                if rec is None or rec.get("revoked") or \
                        rec.get("version") != tool.get("version"):
                    raise WorkspaceError(
                        f"rollback refused: spec v{n} references tool "
                        f"{tool['name']!r} v{tool.get('version')} which is no "
                        "longer registered — re-approve it or roll forward")
        with self.writer(ws_id):
            status = self.status(ws_id)
            status["spec_current"] = n
            if reason == "rollback":
                status["dirty"]["eval"] = True      # §6.3: golden set re-runs
            self._write_status(ws_id, status)
            _atomic_write(self._find(ws_id) / "design" / "spec" / "current",
                          json.dumps({"version": n, "reason": reason}))
        self._emit(ws_id, "spec_current_changed", {"version": n,
                                                   "reason": reason})

    # ------------------------------------------------------------------ #
    # internals
    # ------------------------------------------------------------------ #
    @staticmethod
    def _validate_archive_agent_id(name: str, value: object) -> None:
        if (not isinstance(value, str) or not value or len(value) > 128
                or any(ord(ch) < 32 for ch in value)):
            raise WorkspaceError(
                f"{name} must be a non-empty printable string of at most "
                "128 characters")

    @staticmethod
    def _validate_archive_version(name: str, value: object) -> None:
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise WorkspaceError(f"{name} must be a positive integer")

    @staticmethod
    def _validate_archive_token(token: object) -> None:
        if not isinstance(token, str) or re.fullmatch(
                r"[0-9a-f]{32}", token) is None:
            raise WorkspaceError("invalid agent archive staging token")

    @staticmethod
    def _archive_ref(agent_id: str) -> str:
        return "a_" + hashlib.sha256(agent_id.encode("utf-8")).hexdigest()

    def _trusted_archive_workspace(self, ws_id: str) -> tuple[Path, dict]:
        if not isinstance(ws_id, str) or not _WORKSPACE_ID_RE.fullmatch(ws_id):
            raise KeyError(ws_id)
        candidates = list(self.root.glob(f"*/{ws_id}"))
        if not candidates:
            raise KeyError(ws_id)
        if len(candidates) != 1:
            raise WorkspaceError("ambiguous workspace archive location")
        workspace_dir = candidates[0]
        account_dir = workspace_dir.parent
        if (account_dir.is_symlink() or workspace_dir.is_symlink()
                or not account_dir.is_dir() or not workspace_dir.is_dir()
                or not _PATH_PART_RE.fullmatch(account_dir.name)
                or account_dir.name.startswith(".")):
            raise WorkspaceError("workspace archive location is not trusted")
        status = self._status_projection(workspace_dir)
        return workspace_dir, status

    @staticmethod
    def _agent_archive_root(
        workspace_dir: Path, *, create: bool,
    ) -> Path:
        transcripts = workspace_dir / "transcripts"
        archive_root = transcripts / "archives"
        for path, label in ((transcripts, "transcript"),
                            (archive_root, "archive")):
            if path.is_symlink():
                raise WorkspaceError(
                    f"agent {label} directory is not trusted")
            if path.exists() and not path.is_dir():
                raise WorkspaceError(
                    f"agent {label} path must be a directory")
            if create and not path.exists():
                path.mkdir()
        workspace_resolved = workspace_dir.resolve()
        root_resolved = archive_root.resolve()
        if workspace_resolved not in root_resolved.parents:
            raise WorkspaceError("agent archive path escapes the workspace")
        return archive_root

    @staticmethod
    def _require_safe_archive_entry(root: Path, entry: Path) -> None:
        if (entry.parent != root or entry.is_symlink()
                or not entry.is_dir()):
            raise WorkspaceError("agent archive entry is not trusted")
        if entry.resolve().parent != root.resolve():
            raise WorkspaceError("agent archive entry escapes its workspace")

    def _validate_archive_metadata(
        self, metadata: object, *, workspace_dir: Path,
        expected_ref: str | None,
    ) -> dict:
        if not isinstance(metadata, dict) \
                or set(metadata) != _AGENT_ARCHIVE_KEYS:
            raise WorkspaceError("malformed agent archive metadata")
        out = dict(metadata)
        if out.get("schema") != 1:
            raise WorkspaceError("unsupported agent archive schema")
        self._validate_archive_agent_id("agent_id", out.get("agent_id"))
        self._validate_archive_agent_id(
            "successor_agent_id", out.get("successor_agent_id"))
        if out["agent_id"] == out["successor_agent_id"]:
            raise WorkspaceError("archive successor must be a new agent")
        self._validate_archive_version(
            "spec_version", out.get("spec_version"))
        self._validate_archive_version(
            "successor_spec_version", out.get("successor_spec_version"))
        archive_ref = self._archive_ref(out["agent_id"])
        if (out.get("archive_ref") != archive_ref
                or expected_ref is not None and archive_ref != expected_ref):
            raise WorkspaceError("agent archive hash key does not match identity")
        commit_token = out.get("commit_token")
        self._validate_archive_token(commit_token)
        status = self._status_projection(workspace_dir)
        if (out.get("workspace_id") != workspace_dir.name
                or out.get("account_id") != workspace_dir.parent.name
                or out.get("account_id") != status.get("user_id")):
            raise WorkspaceError("agent archive owner binding is invalid")
        retired_at = out.get("retired_at")
        try:
            if not isinstance(retired_at, str):
                raise ValueError
            parsed = time.strptime(retired_at, "%Y-%m-%dT%H:%M:%SZ")
            if time.strftime("%Y-%m-%dT%H:%M:%SZ", parsed) != retired_at:
                raise ValueError
        except ValueError as exc:
            raise WorkspaceError(
                "agent archive retired_at must be canonical UTC") from exc
        reason = out.get("reason")
        if (not isinstance(reason, str) or not reason or len(reason) > 512
                or any(ord(ch) < 32 for ch in reason)):
            raise WorkspaceError("agent archive reason is malformed")
        resolved = out.get("resolved")
        if not isinstance(resolved, dict):
            raise WorkspaceError("archived resolved BuildSpec is malformed")
        _canonical_json(resolved)
        if self.spec_version(
                workspace_dir.name, out["spec_version"]) != resolved:
            raise WorkspaceError(
                "archived BuildSpec differs from its immutable spec version")
        out["usage"] = self._normalize_usage(out.get("usage"))
        if not isinstance(out.get("usage_durable"), bool):
            raise WorkspaceError("archive usage_durable is malformed")
        transcript_sha = out.get("transcript_sha256")
        if not isinstance(transcript_sha, str) or re.fullmatch(
                r"sha256:[0-9a-f]{64}", transcript_sha) is None:
            raise WorkspaceError("agent archive transcript hash is malformed")
        message_count = out.get("transcript_messages")
        if (isinstance(message_count, bool)
                or not isinstance(message_count, int)
                or message_count < 0):
            raise WorkspaceError("agent archive transcript count is malformed")
        return out

    @classmethod
    def _validate_archive_transcript(
        cls, document: object, *, expected_agent_id: str,
    ) -> dict:
        if (not isinstance(document, dict)
                or set(document) != {"schema", "agent_id", "messages"}
                or document.get("schema") != 1
                or document.get("agent_id") != expected_agent_id
                or not isinstance(document.get("messages"), list)):
            raise WorkspaceError("malformed agent archive transcript")
        cls._validate_archive_agent_id(
            "transcript agent_id", document["agent_id"])
        for message in document["messages"]:
            if (not isinstance(message, dict)
                    or set(message) != {"role", "parts"}):
                raise WorkspaceError("malformed archived transcript message")
            role = message.get("role")
            if (not isinstance(role, str) or not role or len(role) > 32
                    or any(ord(ch) < 32 for ch in role)
                    or not isinstance(message.get("parts"), list)):
                raise WorkspaceError("malformed archived transcript message")
            for part in message["parts"]:
                if not isinstance(part, dict) or not isinstance(
                        part.get("kind"), str) or not part["kind"]:
                    raise WorkspaceError("malformed archived transcript part")
                if any(not isinstance(key, str) for key in part):
                    raise WorkspaceError(
                        "archived transcript part keys must be strings")
        # Round-trip through strict canonical JSON to reject non-JSON values,
        # NaN/infinity, and excessive nesting before anything is persisted.
        return json.loads(_canonical_json(document))

    def _read_archive_metadata_dir(
        self, workspace_dir: Path, archive_dir: Path, *,
        expected_ref: str | None = None,
    ) -> dict:
        archive_root = self._agent_archive_root(
            workspace_dir, create=False)
        self._require_safe_archive_entry(archive_root, archive_dir)
        if {item.name for item in archive_dir.iterdir()} != {
                "metadata.json", "transcript.json"}:
            raise WorkspaceError("agent archive package has unexpected files")
        metadata_path = archive_dir / "metadata.json"
        if (metadata_path.is_symlink() or not metadata_path.is_file()
                or metadata_path.resolve().parent != archive_dir.resolve()):
            raise WorkspaceError("agent archive metadata file is not trusted")
        if metadata_path.stat().st_size > _MAX_FILE:
            raise WorkspaceError("agent archive metadata exceeds 2 MiB")
        raw = metadata_path.read_bytes()
        metadata = json.loads(raw.decode("utf-8"))
        metadata = self._validate_archive_metadata(
            metadata, workspace_dir=workspace_dir,
            expected_ref=expected_ref)
        if _canonical_json(metadata).encode("utf-8") != raw:
            raise WorkspaceError("agent archive metadata is not canonical")
        return metadata

    def _read_archive_transcript_dir(
        self, archive_dir: Path, metadata: dict,
    ) -> dict:
        transcript_path = archive_dir / "transcript.json"
        if (transcript_path.is_symlink() or not transcript_path.is_file()
                or transcript_path.resolve().parent != archive_dir.resolve()):
            raise WorkspaceError("agent archive transcript file is not trusted")
        raw = transcript_path.read_bytes()
        actual = "sha256:" + hashlib.sha256(raw).hexdigest()
        if actual != metadata["transcript_sha256"]:
            raise WorkspaceError("agent archive transcript hash mismatch")
        document = json.loads(raw.decode("utf-8"))
        document = self._validate_archive_transcript(
            document, expected_agent_id=metadata["agent_id"])
        if _canonical_json(document).encode("utf-8") != raw:
            raise WorkspaceError("agent archive transcript is not canonical")
        if len(document["messages"]) != metadata["transcript_messages"]:
            raise WorkspaceError("agent archive transcript count mismatch")
        return document

    @staticmethod
    def _archive_successor_matches(status: dict, metadata: dict) -> bool:
        return (status.get("client_agent_id")
                == metadata["successor_agent_id"]
                and status.get("spec_current")
                == metadata["successor_spec_version"])

    @classmethod
    def _require_archive_successor(
        cls, status: dict, metadata: dict,
    ) -> None:
        if not cls._archive_successor_matches(status, metadata):
            raise WorkspaceError(
                "agent archive cannot commit until workspace status points "
                "to its intended successor")

    @staticmethod
    def _archive_descriptor(metadata: dict) -> dict:
        return {
            key: metadata[key]
            for key in (
                "schema", "archive_ref", "agent_id", "workspace_id",
                "account_id", "retired_at", "reason", "spec_version",
                "successor_agent_id", "successor_spec_version",
                "usage_durable", "transcript_messages",
            )
        }

    @staticmethod
    def _public_archive_metadata(metadata: dict) -> dict:
        return {
            key: value for key, value in metadata.items()
            if key != "commit_token"
        }

    def _dir(self, user_id: str, ws_id: str, *, create: bool = False) -> Path:
        d = self.root / user_id / ws_id
        if create:
            d.mkdir(parents=True)
        return d

    def _find(self, ws_id: str) -> Path:
        for p in self.root.glob(f"*/{ws_id}"):
            return p
        raise KeyError(ws_id)

    def _resolve(self, ws_id: str, rel: str) -> Path:
        parts = [p for p in rel.replace("\\", "/").split("/") if p]
        if not parts or any(not _PATH_PART_RE.match(p) for p in parts):
            raise WorkspaceError(
                f"bad path {rel!r}: components must match [A-Za-z0-9._-]{{1,64}}")
        # Windows strips trailing dots when creating missing components, even
        # when resolve() retained them. Refuse before authority can be chosen
        # from a spelling that will name a different path after mkdir/write.
        if os.name == "nt" and any(part.endswith(".") for part in parts):
            raise WorkspaceError("workspace paths cannot use Windows trailing-dot aliases")
        # Compare RESOLVED base to resolved target (review low): a relative or
        # symlinked root otherwise fails the containment check for every path.
        base = self._find(ws_id).resolve()
        target = (base / Path(*parts)).resolve()
        if base != target and base not in target.parents:
            raise WorkspaceError(f"path {rel!r} escapes the workspace")
        return target

    def _write_status(self, ws_id: str, status: dict) -> None:
        status["updated_at"] = _now()
        payload = json.dumps(status, indent=2)
        if len(payload.encode("utf-8")) > _MAX_STATUS_BYTES:
            raise WorkspaceError(
                "workspace status exceeds the 1 MiB machine-truth limit")
        _atomic_write(self._find(ws_id) / "status.json", payload)
        # review M6: crash-safe

    @staticmethod
    def _read_status_document(path: Path) -> dict:
        """Read one bounded status document without trusting its JSON first."""
        if path.stat().st_size > _MAX_STATUS_BYTES:
            raise WorkspaceError(
                "workspace status exceeds the 1 MiB machine-truth limit")
        # Re-check through a bounded read so growth between stat() and open()
        # cannot turn the preflight into a TOCTOU memory-allocation bypass.
        with path.open("rb") as stream:
            raw = stream.read(_MAX_STATUS_BYTES + 1)
        if len(raw) > _MAX_STATUS_BYTES:
            raise WorkspaceError(
                "workspace status exceeds the 1 MiB machine-truth limit")
        return json.loads(raw.decode("utf-8"))

    def _emit(self, ws_id: str, event: str, data: dict) -> None:
        self.hub.publish(f"ws:{ws_id}", event, ws_id, data)

    def _tool_registry(self, ws_id: str) -> dict:
        status = self.status(ws_id)
        if 'scaffold_registry' in status:
            records = status['scaffold_registry']
            if not isinstance(records,dict) or any(not isinstance(row,dict) or row.get('name') != name
                    for name,row in records.items()):
                raise WorkspaceError('scaffold registration pointer refused')
            return records
        p = self._find(ws_id) / "tools" / "registry.json"
        if not p.is_file():
            return {}
        return json.loads(p.read_text(encoding="utf-8"))

    def _check_append_only(self, rel: str, old: str | None,
                           new: str) -> None:
        if old is None:
            return
        # Scaffolded tool VERSION files are immutable once written (SCAFFOLD-
        # SAFETY §1/SC7): tools/{name}/v{N}/... may be created but never
        # overwritten — otherwise approved-and-static-checked code could be
        # swapped under a stale approval (adversarial review 2026-07-10). A new
        # design is a NEW version dir.
        if _TOOL_VERSION_FILE_RE.match(rel):
            raise WorkspaceError(
                f"{rel!r} is an immutable scaffolded-tool version file "
                "(SCAFFOLD-SAFETY §1): a change is a NEW version — re-scaffold "
                "at v{N+1}, never overwrite an approved version")
        if rel == "decision-log.md" and not new.startswith(old):
            raise WorkspaceError(
                "decision-log.md is append-only: existing entries may not be "
                "edited — append a new entry")
        if rel == "needs/user-needs.md":
            old_stmts = _statements(old)
            new_stmts = _statements(new)
            for sid, text in old_stmts.items():
                if sid not in new_stmts:
                    raise WorkspaceError(
                        f"statement S{sid} may not be deleted (PLATFORM-"
                        "CONTRACTS §3.3): add a new statement with "
                        "'supersedes: S<n>'")
                if new_stmts[sid] != text:
                    raise WorkspaceError(
                        f"statement S{sid} may not be rewritten in place "
                        "(§3.3): the text of an existing [Sn] is immutable — "
                        "add a new statement that supersedes it")

    def _statement_cascade(self, ws_id: str, old: str, new: str) -> None:
        if len(_STATEMENT_RE.findall(new)) > len(_STATEMENT_RE.findall(old)):
            # §4.3: statement added/superseded → design/build/eval dirty
            self.set_dirty(ws_id, ["design", "build", "eval"])


def _statements(text: str) -> dict[str, str]:
    """Map statement id → its full line, for append-only enforcement."""
    out: dict[str, str] = {}
    for line in text.splitlines():
        m = _STATEMENT_RE.search(line)
        if m:
            out[m.group(1)] = line.strip()
    return out


def _atomic_write(path: Path, text: str, *, durable: bool = False, pre_replace=None,
                  temp_dir: Path | None = None) -> None:
    """Crash-safe write (review M6): write a temporary file, then os.replace.

    A reader never sees a torn file; a crash leaves the old file intact.
    Immutable trees can supply a validated same-filesystem temporary directory
    outside their verified contents; other callers retain temporary siblings.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    # Memory's opaque revision names can already approach Windows MAX_PATH.
    # A short sibling name preserves the full collision-resistant target name.
    temporary = path if temp_dir is None else temp_dir / path.name
    tmp = temporary.with_name(f".write-{uuid.uuid4().hex[:12]}.tmp") if durable else temporary.with_name(
        f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    if durable:
        with tmp.open("w", encoding="utf-8", newline="") as stream:
            stream.write(text)
            stream.flush()
            os.fsync(stream.fileno())
    else:
        tmp.write_text(text, encoding="utf-8")
    if pre_replace is not None:
        pre_replace()  # recheck publication authority after all temporary-file I/O
    os.replace(tmp, path)
    if durable:
        _fsync_directory(path.parent)
        if tmp.parent != path.parent:
            _fsync_directory(tmp.parent)


def _canonical_json(value: object) -> str:
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True,
            separators=(",", ":"), allow_nan=False,
        ) + "\n"
    except (TypeError, ValueError, RecursionError) as exc:
        raise WorkspaceError(
            "agent archive content must be finite JSON") from exc


def _durable_write_new(path: Path, text: str) -> None:
    """Create one staging file durably without replacing prior truth."""
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)
        stream.flush()
        os.fsync(stream.fileno())


def _fsync_directory(path: Path) -> None:
    """Best-effort directory durability; Windows cannot open directories."""
    descriptor = None
    try:
        descriptor = os.open(path, os.O_RDONLY)
        os.fsync(descriptor)
    except OSError:
        return
    finally:
        if descriptor is not None:
            os.close(descriptor)


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
