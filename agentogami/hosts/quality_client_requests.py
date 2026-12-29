"""The platform's independent case writer, run when the brain stages a test set, once per committed build.

What it reads is only what the client said and gave: the inputs of the design conversation's runs that a person sent
(`brain_designer_tools.person_sent`, the same allow-list the designer's quote checks use; never a platform wake or the brain's own
text) and the documents they uploaded into this workspace (kind `document`, read whole while unchanged), with example values their
systems answered (`tried_values`), so no question is left with a blank. Never the design, the
instructions, the needs file or the brain's cases: the writer's brief is built from those two reads alone
(`capabilities/quality/client_requests.brief_for`).

How it is paid: the critic's governed runner (`QualityCriticRunner`): one tools-off judge-role request under the
committed build's improvement task, so it comes from the build card's one testing cap; the judge is the deployment's own pin
(`deployment_judge`, the one a staged set gets). A cap, an allowance, credits or an owner check that refuses it, or an
unusable reply, is recorded in words and never retried for that build; nothing blocks the staging. A governance bypass is a stop.

What is kept: one workspace-ledger event per build (`client_request_cases`, the diagnosis's pattern; no table, no migration): the
build's improvement task, the digest of the client's words it read, the cases it kept (each with its verified quote) and the fixed
reasons for those it dropped, or the refusal. The staging adds the recorded cases to the draft (`QualityService.stage`), so the
approval of that draft binds them; the brain can read them and cannot write, change or drop one.
"""
from __future__ import annotations

import asyncio
import json
import logging

from agentogami.capabilities.quality import client_requests as writer
from agentogami.capabilities.quality.models import canonical, digest

# docs/REFERENCE-PARAMETERS.md "Cases from the client's own words" (review 1)
MAX_LIVE_CASES = writer.FIRST_CASES   # PROPOSED: the platform cases a workspace holds at most (not retired); then no request
WRITER_TIMEOUT_S = 120.0    # PROPOSED: the writer's own bound, well inside stage_quality_set's; on expiry the set is staged without
STAGING_MARGIN_S = 30.0     # NET-NEW: what the writer leaves of the staging run's time for the staging itself
WRITER_EVENT = 'client_request_cases'
# What the receipt says while a build's cases wait for the next staging (a failure that passes recorded nothing)
NOT_YET = ("The platform's case writer could not write cases from the client's own words this time ({}); it asks again at the "
           "next staging of this build.")
NO_REPLY = "the case writer's request to the judge model got no usable reply"
# A timed-out request's held cost no longer gets here (it is counted as spent at its bound); only work of the task whose
# outcome is not known (I7) or an allowance still held does
COST_UNKNOWN = ("an earlier request of the case writer for this build left work whose outcome is not yet known, and the "
                "build's task takes no new request until it is")
REFUSED_CONTENT = "the judge model's provider refused the client's words, so they are not sent again"
WRITER_SUBJECT = 'client-request-cases'
_log = logging.getLogger(__name__)


def _events(store, workspace_id) -> list[dict]:
    with store.writer(workspace_id):
        return [dict(event.get('payload') or {}) for event in store._events(workspace_id)
                if event.get('type') == WRITER_EVENT and event.get('subject') == WRITER_SUBJECT]


