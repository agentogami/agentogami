"""BF.1: the person's Home conversation with the brain (brain-first-studio §3.1, §3.2, §4 BF.1; draft, accepted Q1 (a)).

One host-owned conversation per person at a time, `home:<h>` (generation 0) or `home:<h>:<n>` (generation n >= 1), with `h` the
first 32 hex of `sha256("home|" + client_id + "|" + tenant_id + "|" + subject_id)`. The person's current generation is one row of
`home_generations` (migration 0049), written only here (design §8.1); "New conversation" moves it up by one and the old generations
stay in `runs`, unlisted (a list of past conversations is BF.L1). A new agent ends the conversation it came from: the first Home
message after the person's agent was registered moves the generation the same way (`leave_after_hand_over`). The host derives the session from the authenticated principal; a
caller never names it: the generic sessions route, the attachment upload and a fresh continuation answer 404 for a `home:` or
`report:` session as for a foreign one. The conversation has no workspace, so every designer tool refuses itself
(`hosts/brain.py:NoWorkspace`); its runs are Chat mode (no EXECUTE, task or verification tools) and each run's limits are
narrowed at admission to `HOME_TURN_LIMITS` (`Runtime._start_authenticated(_narrow=...)`, `RunScope.narrow`, I4), so the budget
brake ends a run that reaches them `limit_reached` (§9.2). Nothing new is composed: the default runtime serves the session (I1).

Routes (Studio's BF.6 client follows a run with the generic `GET /api/runs/{id}` and `/api/runs/{id}/events`):

| Route | Body | Answer |
|---|---|---|
| `POST /api/home/runs` | `{input, request_key, supersede?, carried_files?}` (no `mode`: a body naming one is 422) | 202 `{run_id}`, the same on a replay |
| `GET /api/home/transcript` | `?before=<run_id>` or `?brief_of=<workspace_id>` (both optional) | `HomeTranscript` `{session_id, latest_run_id, messages, earlier}`: the newest `HOME_TRANSCRIPT_RUNS` runs of the CURRENT generation (or the page before `before`); `earlier` is the cursor of the next older page, or null. With `brief_of`, only the turn of any of the person's Home conversations whose "Start building" card made that agent of theirs (`read_brief_origin`) |
| `POST /api/home/conversations` | `{session_id}`: the session the person is leaving, as the transcript showed it | 200 `{session_id}`: the new one. 409 while a run of the current conversation is not finished (I10); the current one, unchanged, when `session_id` is no longer current (a double click, a second tab) or the conversation has no run yet; 404 for a session that is not the caller's own Home |

Benchmark: answering in place → none: Hermes and Claude Code have one conversation surface and no governed concierge over many
owned agents; the design comes from our requirements (brain-first-studio §6).
"""

import asyncio
import hashlib
import logging
import re
import unicodedata
from datetime import timezone
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, JsonValue, StringConstraints
from sqlalchemy import text
from starlette.exceptions import HTTPException

from agentogami.contracts import AuthorityWidening, GuardViolation, Limits, NotFound, Principal, PrincipalKind

logger = logging.getLogger(__name__)

__all__ = ["HOME_ONLY_TOOLS", "HOME_READS", "HOME_TOOLS", "HOME_TRANSCRIPT_RUNS", "HOME_TURN_MODEL_REQUESTS", "HOME_TURN_SPEND_MICRO", "HOME_TURN_TOOL_CALLS",
           "PUBLIC_SESSION_PREFIXES", "RESERVED_SESSION_PREFIXES", "home_generation", "home_router", "pinned_generation", "home_session_id", "home_turn_limits", "is_home_session", "refuse_reserved_session"]

# Appendix B (docs/REFERENCE-PARAMETERS.md): NET-NEW, five tool rounds and an answer; one fifth of the brain's per-run USD 5.00.
# Revisit with BF.8's per-turn cost measurement. The spend is in micro-units of the deployment's budget currency (USD for the brain).
HOME_TURN_MODEL_REQUESTS = 6
HOME_TURN_TOOL_CALLS = 8
HOME_TURN_SPEND_MICRO = 8_000_000   # USD 1 x 8, as the brain's per-run limit, now that limits count at the provider's list price

