"""05.19 trusted workspace provenance and reads (design 4.4, 7.1, 8.1, 8.6).

Reuse runtime's atomic admission event and request reservation. No product
imports, file receipts, table writes, or authority from a session spelling.
"""

import hashlib
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar

from pydantic import ValidationError
from sqlalchemy import exists, select, union_all

from agentogami.contracts import TERMINAL_RUN_STATUSES, GuardViolation, NotFound
from agentogami.kernel.policy import scope_of
from agentogami.kernel.events.registry import RunAdmittedPayload, WorkspaceAttribution
from agentogami.kernel.state import tables
from agentogami.kernel.state.erased import require_not_erased
from agentogami.kernel.state.repositories import in_scope, run_from_row


def check_workspace_actor(workspace, principal):
    if workspace is None:
        return
    if not isinstance(workspace, WorkspaceAttribution) or (
        workspace.client_id, workspace.tenant_id, workspace.subject_id, workspace.kind
    ) != (principal.client_id, principal.tenant_id, principal.subject_id, principal.kind.value):
        raise GuardViolation("workspace attribution has another owner")


async def admission_payload(uow, run, reads=None):
    """`reads`, given only by one `verified_workspace` call, remembers the admission rows and request fingerprints that
    call already read for a run, so its chain and its session closure do not read the same immutable rows again (N3).
    The memo lives for that one read-only verification; nothing else sees it."""
    if reads is not None and ("payload", run.run_id) in reads:
        return reads[("payload", run.run_id)]
    payload = await _admission_payload(uow, run, reads)
    if reads is not None:
        reads[("payload", run.run_id)] = payload
    return payload


_ADMISSION_COLUMNS = ("payload", "client_id", "tenant_id", "session_id", "root_run_id", "parent_run_id")


async def _admission_payload(uow, run, reads=None):
    events = tables.outbox_events
    if reads is not None and ("admissions", run.run_id) in reads:
        admissions = reads[("admissions", run.run_id)]   # read in bulk by prime_reads, with this query's columns and scope
    else:
        admissions = (await uow.session.execute(select(*(events.c[name] for name in _ADMISSION_COLUMNS)).where(
            events.c.run_id == run.run_id, events.c.type == "run.admitted", *in_scope(events, uow.scope),
        ))).all()
    if not admissions and re.fullmatch(r"(?:(?:brain|agent):ws_[0-9a-f]{12}|session_[0-9a-f]{32})", try_out_session(run.session_id)) is None:
        # Ordinary legacy runs may predate admission metadata. This grants no
        # workspace authority; designer/fresh candidates still require evidence.
        return None
    if len(admissions) != 1:
        raise GuardViolation("workspace admission is missing or ambiguous")
    [admitted] = admissions
    try:
        payload = RunAdmittedPayload.model_validate(admitted.payload)
    except ValidationError:
        raise GuardViolation("workspace admission is malformed") from None
    # outbox.flush binds the immutable envelope from the scoped run. The payload
    # duplicates its session name for display and may redact that name.
    if (admitted.client_id, admitted.tenant_id, admitted.session_id, admitted.root_run_id,
        admitted.parent_run_id, payload.spec_hash, payload.core_release, payload.policy_revision) != (
        run.client_id, run.tenant_id, run.session_id, run.root_run_id,
        run.parent_run_id, run.spec_hash, run.core_release, run.policy_revision
    ):
        raise GuardViolation("workspace admission differs from its run")
    return payload


def try_out_session(session_id):
    """A conversation of a workspace's try-out (`agent:<workspace>:<conversation>`, after "Reset chat") under the try-out's own
    name, `agent:<workspace>`: the same source, in another conversation. Any other name as it is."""
    found = re.fullmatch(r"(agent:ws_[0-9a-f]{12}):[0-9a-f]{32}", session_id)
    return session_id if found is None else found.group(1)