def _record(store, workspace_id, payload) -> None:
    """Append the writer's record of one build once (a replay keeps the first)."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == WRITER_EVENT and event.get('subject') == WRITER_SUBJECT
                    and (event.get('payload') or {}).get('task') == payload['task']):
                return
        store.record_event(workspace_id, WRITER_EVENT, payload, subject=WRITER_SUBJECT)


# The drops final for the client's words (a quote too short to name a request, an attack-style case,
# a repeat of a case already kept, a case that speaks to the grader, words said to the builder). A misquote is the writer's mistake and "no room left" says
# nothing about the words: like a shape or limits drop and an unusable reply, they leave the words unread
FINAL_DROPS = frozenset({writer.DROPPED_SHORT, writer.DROPPED_ATTACK, writer.DROPPED_REPEAT, writer.DROPPED_GRADER,
                         writer.DROPPED_BUILDER})


def _read_them(payload) -> bool:
    """Whether a record's request read the client's words for good: the provider refused them (never sent
    again), or the reply was usable and EVERY case it dropped was dropped for a reason final for the words (`FINAL_DROPS`),
    whether or not a case was kept (a kept case is `covered` at the next request, so it is not written twice)."""
    if payload.get('refused'):
        return payload['refused'] == REFUSED_CONTENT
    return 'cases' in payload and set(payload.get('dropped') or ()) <= FINAL_DROPS


def unanswerable_quotes(events, taken_out=frozenset()) -> list[str]:
    """The client's sentences whose recorded question leaves a blank to fill in ("Is the [item] in stock?", from before the check of
    blanks), oldest first: no answer can pass it, so its sentence has no test yet and the writer reads it once more. Not one a later
    record tests, that the writer has read again (`again`), or whose question the client took out on its own card (`taken_out`, ids)."""
    recorded = [case for payload in events for case in payload.get('cases') or () if case.get('quote')]
    settled = {case['quote'] for case in recorded if writer.case_blank(case) is None}
    settled |= {quote for payload in events if 'cases' in payload and writer.DROPPED_MANY not in (payload.get('dropped') or ())
                for quote in payload.get('again') or ()}   # one that found no room still has no test
    return list(dict.fromkeys(case['quote'] for case in recorded if writer.case_blank(case) and case['quote'] not in settled
                              and digest(case) not in taken_out))


def messages_read(events) -> int | None:
    """How many of the client's messages (oldest first) the writer has read for this workspace: `messages_read` of the
    newest record that read them (`_read_them`); 0 when records say so but none read them (a cap, no judge, an unusable reply, a
    reply whose cases were all dropped for their shape: those words are still unread); None when no record says (none yet, or
    each from before ), and (review 1 (8)) also when none read them and one from before exists, so the old
    words' digest still decides there."""
    counted = [payload for payload in events if type(payload.get('messages_read')) is int]
    done = [payload['messages_read'] for payload in counted if _read_them(payload)]
    if done:
        return done[-1]
    return 0 if counted and len(counted) == len(events) else None


def recorded_cases(store, workspace_id, task=None, *, until_task=False) -> tuple[list[dict], str | None]:
    """Every case the writer recorded in this workspace (oldest build first, each once) and, in words, the note of `task`'s own
    record (the committed build's; review 1 minor: never another build's), or None when it kept what it wrote or has no record.
    The caller leaves out a case the client retired. With `until_task`, no case of a record after `task`'s own."""
    events = _events(store, workspace_id)
    if until_task:
        events = events[:max((at for at, payload in enumerate(events, 1) if payload.get('task') == task), default=0)]
    cases, seen = [], set()
    for payload in events:
        for case in payload.get('cases') or ():
            if digest(case) not in seen and writer.case_blank(case) is None:   # never brought back with its blank
                seen.add(digest(case))
                cases.append(case)
    own = [payload for payload in events if task is not None and payload.get('task') == task]
    if not own:
        # A build that asked nothing while an earlier request's dropped words stay unread says so, so the staging's
        # receipt never reads as every request of the client's being tested
        last = events[-1] if events else None
        dropped = (last or {}).get('dropped') or ()
        if task is not None and dropped and not last.get('refused') and not _read_them(last):
            return cases, (f"The platform's case writer left out {len(dropped)} case{'' if len(dropped) == 1 else 's'} at an "
                           "earlier build (" + '; '.join(dict.fromkeys(dropped)) + "), and those words of the client's are not "
                           "tested yet; it asks again when the client says or gives something new.")
        return cases, None
    if own[-1].get('refused'):
        return cases, ("The platform's case writer did not run for this build (" + own[-1]['refused'][:300] + "), so no new case "
                       "from the client's own words was added.")
    dropped = own[-1].get('dropped') or ()
    if dropped:
        reasons = '; '.join(dict.fromkeys(dropped))
        return cases, (f"The platform's case writer left out {len(dropped)} case{'' if len(dropped) == 1 else 's'} of this build: "
                       + reasons + '.')
    return cases, None