# BF.2 (§3.2; T-BF2b): the only tools a Home run keeps: the home reads, the research reads, and the action cards (
# `offer_actions`, start_build only). The run keeps their intersection with its Chat-mode scope (`Runtime._start_with_origin(narrow_tools=...)`), so
# no write tool reaches dispatch admission from Home: a capability write that checks its workspace only inside its body (the
# quality tools) would otherwise admit an operation and leave the Home turn waiting on reconciliation. Accepted by root as
# draft (2026-10-24); the quality admission now also refuses a run with no workspace itself (`_BoundQuality.admitted`).
HOME_TOOLS = frozenset({"list_my_agents", "read_inbox_summary", "read_agent_quality", "offer_actions",
                        "research_search", "research_read", "research_compare", "research_what_is_built"})

# The tools only the Home conversation is offered. `Runtime._workspace_hidden` (set at wiring) takes them out of the scope of
# every run admitted with a workspace, so a design conversation neither lists nor can call them (its transcript has no card view yet).
HOME_ONLY_TOOLS = frozenset({"offer_actions"})
# Home's two reads of the person's other agents. At prompt p13 a design conversation is not offered them either
# (`_KernelBrainServices.design_hidden_tools`): no build conversation of the brain scan's 16 called them, and only Home's Next move
# names them. Not held back behind a skill: Home is offered no invoke_skill, and Home needs them on its first step.
HOME_READS = frozenset({"list_my_agents", "read_inbox_summary"})

# docs/REFERENCE-PARAMETERS.md: NET-NEW, the newest 20 runs (turns) of the current conversation are read and shown; earlier ones come by cursor.
HOME_TRANSCRIPT_RUNS = 20

# The session prefixes of the public channels, which show text only: the chat page and widget (`widget:`, delivery_widget),
# `/v1` (`oai-`, delivery_openai `_session`) and MCP (`mcp-`, delivery_mcp `session_for`). Defined here, with the other host-owned
# namespaces, so `hosts/wiring.py` (which re-exports it) and the reserved list below read one list.
PUBLIC_SESSION_PREFIXES = ("widget:", "oai-", "mcp-")

# Host-owned namespaces (§3.1): `home:` (BF.1) and `report:` (BF.5), and (Issue #103) the public channels' prefixes. None is
# ever started, uploaded to or continued by name through the staff routes: the public hosts mint their own sessions and never call
# `refuse_reserved_session` (they start runs through `Runtime._start_with_origin` / `_start_authenticated`), so a staff session
# named `oai-x` could otherwise lose the question card and, for `widget:` and `oai-`, be counted as a public channel (hosts/console.py).
# RF-18b: and `trial:`, a trial of an unbuilt draft (hosts/draft_trial.py): only its own trial kernel starts or reads one.
RESERVED_SESSION_PREFIXES = ("home:", "report:", "trial:", *PUBLIC_SESSION_PREFIXES)


def _home_hash(principal: Principal) -> str:
    raw = "home|" + principal.client_id + "|" + principal.tenant_id + "|" + principal.subject_id
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]


def home_session_id(principal: Principal, generation: int = 0) -> str:
    """The person's Home session of `generation`, derived from every owner coordinate (a subject id equal across tenants is another
    session). Generation 0 is the id every existing conversation already has; later ones append `:<n>`."""
    if generation < 0:
        raise ValueError("a Home generation is not negative")
    return "home:" + _home_hash(principal) + (f":{generation}" if generation else "")


_HOME_ID = re.compile(r"home:([0-9a-f]{32})(?::([1-9][0-9]{0,8}))?")   # one canonical spelling per generation; a column of 32 bits


def home_generation_of(principal: Principal, session_id: str) -> int | None:
    """The generation `session_id` names when it is THIS person's Home session (a human principal), else None."""
    found = _HOME_ID.fullmatch(session_id)
    if principal.kind is not PrincipalKind.USER or found is None or found.group(1) != _home_hash(principal):
        return None
    return int(found.group(2) or 0)