async def admitted_workspace(uow, run, reads=None):
    payload = await admission_payload(uow, run, reads)
    if payload is None:
        return None
    workspace = payload.workspace
    if workspace is None:
        return None  # older, unbound runs acquire no authority
    check_workspace_actor(workspace, run.principal)
    if run.parent_run_id is not None or run.root_run_id != run.run_id:
        raise GuardViolation("child run cannot establish workspace provenance")
    if payload.fresh_from is None:
        # RF-18b (review round 1, C1): a trial of the workspace's unbuilt draft (hosts/draft_trial.py) is admitted for it too
        if (try_out_session(run.session_id) not in {f"brain:{workspace.workspace_id}", f"agent:{workspace.workspace_id}"} and re.fullmatch(r"session_[0-9a-f]{32}", run.session_id) is None
                and not run.session_id.startswith(f"trial:{workspace.workspace_id}:")):
            raise GuardViolation("workspace admission destination differs")
        from agentogami.kernel.runtime.lifecycle import request_fingerprint
        fingerprints = {request_fingerprint(run.session_id, run.input, supersede, run.mode,
            attachment_refs=payload.attachment_refs) for supersede in (False, True)}
        requests = tables.run_requests
        if reads is not None and ("request", run.run_id) in reads:
            stored = reads[("request", run.run_id)]
        else:
            stored = (await uow.session.execute(select(requests.c.fingerprint).where(
                requests.c.run_id == run.run_id, requests.c.subject_id == run.principal.subject_id,
                *in_scope(requests, uow.scope),
            ))).scalars().all()
            if reads is not None:
                reads[("request", run.run_id)] = stored
        if len(stored) != 1 or stored[0] not in fingerprints:
            raise GuardViolation("workspace request provenance differs")
    return workspace


async def _workspace_chain(uow, run, *, max_hops=64, sessions=None, reads=None):
    """One chain walk, remembered in `reads` (N3): verifying a session walks every one of its roots, and each root's
    own verification walks them all again, so the walks of a long conversation would square. A walk that raised is
    not remembered; the next call walks it again and raises again."""
    if reads is None:
        return await _walk_workspace_chain(uow, run, max_hops=max_hops, sessions=sessions)
    key = ("chain", run.run_id, max_hops)
    if key not in reads:
        added = []
        reads[key] = (await _walk_workspace_chain(uow, run, max_hops=max_hops, sessions=added, reads=reads), added)
    binding, added = reads[key]
    if sessions is not None:
        sessions.extend(added)
    return binding


async def _walk_workspace_chain(uow, run, *, max_hops=64, sessions=None, reads=None):
    """Reuse hosts.brain's bounded fresh admission/request chain, now kernel-owned.

    64 is the existing NET-NEW bound on provenance reads. Every link keeps the
    same owner and attribution; a forged event pointer alone grants nothing.
    """
    expected = await admitted_workspace(uow, run, reads)
    actor = run.principal
    seen = set()
    for _ in range(max_hops + 1):
        if run.run_id in seen:
            raise GuardViolation("workspace fresh provenance is cyclic")
        seen.add(run.run_id)
        if (run.principal.subject_id, run.principal.kind) != (actor.subject_id, actor.kind):
            raise NotFound("no owned workspace source")
        if await admitted_workspace(uow, run, reads) != expected:
            raise GuardViolation("workspace fresh attribution differs")
        if sessions is not None and run.parent_run_id is None and run.root_run_id == run.run_id:
            sessions.append(run.session_id)
        payload = await admission_payload(uow, run, reads)
        if payload is None:
            return None  # an ordinary legacy source, never a workspace binding
        source = payload.fresh_from
        if source is None:
            return expected
        if not source or re.fullmatch(r"session_[0-9a-f]{32}", run.session_id) is None:
            raise GuardViolation("workspace fresh source is invalid")
        fingerprint = hashlib.sha256(json.dumps(
            {"action": "continue_fresh", "source": source, "input": run.input},
            sort_keys=True, separators=(",", ":"), ensure_ascii=False,
        ).encode()).hexdigest()
        requests = tables.run_requests
        stored = (await uow.session.execute(select(requests.c.fingerprint).where(
            requests.c.run_id == run.run_id, requests.c.subject_id == actor.subject_id,
            *in_scope(requests, uow.scope),
        ))).scalars().all()
        if stored != [fingerprint]:
            raise GuardViolation("workspace fresh request provenance differs")
        run = await uow.runs.get(source)
    raise GuardViolation("workspace fresh provenance exceeds the bounded chain")