class ClientRequestWriter:
    """The host's writer: `ensure` before a set is staged, `recorded` for the staging itself."""

    def __init__(self, kernel, products):
        self.kernel, self.products = kernel, products
        self.waiting: dict[tuple, str] = {}   # (client, tenant, workspace, task) -> why this staging got no new case

    def _key(self, principal, workspace_id, task):
        return principal.client_id, principal.tenant_id, workspace_id, task

    # the reads (scripted in tests) ----------------------------------------------------------------------------------
    async def words(self, principal, workspace_id) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        """(the person's messages in this workspace's design conversation, oldest first, each only the part they typed, with the Home
        sentence that made the agent in place of the Brain's brief (`_with_home_sentence`); their uploaded documents (name, text))."""
        store = await asyncio.to_thread(self.products.owned, principal, workspace_id)
        marks = await asyncio.to_thread(platform_marks, store, workspace_id)
        messages = await _messages(self.kernel.host.units, principal, workspace_id, marks)
        return (await _with_home_sentence(self.kernel, self.products, principal, workspace_id, messages),
                await _documents(self.kernel, principal, workspace_id))

    async def designer_tools(self, principal, workspace_id) -> frozenset[str]:
        """The names of the tools the designer called in this workspace's design conversation, as the engine recorded each
        call (`message_tool_calls`; never the model's words): a paragraph of the client's that names one is addressed to the designer."""
        from sqlalchemy import select
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state import tables
        from agentogami.kernel.state.repositories import in_scope
        runs, calls = tables.runs, tables.message_tool_calls
        async with self.kernel.host.units(scope_of(principal)) as uow:
            names = (await uow.session.execute(select(calls.c.tool_name).distinct().join(runs, (
                runs.c.client_id == calls.c.client_id) & (runs.c.tenant_id == calls.c.tenant_id) & (runs.c.run_id == calls.c.run_id))
                .where(*in_scope(calls, uow.scope), runs.c.session_id == f'brain:{workspace_id}'))).scalars().all()
        return frozenset(names)

    async def example_values(self, principal, workspace_id) -> tuple[dict, ...]:
        """The example values the client's systems answered in this workspace's design conversation (`tried_values`)."""
        from agentogami.hosts.tried_values import tried_values
        return await tried_values(self.kernel, self.products, principal, workspace_id)

    async def returned_to(self, principal, workspace_id) -> bool:
        """Whether the current version is one the person returned to."""
        from agentogami.hosts.build_approval import returned_builds
        return bool(await asyncio.to_thread(returned_builds, self.products, principal, workspace_id))

    async def prepare(self, principal, workspace_id, run_id, within=None) -> tuple[str, float] | None:
        """(the committed build's improvement task, the seconds the staging run has left; `within`: the seconds the platform gives it
        where no run asks, before the self-test it starts), or None, with nothing recorded, while
        nothing can pay for the writer yet. Review 1 (1): the task is made by the build's self-test admission, and a
        staging may not write it (a quality write's only control writes are its own run's, tests/hosts/test_quality_native's
        lost-response check), so before that admission the writer waits ("not yet") instead of recording a refusal."""
        from sqlalchemy import select
        from agentogami.hosts.improvement_task import committed_improvement_task
        from agentogami.hosts.task_schema import tasks
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state.repositories import in_scope
        if run_id is None and within is None:
            return None
        task = await committed_improvement_task(self.kernel, self.products, principal, workspace_id,
                                                authority=self.kernel.composer._authority)
        if task is None:
            return None
        async with self.kernel.host.units(scope_of(principal)) as uow:
            found = (await uow.session.execute(select(tasks.c.task_id).where(
                *in_scope(tasks, uow.scope), tasks.c.task_id == task))).first()
            run = None if within is not None else await uow.runs.get(run_id)
        if found is None:
            return None
        return task, within if within is not None else (run.scope.deadline - self.kernel.clock()).total_seconds()

    async def tries(self, principal, task) -> tuple[int, int]:
        """(the writer's claims on `task` so far, each one governed request admitted and recorded; the claims it may make):
        WRITER_CLAIMS on a task made with them, and one on a task made before (`max_runs` = MAX_ROUNDS + 1) or before
        so a retry never takes one of the loop's rounds."""
        from sqlalchemy import func, select
        from agentogami.capabilities.quality.improvement import MAX_ROUNDS
        from agentogami.hosts.improvement_task import WRITER_CLAIMS
        from agentogami.hosts.quality_critic_run import WRITER_TAG
        from agentogami.hosts.quality_starter import CRITIC_WAKE_PREFIX
        from agentogami.hosts.task_schema import tasks
        from agentogami.hosts.task_start_schema import starts
        from agentogami.kernel.policy import scope_of
        from agentogami.kernel.state.repositories import in_scope
        async with self.kernel.host.units(scope_of(principal)) as uow:
            used = (await uow.session.execute(select(func.count()).select_from(starts).where(
                *in_scope(starts, uow.scope), starts.c.task_id == task, starts.c.status != 'retired',
                starts.c.wake_key.like(CRITIC_WAKE_PREFIX + WRITER_TAG + '%')))).scalar_one()
            max_runs = (await uow.session.execute(select(tasks.c.max_runs).where(
                *in_scope(tasks, uow.scope), tasks.c.task_id == task))).scalar_one()
        return used, max(1, min(WRITER_CLAIMS, max_runs - MAX_ROUNDS))

    async def live(self, principal, workspace_id, cases) -> list[dict]:
        """`cases` without those the client retired or quarantined (their case version is no longer approved)."""
        if not cases:
            return []
        from sqlalchemy import select
        from agentogami.capabilities.quality.tables import versions
        ids = [digest(case) for case in cases]
        async with self.kernel.host.engine.connect() as conn:
            gone = set((await conn.execute(select(versions.c.version_id).where(
                versions.c.client_id == principal.client_id, versions.c.tenant_id == principal.tenant_id,
                versions.c.workspace_id == workspace_id, versions.c.kind == 'case', versions.c.version_id.in_(ids),
                versions.c.state != 'approved'))).scalars().all())
        return [case for case, case_id in zip(cases, ids) if case_id not in gone]

    async def taken_out(self, principal, workspace_id) -> frozenset[str]:
        """The case versions the client took out of the test set on that question's own card (never those a build's card retired)."""
        from sqlalchemy import select
        from agentogami.capabilities.quality.tables import drafts
        named = drafts.c.payload['args']['version_id'].astext
        async with self.kernel.host.engine.connect() as conn:
            return frozenset((await conn.execute(select(named).where(
                drafts.c.client_id == principal.client_id, drafts.c.tenant_id == principal.tenant_id,
                drafts.c.workspace_id == workspace_id, drafts.c.payload['args']['state'].astext.in_(('retired', 'quarantined')),
                named.is_not(None)))).scalars().all())

    async def run(self, principal, task, child) -> str:
        """The one governed request, through the improvement host (`ImprovementHost.write_cases`, the one builder of critic runners)."""
        from agentogami.hosts.brain_improvement import ImprovementHost
        return await ImprovementHost(self.kernel, self.products, self.kernel.composer._authority).write_cases(principal, task, child)

    # the rule ------------------------------------------------------------------------------------------------------
    async def ensure(self, principal, workspace_id, run_id=None, *, within=None) -> dict | None:
        """The writer's record for the committed build, written now if there is none: at most one request per build, and none
        when the client's words are those of the last request (review 1 (5)) or the workspace holds MAX_LIVE_CASES live platform
        cases. None, with nothing recorded, when nothing can pay for it yet, the client has said nothing, or the request did not
        finish this time (a passing refusal, its own timeout, an unexpected error: tried again at the next staging), and for a version
        the person returned to: what they said since its build was for another version."""
        from agentogami.contracts import GovernanceBypass
        from agentogami.capabilities.quality.critic_brief import CriticChild
        from agentogami.hosts.brain_improvement import REFUSALS, refusal_text
        from agentogami.hosts.quality_critic_run import CriticBusy, CriticNoReply
        from agentogami.hosts.task_accounting import TaskUnresolvedWork
        from agentogami.kernel.gateway.errors import Fatal, Transient
        from pydantic_ai.exceptions import ContentFilterError
        prepared = await (self.prepare(principal, workspace_id, run_id) if within is None
                          else self.prepare(principal, workspace_id, None, within))
        if prepared is None:
            return None
        task, left = prepared
        store = await asyncio.to_thread(self.products.owned, principal, workspace_id)
        events = await asyncio.to_thread(_events, store, workspace_id)
        for payload in events:
            if payload.get('task') == task:
                return payload
        if await self.returned_to(principal, workspace_id):
            return None
        messages, documents = await self.words(principal, workspace_id)
        # What the client says to the designer (a paragraph naming its tools) is never a need of the agent's users
        messages = writer.for_the_agent(messages, await self.designer_tools(principal, workspace_id))
        read = messages_read(events)
        if read is None:   # no record says what it read (none yet, or each from before ): as before
            if any(payload.get('words_sha256') == writer.words_sha256(messages, documents) for payload in events[-1:]):
                return None   # nothing new from the client since the last request: the cases it has stay
            read = 0
        new = messages[read:]   # Only the messages new since the writer last read the client's words
        # A sentence whose question left a blank is read once more (`unanswerable_quotes`), with cases of its own in the request, so what the
        # client says now never loses its question to what they said before. Everything they said since goes with it, in the order it was
        # said: sent after the new words, or without those in between, a rule they had changed read as their latest word
        again = unanswerable_quotes(events)
        again = again and unanswerable_quotes(events, await self.taken_out(principal, workspace_id))
        again = [quote for quote in again if any(writer.says(text, quote) for text in messages[:read])][:writer.WRITER_CASES]
        start = next((at for at, text in enumerate(messages[:read]) if any(writer.says(text, quote) for quote in again)
                      and writer.read_count(messages[at:]) == len(messages) - at), read)   # one whose newer words do not fit is not sent
        reread, asked = messages[start:read], messages[start:]
        again = [quote for quote in again if any(writer.says(text, quote) for text in reread)]
        if not writer.quotable(asked):   # nothing new the client said could be quoted (a new document alone is not): no request
            return None
        recorded = [case for payload in events for case in payload.get('cases') or ()]
        answerable = [case for case in recorded if writer.case_blank(case) is None]
        room = MAX_LIVE_CASES - len(await self.live(principal, workspace_id, answerable))
        timeout = min(WRITER_TIMEOUT_S, left - STAGING_MARGIN_S)
        if room <= 0 or timeout <= 0:
            return None
        covered = [case['quote'] for case in recorded if case.get('quote') and case['quote'] not in again]
        # The workspace's first request may fill its room; a later one writes a few
        at_most = writer.FIRST_CASES if not recorded else writer.WRITER_CASES + len(again)
        brief = writer.brief_for(asked, documents, covered=covered, at_most=at_most)
        if any(payload.get('words_sha256') == brief.evidence_sha256 and writer.DROPPED_MANY not in (payload.get('dropped') or ())
               and (payload.get('again') or []) == again for payload in events[-1:]):
            # The same unread words and documents as the last request are not asked again until the client says or gives
            # something new (the released rule's bound on a writer that misquotes every time); room the client freed since a
            # request that ran out of it is something new, and so is a sentence to read again
            return None
        # Beside their words only values for the questions, so none is left blank; which words are new is decided without them
        examples = await self.example_values(principal, workspace_id)
        # The messages read are those read before and those of `new` the writer's window held, never one past it
        payload = {'task': task, 'words_sha256': brief.evidence_sha256, 'messages_read': read + min(len(new), writer.read_count(asked)),
                   **({'again': again} if reread else {})}
        key = self._key(principal, workspace_id, task)
        tried, allowed = await self.tries(principal, task)
        if tried >= allowed:   # The build's claims for the writer are used; each was a paid, recorded request
            payload['refused'] = (f"the case writer was tried {tried} time{'' if tried == 1 else 's'} for this build without a "
                                  "usable reply")
        else:
            try:
                raw = await asyncio.wait_for(self.run(principal, task, CriticChild(brief=writer.brief_for(
                    asked, documents, covered=covered, at_most=at_most, examples=examples), tools=())), timeout)
            except GovernanceBypass:
                raise
            except CriticBusy:
                return self._not_yet(key, 'a self-test of this build holds the testing cap')   # passing: not this time
            except CriticNoReply as no_reply:
                # By the gateway's own type, never the words: a provider failure that passes (overloaded, a timeout or a
                # lost connection, a rate limit, the gateway's retries used up) asks again at the next staging; the provider's
                # refusal of the content (its content filter, a policy block) is final, and those words are never sent again
                error = no_reply.error
                if isinstance(error, Transient):
                    return self._not_yet(key, 'the judge model did not answer')
                refused = (isinstance(error, ContentFilterError) or (isinstance(error, Fatal) and error.kind == 'policy')
                           or (error is None and no_reply.finish_reason == 'content_filter'))
                payload['refused'] = REFUSED_CONTENT if refused else NO_REPLY
            except REFUSALS as refusal:   # final for this build: no judge, the cap or credits, the owner check; said in words
                payload['refused'] = COST_UNKNOWN if isinstance(refusal, TaskUnresolvedWork) else refusal_text(refusal)[:300]
            except Exception as error:   # noqa: BLE001 - its own timeout, a blip: not this time, the staging goes on without it
                _log.warning('client-request writer: not run this time (%s)', type(error).__name__)
                return self._not_yet(key, 'it did not finish')
            else:
                from agentogami.hosts.quality_driver import host_probe_mode   # The deployment's mode decides what is dropped
                cases, dropped = writer.read_reply(raw, new, documents, reread=reread, covered=covered, room=room, at_most=at_most,
                                                   mode=host_probe_mode(getattr(self, 'kernel', None)))
                payload.update(cases=cases, dropped=dropped)
        payload = json.loads(canonical(payload))
        await asyncio.to_thread(_record, store, workspace_id, payload)
        self.waiting.pop(key, None)
        return payload

    def _not_yet(self, key, why) -> None:
        """Nothing recorded: the next staging of this build asks again; this staging's receipt says so."""
        self.waiting[key] = NOT_YET.format(why)
        return None

    async def recorded(self, principal, workspace_id) -> tuple[list[dict], str | None]:
        """The live platform cases of this workspace and this build's note (the committed build's improvement task). For a version the
        person returned to, only those written until its own build: a later one asks for what this version never heard."""
        from agentogami.hosts.improvement_task import committed_improvement_task
        task = await committed_improvement_task(self.kernel, self.products, principal, workspace_id,
                                                authority=self.kernel.composer._authority)
        store = await asyncio.to_thread(self.products.owned, principal, workspace_id)
        cases, note = await asyncio.to_thread(recorded_cases, store, workspace_id, task,
                                              until_task=await self.returned_to(principal, workspace_id))
        if note is None and task is not None and not any(payload.get('task') == task for payload in _events(store, workspace_id)):
            note = self.waiting.get(self._key(principal, workspace_id, task))
        return await self.live(principal, workspace_id, cases), note