def is_home_session(principal: Principal, session_id: str) -> bool:
    """True only for one of THIS person's Home sessions, any generation (a human principal); never for a spelling alone."""
    return home_generation_of(principal, session_id) is not None


def refuse_reserved_session(session_id: str) -> None:
    """A caller-named `home:`, `report:`, `trial:` or public-channel (`widget:`, `oai-`, `mcp-`) session is the same 404 as a foreign
    one."""
    if session_id.startswith(RESERVED_SESSION_PREFIXES):
        raise NotFound("no owned session")


def home_turn_limits(root: Limits) -> Limits:
    """The deployment's root limits with the Home turn's three caps (§3.2), each no higher than the root's own. The active time
    and the policy-denial count stay the root's.

    A deployment whose own run limit is below a Home cap (Stack 1's brain runs at USD 5 a run,
    under the USD 8 of ) gives its Home turns its own, lower number. Before, the fixed cap made `RunScope.narrow` raise
    `AuthorityWidening` and every Home message of every person was `403 run start refused`. Taking the lower value is still a
    narrowing (I4): a Home turn never gets more than any run of the deployment. `root` is the file's limits (`kernel.limits`);
    the run's root scope is never below them except for a saved per-run spend, and a saved one under the Home cap is not in
    force (`hosts/wiring.py`), so the result is at most the root scope at admission."""
    return Limits(model_requests=min(HOME_TURN_MODEL_REQUESTS, root.model_requests),
                  tool_calls=min(HOME_TURN_TOOL_CALLS, root.tool_calls),
                  active_time_s=root.active_time_s, policy_denials=root.policy_denials,
                  spend=min(HOME_TURN_SPEND_MICRO, root.spend))


# DECISION-NEEDED: (deferred by root 2026-10-24; open list of brain-first-studio; T-BF1g waits on it) — how is the Home
# conversation erased with any of the person's workspaces? Two facts of the existing erasure block a faithful build — see
# brain-first-studio §3.1/§4 BF.1 and kernel/policy/conversation.py:_refuse_erased_session:
# (1) the run custodians (run_erasure.run_census, policy/erasure.workspace_runs, events/erasure._run_ids, the retirement's
# runtime purge) select runs by their exact workspace origin, and a Home run has none (NULL), so adding `home:<h>` to the
# session sets only lists those runs as legacy residue (kept, never erased; the retirement reports `complete: false`);
# (2) once a Home run is erased, `_refuse_erased_session` (F5) refuses every later start into the same derived id,
# so the person's Home would be closed for good. A fix needs a generation in the derived id and the four run-set readers to
# include the owner's Home runs under the erased workspace's receipts. Until then Home runs are not erased with a workspace.
# added the generation in the derived id (`home_generations`, `home_session_id(principal, generation)`): an erasure can bump the
# person's generation, so the next Home turn starts a new session rather than meeting (2); (1) and the decision itself stay open.


def _plain(value: str) -> str:
    from agentogami.hosts.api import _plain as plain
    return plain(value)


# docs/REFERENCE-PARAMETERS.md: NET-NEW, one readable line of the Home block
FILE_LABEL_CHARS = 80


def file_label(name: str) -> str:
    """A file's name as a label: one line without control or format characters (but the joiners Persian words need), no double quote, so it
    cannot leave its quotes, at most `FILE_LABEL_CHARS`, its ending kept."""
    clean = "".join(" " if unicodedata.category(ch)[0] in "CZ" and ch not in "\u200c\u200d" else "'" if ch == '"' else ch for ch in name)
    clean = " ".join(clean.split()) or "(no name)"
    if len(clean) <= FILE_LABEL_CHARS:
        return clean
    ending = re.search(r"\.\w{1,8}$", clean)
    ending = ending.group() if ending else ""
    return clean[:FILE_LABEL_CHARS - 1 - len(ending)] + "…" + ending