async def verified_workspace(uow, run, *, max_hops=64, source_sessions=None, reads=None):
    """Every fresh-chain link must also agree with all roots in its session.

    Attribution survives non-completed runs even when their SDK messages must
    not contribute to a later turn. Keep this independent of history selection.

    N3: the verification reads each run's immutable admission rows once. `reads` is a dict this call (or a read-only
    caller verifying several runs in one unit, such as the Inbox) may share between calls; without one the call makes its own.
    """
    reads = {} if reads is None else reads
    sessions = []
    expected = await _workspace_chain(uow, run, max_hops=max_hops, sessions=sessions, reads=reads)
    return await _workspace_sessions(uow, run.principal, sessions, expected=expected,
        max_hops=max_hops, source_sessions=source_sessions, reads=reads)


async def prime_reads(uow, reads, session_ids):
    """N3: put into `reads` what verifying the roots of `session_ids` would otherwise read one run at a time: those
    sessions' root runs, and each root's admission rows and request fingerprint, in four scoped IN reads.

    The queries are the verification's own (same filters, same scope, same columns) over many runs at once, and every
    check still runs on what they return. A session or run not primed, or a row that does not read cleanly, is left out
    and read in its own turn, so priming moves reads and never changes an answer. For a read-only pass in one unit."""
    runs, events, requests = tables.runs, tables.outbox_events, tables.run_requests
    wanted = sorted({session for session in session_ids if ("roots", session) not in reads})
    if not wanted:
        return
    roots = {session: [] for session in wanted}
    primed = {}
    for row in (await uow.session.execute(select(runs).where(
            *in_scope(runs, uow.scope), runs.c.session_id.in_(wanted),
            runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id))).mappings().all():
        try:
            run = run_from_row(row)
        except Exception:   # noqa: BLE001 - an unreadable row raises in its own turn, where verification meets it
            roots.pop(row["session_id"], None)
            continue
        if row["session_id"] in roots:
            roots[row["session_id"]].append(run.run_id)
            primed[run.run_id] = run
    if not primed:
        for session, ids in roots.items():
            reads[("roots", session)] = ids
        return
    admissions = {run_id: [] for run_id in primed}
    for row in (await uow.session.execute(select(events.c.run_id, *(events.c[name] for name in _ADMISSION_COLUMNS)).where(
            *in_scope(events, uow.scope), events.c.run_id.in_(sorted(primed)), events.c.type == "run.admitted"))).all():
        admissions[row.run_id].append(row)
    fingerprints = {run_id: [] for run_id in primed}
    for row in (await uow.session.execute(select(requests.c.run_id, requests.c.subject_id, requests.c.fingerprint).where(
            *in_scope(requests, uow.scope), requests.c.run_id.in_(sorted(primed))))).all():
        if row.subject_id == primed[row.run_id].principal.subject_id:
            fingerprints[row.run_id].append(row.fingerprint)
    for run_id, run in primed.items():
        reads[("run", run_id)] = run
        reads[("admissions", run_id)] = admissions[run_id]
        reads[("request", run_id)] = fingerprints[run_id]
    for session, ids in roots.items():
        reads[("roots", session)] = ids


_UNSET_WORKSPACE = object()


async def _verified_session(uow, principal, session_id, *, expected, max_hops, reads):
    """What every root of one session agrees on: (their owner, their binding, the sessions their chains add); (None, None, ()) when
    the session has no roots. It raises when a root is another owner's or differs from the others or from `expected`.

    Remembered in `reads` like the chain walks: verifying each root of a conversation asked all of its roots again, so a
    conversation of n turns cost n times n comparisons for one read. A session that raised is not remembered."""
    runs = tables.runs
    await prime_reads(uow, reads, {session_id})   # four reads for the whole conversation, not three for each of its runs
    if ("roots", session_id) in reads:
        ids = reads[("roots", session_id)]   # read in bulk by prime_reads, with this query's filter and scope
    else:
        ids = (await uow.session.execute(select(runs.c.run_id).where(
            *in_scope(runs, uow.scope), runs.c.session_id == session_id,
            runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
        ))).scalars().all()
    added = []
    for run_id in ids:
        if ("run", run_id) in reads:
            run = reads[("run", run_id)]
        else:
            run = reads[("run", run_id)] = await uow.runs.get(run_id)
        if (run.principal.subject_id, run.principal.kind) != (principal.subject_id, principal.kind):
            raise NotFound("no owned workspace session")
        binding = await _workspace_chain(uow, run, max_hops=max_hops, sessions=added, reads=reads)
        if expected is not _UNSET_WORKSPACE and binding != expected:
            raise GuardViolation("workspace session attribution is ambiguous")
        expected = binding
    if not ids:
        return None, None, ()
    return (principal.subject_id, principal.kind), expected, tuple(dict.fromkeys(added))