# The part of a person's turn that the platform composed is never the client's words. The host
# route that admits the turn records how many leading or trailing characters of its input Studio wrote (`StartBody.platform_text`,
# from the real request; never the model): one workspace-ledger event per run
PLATFORM_TEXT_EVENT = 'platform_text'
PLATFORM_TEXT_SUBJECT = 'platform-text'


def record_platform_text(store, workspace_id, run_id, head, tail) -> None:
    """Record once (a replay of the start keeps the first) that the first `head` and the last `tail` characters of run
    `run_id`'s input are the platform's own text."""
    with store.writer(workspace_id):
        for event in store._events(workspace_id):
            if (event.get('type') == PLATFORM_TEXT_EVENT and event.get('subject') == PLATFORM_TEXT_SUBJECT
                    and (event.get('payload') or {}).get('run_id') == run_id):
                return
        store.record_event(workspace_id, PLATFORM_TEXT_EVENT, {'run_id': run_id, 'head': int(head), 'tail': int(tail)},
                           subject=PLATFORM_TEXT_SUBJECT)


def platform_marks(store, workspace_id) -> dict[str, tuple[int, int]]:
    """{run id: (how many leading, how many trailing characters of its input the platform composed)}, the first record of each
    run; a malformed record marks nothing."""
    marks: dict[str, tuple[int, int]] = {}
    with store.writer(workspace_id):
        events = store._events(workspace_id)
    for event in events:
        payload = event.get('payload') or {}
        if (event.get('type') == PLATFORM_TEXT_EVENT and event.get('subject') == PLATFORM_TEXT_SUBJECT
                and type(payload.get('run_id')) is str and type(payload.get('head')) is int and type(payload.get('tail')) is int
                and payload['head'] >= 0 and payload['tail'] >= 0):
            marks.setdefault(payload['run_id'], (payload['head'], payload['tail']))
    return marks