class HomeStartBody(BaseModel):
    """The Home start: one input and its request key (I10, I11). No `mode` (always Chat), no attachments and no session.
    `carried_files`: the names of the files the message box holds for the agent to be made. Names alone: nothing is uploaded until the
    new agent's first message takes them. Stated to the Brain for this turn (`brain_home.carried_files_line`), never part of `input`."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    input: Annotated[str, StringConstraints(min_length=1), AfterValidator(_plain)]
    request_key: Annotated[str, StringConstraints(pattern=r"\S", max_length=255), AfterValidator(_plain)]
    supersede: bool = Field(default=False, strict=True)
    carried_files: list[Annotated[str, Field(strict=True), AfterValidator(file_label)]] = Field(default_factory=list, max_length=64)


class HomeNewBody(BaseModel):
    """A new conversation: the Home session the person is leaving, exactly as the transcript showed it. The bump is a compare-and-set
    on it, so a second click, a second tab or a retry is the same one bump."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    session_id: Annotated[str, StringConstraints(min_length=1, max_length=255)] = Field(strict=True)


class HomeConversation(BaseModel):
    """The person's current Home session after a new conversation (the one just made, or the one that is already current)."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    session_id: str


# The fields of `workspace_transcripts.BrainTranscript`, written out here rather than inherited: the served host loads this module
# (`is_home_session`), and its allow-list (tests/fixtures/served_host_modules.txt) keeps Studio's transcript modules out of it, so
# `workspace_transcripts` is imported only inside the routes, as before (the full suite of ccd5255c caught the top-level import).
class HomeTranscript(BaseModel):
    """The Home transcript: the newest `HOME_TRANSCRIPT_RUNS` runs of the current conversation, or the page before a cursor.
    `earlier` is the `before` cursor of the next older page (the oldest run shown), null when nothing is older. On an earlier page
    `latest_run_id` is that page's own last run."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    session_id: str | None
    latest_run_id: str | None
    messages: list[dict[str, JsonValue]]
    earlier: str | None = None
    # When the newest run shown was created (UTC, ISO 8601), from the run's own record: the page greets afresh when it is old. Null when empty.
    latest_at: str | None = None


def _require_person(principal: Principal) -> None:
    if principal.kind is not PrincipalKind.USER:
        raise HTTPException(404, "unknown home")


# This module is the one writer of `home_generations` (migration 0049; design §8.1). Constant SQL: the single-writer scan reads
# f-strings as opaque writes.
_READ_GENERATION = text("SELECT generation FROM home_generations WHERE client_id = :c AND tenant_id = :t AND subject_id = :s")
_ENSURE_GENERATION = text(
    "INSERT INTO home_generations (client_id, tenant_id, subject_id, generation, created_at, updated_at) "
    "VALUES (:c, :t, :s, 0, :now, :now) ON CONFLICT DO NOTHING")
_SHARE_GENERATION = text(
    "SELECT generation FROM home_generations WHERE client_id = :c AND tenant_id = :t AND subject_id = :s FOR SHARE")
_LOCK_GENERATION = text(
    "SELECT generation FROM home_generations WHERE client_id = :c AND tenant_id = :t AND subject_id = :s FOR UPDATE")
_BUMP_GENERATION = text(
    "UPDATE home_generations SET generation = :to, updated_at = :now "
    "WHERE client_id = :c AND tenant_id = :t AND subject_id = :s AND generation = :from")


def _owner(principal: Principal) -> dict[str, str]:
    return {"c": principal.client_id, "t": principal.tenant_id, "s": principal.subject_id}


async def home_generation(kernel, principal: Principal) -> int:
    """The person's current Home generation: 0 until their first new conversation."""
    from agentogami.kernel.policy import scope_of
    async with kernel.host.units(scope_of(principal)) as uow:
        found = (await uow.session.execute(_READ_GENERATION, _owner(principal))).scalar_one_or_none()
    return 0 if found is None else int(found)