async def _workspace_sessions(uow, principal, pending, *, expected, max_hops, source_sessions=None, reads=None):
    """Close over every root's source sessions without recursive session scans.

    A sibling fresh anchor can reach an older session even when an ordinary
    follow-on has no fresh_from pointer. Check that older session's roots too.
    max_hops still bounds each fresh chain, never the number of ordinary turns.
    """
    visited = set()
    reads = {} if reads is None else reads
    while pending:
        session_id = pending.pop()
        if session_id in visited:
            continue
        visited.add(session_id)
        known = reads.get(("session", session_id, max_hops))
        if known is None:
            known = reads[("session", session_id, max_hops)] = await _verified_session(uow, principal, session_id,
                expected=expected, max_hops=max_hops, reads=reads)
        owner, binding, added = known
        if owner is None:
            continue   # a session with no roots says nothing
        if owner != (principal.subject_id, principal.kind):
            raise NotFound("no owned workspace session")
        if expected is not _UNSET_WORKSPACE and binding != expected:
            raise GuardViolation("workspace session attribution is ambiguous")
        expected = binding
        pending.extend(added)
    if source_sessions is not None:
        source_sessions.update(visited)
    return None if expected is _UNSET_WORKSPACE else expected


async def session_workspace(uow, principal, session_id, *, max_hops=64, source_sessions=None):
    """Resolve existing authority, including ordinary turns in a fresh session.

    Every persisted root must agree; a session name never creates authority.
    The start path repeats this read under its conversation lock.
    """
    return await _workspace_sessions(uow, principal, [session_id],
        expected=_UNSET_WORKSPACE, max_hops=max_hops, source_sessions=source_sessions)


async def workspace_for_session(units, principal, session_id):
    async with units(scope_of(principal)) as uow:
        return await session_workspace(uow, principal, session_id)


def _matches_source_session(sources, source_session):
    origins = {try_out_session(session) for session in sources if re.fullmatch(r"session_[0-9a-f]{32}", session) is None}
    if source_session not in origins:
        return False
    if origins != {source_session}:
        raise GuardViolation("workspace source namespace is ambiguous")
    return True


async def fresh_brain_mode(units, principal, workspace_id, session_id):
    """05.30: initial selection from one verified fresh admission, never spelling.

    Reuse the exact transitive owner/provenance verifier used by canonical reads.
    A later source-session toggle must not widen the fresh run's immutable mode.
    """
    if re.fullmatch(r"session_[0-9a-f]{32}", session_id) is None:
        return None
    async with units(scope_of(principal)) as uow:
        sources = set()
        binding = await session_workspace(uow, principal, session_id, source_sessions=sources)
        if binding is None or binding.workspace_id != workspace_id:
            return None
        if not _matches_source_session(sources, f"brain:{workspace_id}"):
            if _matches_source_session(sources, f"agent:{workspace_id}"):
                return None  # A proven designed-agent source has no brain selection.
            # A workspace-bound ordinary follow-on can outlive its missing fresh
            # anchor. Unknown origin must not become an omitted-mode Work start.
            raise GuardViolation("fresh session mode has no trusted source namespace")
        runs = tables.runs
        ids = (await uow.session.execute(select(runs.c.run_id).where(
            *in_scope(runs, uow.scope), runs.c.session_id == session_id,
            runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
        ))).scalars().all()
        modes = []
        for run_id in ids:
            run = await uow.runs.get(run_id)
            payload = await admission_payload(uow, run)
            if payload is not None and payload.fresh_from is not None:
                modes.append(run.mode)
        if len(modes) != 1:
            raise GuardViolation("fresh session mode has no unique admission")
        return modes[0]