def _typed(text, payload, mark) -> str:
    """What the person typed of a person-sent run's input: nothing of a host body's run (its admission's `host_body`: the host
    wrote the input, as the Quality tab's self-test start does), else the input without the platform's leading and trailing
    characters (`mark`, (head, tail))."""
    if payload.get('host_body'):
        return ''
    head, tail = mark
    return text if head == tail == 0 else text[head:max(head, len(text) - tail)].strip()


def client_texts(rows, marks) -> tuple[str, ...]:
    """The person's messages from (run id, input, admission payload) rows, oldest first: only those a person sent
    (`person_sent`), each only the part they typed (`_typed`), repeats folded into one. A message the platform wrote whole is kept
    as '' (never quoted: the writer's reads leave blanks out), so the list counts the same messages as before and 's
    `messages_read` still points at the same place. Decided by the marks, never by the words: a person who types a template's
    very words is heard."""
    from agentogami.hosts.brain_designer_tools import person_sent
    seen, found = set(), []
    for run_id, text, payload in rows:
        if not (isinstance(text, str) and text.strip() and person_sent(payload)):
            continue
        part = _typed(text, payload, marks.get(run_id, (0, 0)))
        if (text, part) not in seen:
            seen.add((text, part))
            found.append(part)
    return tuple(found)