def _lock_units(kernel):
    """The host's separate lock pool (`bootstrap._binding_units`, F05.10), as `workspace_binding.binding_guard` uses it. The generation
    row is held and waited for here and never on the operational pool: a holder that kept one of its connections while admission opens
    more units on it, or a bump waiting for a start while holding the connection that start needs, would starve itself (S4a: a
    pool of ONE must complete)."""
    lock_units = getattr(kernel.host.units, "_binding_units", None)
    if lock_units is None:
        raise RuntimeError("home generation lock pool is unavailable")
    return lock_units


@asynccontextmanager
async def pinned_generation(kernel, principal: Principal):
    """Yield the person's current Home generation with its row held FOR SHARE until the block ends (F5, review: two tabs).

    A Home start reads the generation, then admits its run in units of its own (on the operational pool; this lock is on the host's binding pool). Held across both, the row keeps `start_new_conversation`
    (which takes it FOR UPDATE) from bumping in between: a bump waits for the start, then sees the run it admitted and is refused 409,
    or comes first and the start reads the new generation. Without it a run could land in the conversation the person just left,
    stored, paid and never shown. Shared locks do not block each other, so starts of the same person only wait for a bump."""
    from agentogami.kernel.policy import scope_of
    async with _lock_units(kernel)(scope_of(principal)) as uow:
        found = (await uow.session.execute(_SHARE_GENERATION, _owner(principal))).scalar_one_or_none()
        if found is None:
            await uow.session.execute(_ENSURE_GENERATION, {**_owner(principal), "now": kernel.clock()})
            found = (await uow.session.execute(_SHARE_GENERATION, _owner(principal))).scalar_one()
        yield int(found)


async def start_new_conversation(kernel, principal: Principal, leaving: str) -> str:
    """Move the person to a fresh Home conversation and answer its session id.

    `leaving` must be one of the caller's own Home sessions (else the foreign 404). Under the person's generation row lock:
    a `leaving` that is no longer current, or a conversation with no run yet, changes nothing and answers the current session; a
    conversation with a run not yet finished is refused 409 (I10: a live run is never cut off from its transcript); otherwise
    the generation moves up by one. A Home start holds the same row FOR SHARE across its admission (`pinned_generation`), so a run
    is never admitted into a conversation this bump has just left."""
    from agentogami.contracts import TERMINAL_RUN_STATUSES
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    from sqlalchemy import select

    leaving_generation = home_generation_of(principal, leaving)
    if leaving_generation is None:
        raise NotFound("no owned session")
    owner = {**_owner(principal), "now": kernel.clock()}
    async with _lock_units(kernel)(scope_of(principal)) as uow:   # not the operational pool: this waits for a start in flight
        await uow.session.execute(_ENSURE_GENERATION, owner)
        current = int((await uow.session.execute(_LOCK_GENERATION, _owner(principal))).scalar_one())
        if leaving_generation != current:
            return home_session_id(principal, current)
        session_id = home_session_id(principal, current)
        runs = tables.runs
        base = (*in_scope(runs, uow.scope), runs.c.session_id == session_id)
        unfinished = (await uow.session.execute(select(runs.c.run_id).where(
            *base, runs.c.status.not_in([status.value for status in TERMINAL_RUN_STATUSES])).limit(1))).first()
        if unfinished is not None:
            raise HTTPException(409, "the conversation has a run that is not finished")
        if (await uow.session.execute(select(runs.c.run_id).where(*base).limit(1))).first() is None:
            return session_id
        await uow.session.execute(_BUMP_GENERATION, {**owner, "from": current, "to": current + 1})
        return home_session_id(principal, current + 1)