async def check_workspace_history(uow, principal, session_id, run_id, workspace, *, reads=None):
    """Before supersede/admission, validate precisely the contributing runs.

    reference stored_content_service.py:get_owned L530-550: every
    ownership coordinate participates. The conversation lock serializes starts.

    Verifying one run closes over every root of its session, so verifying each run on its own read the whole conversation
    once per turn (24 turns: 1,703 statements, now 4). The runs of this one call share one memo of the immutable admission
    rows, as `associated_workspace_runs` does; a read-only caller may pass its own (`reads`). Every check still runs.
    """
    reads = {} if reads is None else reads
    runs, messages = tables.runs, tables.messages
    ids = (await uow.session.execute(select(runs.c.run_id).where(
        *in_scope(runs, uow.scope), runs.c.session_id == session_id, runs.c.run_id != run_id,
        runs.c.status == "completed",
        exists(select(messages.c.idx).where(messages.c.run_id == runs.c.run_id,
            *in_scope(messages, uow.scope))),
    ))).scalars().all()
    if ids:
        await prime_reads(uow, reads, {session_id})
    for previous_id in ids:
        previous = reads.get(("run", previous_id)) or await uow.runs.get(previous_id)
        from agentogami.kernel.runtime.compatibility import require_contract_origin
        require_contract_origin(previous.contracts_version)
        if (previous.principal.subject_id, previous.principal.kind) != (principal.subject_id, principal.kind):
            raise NotFound("no owned workspace history")
        if await verified_workspace(uow, previous, reads=reads) != workspace:
            raise GuardViolation("workspace contributing history has another attribution")


_PAGE_READ: ContextVar[dict | None] = ContextVar("workspace_page_read", default=None)


@contextmanager
def one_page_read():
    """Until the block ends, `associated_workspace_runs` finds and verifies the runs of one workspace for one person once.

    One request of the agent's page (the status line, the review card) shows a dozen facts, and each asked again which runs belong to
    the workspace. For a request that only reads: what it found is dropped with the request, so the next one checks everything anew."""
    if _PAGE_READ.get() is not None:
        yield   # part of a larger page read
        return
    token = _PAGE_READ.set({})
    try:
        yield
    finally:
        _PAGE_READ.reset(token)


@contextmanager
def outside_page_read():
    """For a step inside a page read that may write: `associated_workspace_runs` asks the database each time, as for any write."""
    token = _PAGE_READ.set(None)
    try:
        yield
    finally:
        _PAGE_READ.reset(token)


def page_memo() -> dict | None:
    """What the page read under way has found so far, for a fact that several parts of the page read; None outside one, where a reader
    asks again each time. A reader keys what it keeps by everything the answer depends on."""
    return _PAGE_READ.get()


def _root_candidates(uow, owner, workspace_ids):
    """`owner`'s root runs in the designer conversation of one of these workspaces, or whose admission names one of them.

    It starts from the few rows that name a workspace (two index reads), not from every run the person ever made."""
    runs, events, erased = tables.runs, tables.outbox_events, tables.erased_runs
    named = union_all(
        select(runs.c.run_id).where(*in_scope(runs, uow.scope), runs.c.session_id.in_([f"brain:{each}" for each in workspace_ids])),
        select(events.c.run_id).where(*in_scope(events, uow.scope), events.c.type == "run.admitted",
                                      tables.admitted_workspace_id.in_(workspace_ids)))
    return select(runs).where(
        *in_scope(runs, uow.scope), runs.c.run_id.in_(named), runs.c.principal["subject_id"].astext == owner,
        # S8: a run of a workspace whose retirement committed has its receipt from that COMMIT on; its payload
        # rows may still wait for their purge, and no reader may associate them with the workspace meanwhile.
        ~exists(select(erased.c.run_id).where(
            erased.c.client_id == runs.c.client_id, erased.c.tenant_id == runs.c.tenant_id,
            erased.c.run_id == runs.c.run_id)),
        runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id,
    ).order_by(runs.c.created_at, runs.c.run_id)


async def associated_workspace_runs(uow, actor, workspace_id, *, subject_id=None, source_session=None, reads=None):
    """Canonical attributed roots shared by transcript and admin usage reads.

    The query only finds candidates; verified_workspace supplies all authority.
    No session spelling or single event can establish an association.

    N3: the candidates are the roots of one session or of its fresh chain, and verifying each one closes over all the
    others, so each call shares one `reads` memo across its candidates (a caller verifying several workspaces in one
    read-only pass may share its own): every run's immutable admission rows are read once, not once per candidate.
    """
    reads = {} if reads is None else reads
    from agentogami.kernel.runtime.inspection import OPERATOR_SCOPE

    owner = actor.subject_id if subject_id is None else subject_id
    if owner != actor.subject_id and OPERATOR_SCOPE not in actor.scopes:
        raise NotFound("no workspace transcript")
    page = _PAGE_READ.get()
    key = (uow.scope, actor.client_id, actor.tenant_id, actor.subject_id, actor.kind, subject_id, workspace_id)
    if page is not None and key in page:
        verified, known = page[key]
        reads.update(known)
    else:
        candidates = (await uow.session.execute(_root_candidates(uow, owner, [workspace_id]))).mappings().all()
        verified = []
        await prime_reads(uow, reads, {row["session_id"] for row in candidates})
        for row in candidates:
            run = run_from_row(row)
            if subject_id is None and run.principal.kind != actor.kind:
                raise NotFound("no owned workspace source")
            sources = set()
            binding = await verified_workspace(uow, run, source_sessions=sources, reads=reads)
            if binding is not None and binding.workspace_id == workspace_id:
                verified.append((run, binding, frozenset(sources)))
        if page is not None:
            page[key] = (verified, dict(reads))
    return [(run, binding) for run, binding, sources in verified
            if source_session is None or _matches_source_session(sources, source_session)]