async def typed_until(kernel, products, principal, workspace_id, run_id, approval_id=None) -> tuple[str, ...]:
    """What the person told the Brain about this agent, oldest first, for the judge of a self-test that run `run_id` started: their
    messages in its design conversation (also where it went on in a new session) created no later than that run; the Home conversation
    whose "Start building" card made it, up to the turn that made the card; and what they wrote on a card of these conversations
    ("Request changes"), no later than that run or the approval `approval_id` of the tested build. When a later build was made in between
    (the person returned to the tested version), all of it only up to that approval: what they said since was for the later version, and
    the tested one never heard it. () when the run is not this client's.
    With no run (None), all of it until now: what a build being prepared is compared with (`assumed_contacts.unsaid_contacts`).
    By the rule of `client_words.client_said`: only a run this person sent, only the part they typed. Never the card's brief, another
    Home conversation (it may be about another agent), nor anyone else's words."""
    from sqlalchemy import and_, or_, select, true
    from agentogami.hosts.home_conversation import read_brief_origin
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import dated_person_notes
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    store = await asyncio.to_thread(products.owned, principal, workspace_id)
    marks = await asyncio.to_thread(platform_marks, store, workspace_id)
    # a card's brief is a message the platform composed: without one there is no card to look for
    home, card_run, _ = await read_brief_origin(kernel, products, principal, workspace_id) if marks else (None, None, [])
    runs, events, approvals, ops = tables.runs, tables.outbox_events, tables.approvals, tables.operations
    async with kernel.host.units(scope_of(principal)) as uow:
        mine = (*in_scope(runs, uow.scope), runs.c.principal['subject_id'].astext == principal.subject_id, runs.c.parent_run_id.is_(None))

        async def created(run):
            return (await uow.session.execute(select(runs.c.created_at).where(*in_scope(runs, uow.scope), runs.c.run_id == run))).scalar()
        until = None if run_id is None else await created(run_id)
        if until is None and run_id is not None:
            return ()
        approved = None if approval_id is None else (await uow.session.execute(select(approvals.c.decided_at).where(
            *in_scope(approvals, uow.scope), approvals.c.approval_id == approval_id))).scalar()
        noted = None if until is None else max(until, approved or until)
        if None not in (approved, until) and (await uow.session.execute(select(ops.c.op_id).where(*in_scope(ops, uow.scope),
                ops.c.tool == 'brain.build_agent', ops.c.resource_key == f'brain:workspace:{workspace_id}', ops.c.status == 'succeeded',
                ops.c.approval_id.is_distinct_from(approval_id),   # another build, also one under a session's grant (no approval id)
                ops.c.created_at > approved, ops.c.created_at <= until).limit(1))).first():
            until = noted = approved
        said_in = and_(true() if until is None else runs.c.created_at <= until, or_(runs.c.session_id == f'brain:{workspace_id}', and_(
            runs.c.session_id.like('session_%'), events.c.payload['workspace']['workspace_id'].astext == workspace_id)))
        if card_run is not None:
            said_in = or_(said_in, and_(runs.c.session_id == home, runs.c.created_at <= await created(card_run)))
        rows = (await uow.session.execute(select(runs.c.run_id, runs.c.input, events.c.payload, runs.c.created_at).join(events, and_(
            events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id, events.c.run_id == runs.c.run_id)).where(
            *mine, said_in, events.c.type == 'run.admitted').order_by(runs.c.created_at, runs.c.run_id))).all()
        notes = await dated_person_notes(uow, runs.c.run_id.in_([row.run_id for row in rows]),
                                         true() if noted is None else approvals.c.decided_at <= noted) if rows else []
    said = [(row.created_at, text) for row in rows for text in client_texts([row[:3]], marks)] + notes
    return tuple(dict.fromkeys(text for _, text in sorted(said, key=lambda item: item[0]) if text.strip()))