async def leave_after_hand_over(kernel, principal: Principal) -> None:
    """Move the person to a fresh Home conversation when an agent of theirs was made after the current one began (owner,
    2026-12-19: each new agent starts with an empty conversation, so the designer sees only that job).

    The fact is the host's own record, never a reading of the message: a `workspace_lifecycle` row the person owns, registered
    after the first run of the current conversation (Studio's start_build card creates the agent through `POST /api/workspaces`,
    which registers it). Then the generation moves up by one as "New conversation" does, under the same row lock; the old runs stay.
    Nothing moves while a run of the conversation is not finished (I10), nor for a conversation with no run yet."""
    from sqlalchemy import func, select
    from agentogami.contracts import TERMINAL_RUN_STATUSES
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope

    runs, agents = tables.runs, tables.workspace_lifecycle
    owner = {**_owner(principal), "now": kernel.clock()}
    async with _lock_units(kernel)(scope_of(principal)) as uow:   # the lock pool, as `start_new_conversation`
        await uow.session.execute(_ENSURE_GENERATION, owner)
        current = int((await uow.session.execute(_LOCK_GENERATION, _owner(principal))).scalar_one())
        base = (*in_scope(runs, uow.scope), runs.c.session_id == home_session_id(principal, current))
        unfinished = (await uow.session.execute(select(runs.c.run_id).where(
            *base, runs.c.status.not_in([status.value for status in TERMINAL_RUN_STATUSES])).limit(1))).first()
        began = (await uow.session.execute(select(func.min(runs.c.created_at)).where(*base))).scalar_one_or_none()
        if unfinished is not None or began is None:
            return
        made = (await uow.session.execute(select(agents.c.workspace_id).where(
            *in_scope(agents, uow.scope), agents.c.owner_subject_id == principal.subject_id,
            agents.c.created_at > began).limit(1))).first()
        if made is not None:
            await uow.session.execute(_BUMP_GENERATION, {**owner, "from": current, "to": current + 1})


async def carried_files(kernel, principal: Principal, run_ids) -> dict[str, tuple[str, ...]]:
    """{run id: the names the message box held when that Home run was started}, for the runs that named any (the event written with the
    run's admission, `lifecycle.CARRIED_FILES`)."""
    from sqlalchemy import select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.lifecycle import CARRIED_FILES
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        found = (await uow.session.execute(select(events.c.run_id, events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id.in_(sorted(run_ids)), events.c.type == "progress.notice",
            events.c.payload["kind"].astext == CARRIED_FILES))).all()
    return {run_id: tuple(payload["names"]) for run_id, payload in found}


async def _messages_of(uow, run, session_id):
    """[(run_id, idx, message)] of one Home run, in order."""
    from sqlalchemy import select
    from agentogami.kernel.runtime.compatibility import require_contract_origin
    from agentogami.kernel.runtime.lifecycle import _readable
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    messages = tables.messages
    require_contract_origin(run.contracts_version)
    rows = (await uow.session.execute(select(messages.c.idx, messages.c.payload, messages.c.sdk_version,
        messages.c.session_id).where(*in_scope(messages, uow.scope), messages.c.run_id == run.run_id,
    ).order_by(messages.c.idx))).all()
    if any(row.session_id != session_id for row in rows):
        raise GuardViolation("home message conversation differs from its run")
    return [(run.run_id, row.idx, message) for row, message in zip(rows, _readable(rows))]


def is_start_of(brief: str, first: str) -> bool:
    """Whether an agent's first message `first` is this "Start building" card's brief: exactly, or with one line after it, Studio's
    sentence about the files that went along from Home (`ui/src/brain/startBrief.ts` `isBrief` is the same rule)."""
    said = first.strip()
    return brief.strip() in (said, said.rpartition("\n")[0].strip())