async def associated_workspaces_runs(uow, actor, workspace_ids, *, reads=None):
    """`associated_workspace_runs(uow, actor, w)` for each `w` of `workspace_ids`, for the actor's own runs (no other
    subject, no source session), from one candidate read instead of one per workspace (N3).

    Returns {w: [(run, binding), ...]}, or, for a workspace whose own call would raise `GuardViolation`, `NotFound`,
    `ValidationError` or `ValueError`, that exception. The candidates are the union of the workspaces' candidates and
    each is verified once; a run is a candidate of `w` exactly when the single call's query would have returned it for
    `w` (its session is `brain:<w>`, or an admission event names `w`), and every check is `verified_workspace`'s.
    """
    reads = {} if reads is None else reads
    wanted = list(dict.fromkeys(workspace_ids))
    if not wanted:
        return {}
    events = tables.outbox_events
    candidates = (await uow.session.execute(_root_candidates(uow, actor.subject_id, wanted))).mappings().all()
    named = {}
    if candidates:
        for run_id, workspace_id in (await uow.session.execute(select(events.c.run_id, tables.admitted_workspace_id).where(
                *in_scope(events, uow.scope), events.c.run_id.in_([row["run_id"] for row in candidates]),
                events.c.type == "run.admitted"))).all():
            named.setdefault(run_id, set()).add(workspace_id)
    await prime_reads(uow, reads, {row["session_id"] for row in candidates})
    found, refused = {workspace_id: [] for workspace_id in wanted}, {}
    for row in candidates:
        mine = [workspace_id for workspace_id in wanted if workspace_id not in refused and (
            row["session_id"] == f"brain:{workspace_id}" or workspace_id in named.get(row["run_id"], ()))]
        if not mine:
            continue
        try:
            run = run_from_row(row)
            if run.principal.kind != actor.kind:
                raise NotFound("no owned workspace source")
            binding = await verified_workspace(uow, run, source_sessions=set(), reads=reads)
        except (GuardViolation, NotFound, ValidationError, ValueError) as error:
            refused.update(dict.fromkeys(mine, error))
            continue
        if binding is not None and binding.workspace_id in mine:
            found[binding.workspace_id].append((run, binding))
    return {workspace_id: refused.get(workspace_id, found[workspace_id]) for workspace_id in wanted}


async def require_brain_run(units, actor, workspace_id, run_id):
    """The URL selects a root; canonical admission and its source grant association.

    The ordinary owner surface never inherits runtime.result's operator exception.
    Fresh follow-ons use the same transitive verifier as execution and transcripts.
    """
    async with units(scope_of(actor)) as uow:
        await require_not_erased(uow, run_id)  # S5: before any `runs` decode
        run = await uow.runs.get(run_id)
        if (run.principal.subject_id, run.principal.kind) != (actor.subject_id, actor.kind) or (
            run.parent_run_id is not None or run.root_run_id != run.run_id
        ):
            raise NotFound("no workspace brain run")
        associated = await associated_workspace_runs(uow, actor, workspace_id,
            source_session=f"brain:{workspace_id}")
        if not any(root.run_id == run_id for root, _binding in associated):
            raise NotFound("no workspace brain run")