async def _with_home_sentence(kernel, products, principal, workspace_id, messages) -> tuple[str, ...]:
    """`messages` (a design conversation's, oldest first) with what the person typed at Home to get this agent in the place of its first
    one, when the platform wrote that one whole: the brief of a "Start building" card, which is nobody's request. It takes the blank's
    place, so the list counts the same messages (`messages_read`). Unchanged when no card of theirs made the agent."""
    if not messages or messages[0]:
        return messages
    from agentogami.hosts.home_conversation import read_brief_origin
    _, run_id, _ = await read_brief_origin(kernel, products, principal, workspace_id)
    typed = () if run_id is None else await _messages(kernel.host.units, principal, workspace_id, only_run=run_id)
    return (*typed, *messages[1:]) if typed else messages


async def own_words(units, principal, workspace_id, marks) -> tuple[str, ...]:
    """Everything the person typed to the Brain that a quote on this agent can come from: this workspace's design conversation, a
    conversation it continued in, and their own Home conversations, where the agent was first described. `marks` is `platform_marks`:
    a brief the Brain wrote for a "Start building" card is not among them; what they wrote on a card is. Only a quote
    found here is shown as "You said" (`brain.designer_ops.said_by_client_themselves`)."""
    return await _messages(units, principal, workspace_id, marks, everywhere=True)