async def read_brief_origin(kernel, products, principal: Principal, workspace_id: str):
    """(session id, run id, [(run_id, idx, message)]) of the person's own Home turn whose "Start building" card holds the brief their
    agent `workspace_id` was started with (its first message), or (None, None, []). Talk shows that turn's words as the person's and
    the brief as the Brain's, in any browser. The card is usually in an earlier conversation: the message after a new agent opens a
    fresh one (`leave_after_hand_over`). Looked for in the newest `HOME_TRANSCRIPT_RUNS` Home turns before the agent's first message;
    only the exact brief matches (`is_start_of`). Another person's agent is the 404 of `products.owned`."""
    from pydantic_ai.messages import ToolReturnPart
    from sqlalchemy import or_, select
    from agentogami.hosts.workspace_transcripts import ACTIONS_TOOL, _stored_cards
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope, run_from_row

    await asyncio.to_thread(products.owned, principal, workspace_id)
    runs, home = tables.runs, home_session_id(principal)
    async with kernel.host.units(scope_of(principal)) as uow:
        first = (await uow.session.execute(select(runs.c.input, runs.c.created_at).where(
            *in_scope(runs, uow.scope), runs.c.session_id == f"brain:{workspace_id}").order_by(
            runs.c.created_at, runs.c.run_id).limit(1))).first()
        if first is None or not isinstance(first.input, str):
            return None, None, []
        turns = (await uow.session.execute(select(runs).where(
            *in_scope(runs, uow.scope), or_(runs.c.session_id == home, runs.c.session_id.like(home + ":%")),
            runs.c.parent_run_id.is_(None), runs.c.root_run_id == runs.c.run_id, runs.c.created_at <= first.created_at).order_by(
            runs.c.created_at.desc(), runs.c.run_id.desc()).limit(HOME_TRANSCRIPT_RUNS))).mappings().all()
        for run in map(run_from_row, turns):
            rows = await _messages_of(uow, run, run.session_id)
            if any(is_start_of(card["brief"], first.input) for _, _, message in rows for part in message.parts
                   if isinstance(part, ToolReturnPart) and part.tool_name == ACTIONS_TOOL for card in _stored_cards(part.content)):
                return run.session_id, run.run_id, rows
    return None, None, []


async def read_home_transcript(kernel, principal: Principal, *, before: str | None = None):
    """(session id or None, latest run id or None, [(run_id, idx, message)], earlier cursor or None, when the latest run began or None) of the person's CURRENT Home
    conversation, in order: its newest `HOME_TRANSCRIPT_RUNS` root runs, or the page of that many before the run `before`.

    Adapted from `workspace_reads.read_workspace_transcript` (hermes-agent@0a374d167 gateway/session_transcript.py:
    load_transcript: a failed canonical read raises, never an empty history). The session is the caller's own derived id of
    their current generation, and every run read must be this subject's root run of it. A `before` that is not a root run of
    that session (a foreign run, a past conversation's, garbage) is the 404 of a foreign session."""
    from sqlalchemy import select, tuple_
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope, run_from_row

    runs = tables.runs
    async with kernel.host.units(scope_of(principal)) as uow:
        found = (await uow.session.execute(_READ_GENERATION, _owner(principal))).scalar_one_or_none()
        session_id = home_session_id(principal, 0 if found is None else int(found))
        roots = (*in_scope(runs, uow.scope), runs.c.session_id == session_id, runs.c.parent_run_id.is_(None),
                 runs.c.root_run_id == runs.c.run_id)
        older = ()
        if before is not None:
            cursor = (await uow.session.execute(select(runs.c.created_at, runs.c.run_id).where(
                *roots, runs.c.run_id == before))).first()
            if cursor is None:
                raise NotFound("no owned session")
            older = (tuple_(runs.c.created_at, runs.c.run_id) < tuple_(cursor.created_at, cursor.run_id),)
        found_rows = (await uow.session.execute(select(runs).where(*roots, *older).order_by(
            runs.c.created_at.desc(), runs.c.run_id.desc()).limit(HOME_TRANSCRIPT_RUNS + 1))).mappings().all()
        newest = [run_from_row(row) for row in found_rows]
        if any((run.principal.subject_id, run.principal.kind) != (principal.subject_id, principal.kind) for run in newest):
            raise NotFound("no owned session")
        if not newest:
            return None, None, [], None, None
        shown = list(reversed(newest[:HOME_TRANSCRIPT_RUNS]))
        earlier = shown[0].run_id if len(newest) > HOME_TRANSCRIPT_RUNS else None
        visible = []
        for run in shown:
            visible.extend(await _messages_of(uow, run, session_id))
        began = found_rows[0]["created_at"]
        return session_id, shown[-1].run_id, visible, earlier, (began if began.tzinfo else began.replace(tzinfo=timezone.utc)).isoformat()