async def read_workspace_run_input(units, actor, workspace_id, run_id, *, max_input_bytes):
    """One admitted user input, never SDK/tool text or an idempotency key.

    Re-check every ownership coordinate and immutable admission provenance.
    Attachment references are authorized now, not merely when first admitted.
    """
    from agentogami.kernel.policy.conversation import authorize_attachment_refs

    async with units(scope_of(actor)) as uow:
        await require_not_erased(uow, run_id)  # S5: before any `runs` decode
        run = await uow.runs.get(run_id)
        if (run.principal.subject_id, run.principal.kind) != (actor.subject_id, actor.kind) or (
            run.parent_run_id is not None or run.root_run_id != run.run_id
        ):
            raise NotFound("no owned workspace input")
        workspace = await verified_workspace(uow, run)
        if workspace is None or workspace.workspace_id != workspace_id:
            raise NotFound("no owned workspace input")
        if run.mode != "chat" or run.status.value != "completed":
            return None
        if len(run.input.encode("utf-8")) > max_input_bytes:
            raise GuardViolation("original input exceeds the current request bound")
        payload = await admission_payload(uow, run)
        if payload is None:
            raise NotFound("no owned workspace input")
        refs = payload.attachment_refs
        await authorize_attachment_refs(uow, actor, run.session_id, refs)
        return {"run_id": run.run_id, "session_id": run.session_id, "input": run.input,
                "mode": run.mode, "attachment_refs": list(refs)}


async def read_workspace_transcript(units, actor, workspace_id, *, subject_id=None):
    """Canonical messages from the latest associated conversation, never ancestors.

    Adapted from hermes-agent@0a374d167 gateway/session_transcript.py:
    load_transcript L539-562: failed canonical reads raise, never fall back to
    JSONL or empty history. Fresh conversations stay separate (design 8.6).

    The latest run is the newest turn of the conversation. A run a host drove itself (`host_body` in its admission: the
    start of a self-test from the page, the weekly check's) says nothing in it, so once it has ended the turn before it is
    the latest again.

    Inside `one_page_read` the conversation is read and decoded once, however many facts of the page are taken from it.
    """
    page = _PAGE_READ.get()
    key = ("transcript", actor.client_id, actor.tenant_id, actor.subject_id, actor.kind, actor.scopes, subject_id, workspace_id)
    if page is not None and key in page:
        session_id, turn, visible = page[key]
        return session_id, turn, list(visible)
    session_id, turn, visible = await _read_transcript(units, actor, workspace_id, subject_id)
    if page is not None:
        page[key] = session_id, turn, list(visible)
    return session_id, turn, visible


async def _read_transcript(units, actor, workspace_id, subject_id):
    from agentogami.kernel.runtime.lifecycle import _readable
    from agentogami.kernel.runtime.compatibility import require_contract_origin

    messages = tables.messages
    async with units(scope_of(actor)) as uow:
        reads = {}
        associated = await associated_workspace_runs(uow, actor, workspace_id, subject_id=subject_id,
            source_session=f"brain:{workspace_id}", reads=reads)
        if not associated:
            return None, None, []
        # UUID lexical order cannot break an ambiguous persisted admission time.
        # It would guess both the current run and the order of displayed turns.
        if any(left[0].created_at == right[0].created_at for left, right in zip(associated, associated[1:])):
            raise GuardViolation("workspace run order is ambiguous")
        latest, binding = associated[-1]
        await check_workspace_history(uow, latest.principal, latest.session_id, latest.run_id, binding, reads=reads)
        visible, shown = [], [run for run, _binding in associated if run.session_id == latest.session_id]
        for run in shown:
            require_contract_origin(run.contracts_version)
        stored = {run.run_id: [] for run in shown}   # One read for the conversation, not one for each of its turns
        for row in (await uow.session.execute(select(messages.c.run_id, messages.c.idx, messages.c.payload, messages.c.sdk_version,
                messages.c.session_id).where(*in_scope(messages, uow.scope), messages.c.run_id.in_(sorted(stored)))
                .order_by(messages.c.run_id, messages.c.idx))).all():
            if row.session_id != latest.session_id:
                raise GuardViolation("workspace message conversation differs from its run")
            stored[row.run_id].append(row)
        for run in shown:
            rows = stored[run.run_id]
            visible.extend((run.run_id, row.idx, message) for row, message in zip(rows, _readable(rows)))
        turn = latest.run_id
        for run, _binding in reversed(associated):
            if run.session_id != latest.session_id:
                continue
            admitted = await admission_payload(uow, run, reads)
            if admitted is None or admitted.host_body is None or run.status not in TERMINAL_RUN_STATUSES:
                turn = run.run_id
                break
        return latest.session_id, turn, visible