def own_conversations(principal, workspace_id):
    """The filter on `runs` joined with their `run.admitted` event for the conversations `own_words` names."""
    from sqlalchemy import and_, or_
    from agentogami.hosts.home_conversation import home_session_id
    from agentogami.kernel.state import tables
    runs, events, home = tables.runs, tables.outbox_events, home_session_id(principal)
    return or_(runs.c.session_id == f'brain:{workspace_id}', runs.c.session_id == home, runs.c.session_id.like(home + ':%'), and_(
        runs.c.session_id.like('session_%'), events.c.payload['workspace']['workspace_id'].astext == workspace_id))


async def _messages(units, principal, workspace_id, marks=None, everywhere=False, only_run=None) -> tuple[str, ...]:
    """The inputs of the design conversation's runs (`brain:<workspace>`) whose admission says a person sent them, oldest first,
    each only the part the person typed (`client_texts`); with `everywhere`, also the conversations `own_words` names, and
    after them what the person wrote on the cards of all these runs (`person_notes`); with `only_run`, that one run of the client's
    instead."""
    from sqlalchemy import and_, select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.policy.decisions import person_notes
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    runs, events = tables.runs, tables.outbox_events
    said_in = runs.c.session_id == f'brain:{workspace_id}' if only_run is None else runs.c.run_id == only_run
    if everywhere:
        said_in = own_conversations(principal, workspace_id)
    async with units(scope_of(principal)) as uow:
        query = select(runs.c.run_id, runs.c.input, events.c.payload).join(events, and_(
            events.c.client_id == runs.c.client_id, events.c.tenant_id == runs.c.tenant_id,
            events.c.run_id == runs.c.run_id)).where(*in_scope(runs, uow.scope), said_in, events.c.type == 'run.admitted')
        rows = (await uow.session.execute(query.order_by(runs.c.created_at, runs.c.run_id))).all()
        notes = await person_notes(uow, runs.c.run_id.in_([row[0] for row in rows])) if everywhere and rows else []
    return (*client_texts(rows, marks or {}), *notes)


async def _documents(kernel, principal, workspace_id) -> tuple[tuple[str, str], ...]:
    """The documents the client uploaded into this workspace (kind `document` of the deployment's index), read whole while
    unchanged ('s reader), in name order. () when none can be read."""
    from agentogami.capabilities.knowledge.store import KEYWORD_BM25, KnowledgeStore, PgvectorRetriever, Readable
    from agentogami.contracts import TenantScope
    from agentogami.hosts.brain_knowledge_cards import knowledge_index
    try:
        store, index = KnowledgeStore(kernel.host.engine), knowledge_index(kernel)
        scope = TenantScope(client_id=principal.client_id, tenant_id=principal.tenant_id)
        own = [item for item in await store.own_sources(index, scope=scope, workspace_id=workspace_id)
               if item.get('kind') == 'document']
        if not own:
            return ()
        pins = [(item['source_id'], item['content_sha256']) for item in own]
        read = await PgvectorRetriever(store, index=index, embedder=None,
                                       readable=Readable(workspace_id, tuple(item['source_id'] for item in own)),
                                       keyword=KEYWORD_BM25).pinned_documents(scope=scope, pins=pins)
    except Exception as error:   # noqa: BLE001 - a document that cannot be read is just not given (the messages still are)
        _log.warning('client-request writer: documents not read (%s)', type(error).__name__)
        return ()
    return tuple((document.name, '\n\n'.join(piece.text for piece in document.pieces)) for document in read
                 if document.complete and document.pieces)