def home_router(kernel, products, authenticator) -> APIRouter:
    from agentogami.hosts.api import bearer
    from agentogami.hosts.product_routes import read_body
    from agentogami.hosts.workspace_transcripts import _terminal_questions, _wire_transcript

    actor = Annotated[Principal, Depends(bearer(authenticator))]
    router = APIRouter(prefix="/api", tags=["home"])

    async def start_body(request: Request, principal: actor) -> HomeStartBody:
        _require_person(principal)
        return await read_body(request, HomeStartBody)

    @router.post("/home/runs")
    async def start(body: Annotated[HomeStartBody, Depends(start_body)], principal: actor, request: Request) -> JSONResponse:
        from agentogami.hosts.erased_replay import refuse_erased_start
        _require_person(principal)
        # A key pasted into Home moves into the person's vault and a reference stands in its place (hosts/pasted_keys.py)
        from agentogami.hosts.pasted_keys import vault_pasted_keys
        body = body.model_copy(update={"input": await vault_pasted_keys(
            getattr(request.app.state, "credentials", None), principal, body.input, body.request_key)})
        await leave_after_hand_over(kernel, principal)   # a new agent since this conversation began: the message opens a fresh one
        async with pinned_generation(kernel, principal) as generation:
            session_id = home_session_id(principal, generation)
            await refuse_erased_start(kernel.host.units, principal, session_id, body.input, body.request_key, body.supersede,
                                      mode="chat")
            try:
                run_id = await kernel.runtime._start_authenticated(principal, session_id, body.input, body.request_key,
                    body.supersede, mode="chat", _narrow=home_turn_limits(kernel.limits), _narrow_tools=HOME_TOOLS,
                    _carried_files=tuple(body.carried_files))
            except (GuardViolation, AuthorityWidening) as refused:
                # The reason stays in the server log (a limit or tool name, no person's text); the person sees one sentence
                logger.warning("Home run start refused (%s): %s", type(refused).__name__, refused)
                raise HTTPException(403, "run start refused") from None
        return JSONResponse({"run_id": run_id}, status_code=202)

    @router.get("/home/transcript", response_model=HomeTranscript)
    async def transcript(principal: actor, before: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
                         brief_of: Annotated[str | None, Query(pattern=r"^ws_[0-9a-f]{12}$")] = None):
        _require_person(principal)
        if brief_of is not None:
            session_id, run_id, rows = await read_brief_origin(kernel, products, principal, brief_of)
            return HomeTranscript(session_id=session_id, latest_run_id=run_id, messages=_wire_transcript(rows))
        session_id, latest_run_id, rows, earlier, latest_at = await read_home_transcript(kernel, principal, before=before)
        questions = await _terminal_questions(kernel, principal, rows)
        messages = _wire_transcript(rows, None, questions)
        named = await carried_files(kernel, principal, {run_id for run_id, _, _ in rows})
        for message in messages:
            # Beside the person's words, never in them: Studio asks for a file that is no longer in the box before it starts an agent
            part = message["parts"][0] if message["role"] == "user" and message["parts"] else {}
            names = named.get(str(part.get("id", "")).split(":")[0])
            if names and part.get("kind") == "text":
                part["carried"] = list(names)
        return HomeTranscript(session_id=session_id, latest_run_id=latest_run_id,
                              messages=messages, earlier=earlier, latest_at=latest_at)

    async def new_body(request: Request, principal: actor) -> HomeNewBody:
        _require_person(principal)
        return await read_body(request, HomeNewBody)

    @router.post("/home/conversations", response_model=HomeConversation)
    async def new_conversation(body: Annotated[HomeNewBody, Depends(new_body)], principal: actor) -> HomeConversation:
        _require_person(principal)
        return HomeConversation(session_id=await start_new_conversation(kernel, principal, body.session_id))

    return router
