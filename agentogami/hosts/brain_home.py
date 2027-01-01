"""BF.2: the brain's home reads and the Home status block (brain-first-studio §3.2, §4 BF.2; draft; design §4.1 rules 4
and 6, §7.3, §10.1 layer 7, I3, I4).

`home_facet` binds the three READ tools (`clients/brain/src/brain/home_tools.py`) to ONE authenticated person: the principal
is the run identity's, never an argument. Every read reuses the projection Studio already shows, so the brain and the page
agree:

* `agents` = `agent_home.home_agents` (`GET /api/home`) plus each committed build's stored go-live record (`GoLive.desired`:
  the person's own ledger, never a deployer read: `golive_reads.READ_WAIT_S` is 8 s per read);
* `inbox` = `inbox.read_inbox(..., checks=True)` (`GET /api/inbox?checks=true`), bounded;
* in a design conversation (`workspace_id` set) `agents` and `inbox` refuse (HOME_ONLY, review fix 3) and `quality` reads only
  that conversation's agent (OWN_ONLY), so nothing of another workspace enters its transcript;
* `quality` = `brain._latest_evaluation` / `_earlier_build` with the review card's go-live roll-up (the designer's status-line
  facts), for an agent the host's `products.owned` grants. A foreign and a missing id get the same text.

`home_block` is the layer-7 `## Workspace home` block of a Home run: counts (agents total and one count per status, Inbox approvals and
questions) from the same two projections, what the list of agents does not show (`NEW_OR_EXISTING`), and whether the plan has a live
place free, labelled as data. Names and case text come only through the tools.

Benchmark: per-person read tools over a governed workspace → none: Hermes's session tools (hermes-agent@0a374d16
tools/session_search_tool.py) read one user's own transcripts and nothing like an owned-agent registry; the projection and its
owner checks are ours.
"""
import asyncio
import json
import logging

from agentogami.hosts.home_conversation import is_home_session

__all__ = ["AGENTS_PAGE", "INBOX_ITEMS", "home_block", "home_facet", "is_home_session"]

AGENTS_PAGE = 30   # NET-NEW (Appendix B, docs/REFERENCE-PARAMETERS.md): covers the owner's 24 agents in one page
INBOX_ITEMS = 20   # NET-NEW (Appendix B): one screen of Inbox D

# The one text for an agent the person does not own and one that does not exist.
NOT_YOURS = "no agent of yours has that workspace_id; list_my_agents gives the ids"
NEEDS_ID = "at the workspace home, name the agent: pass its workspace_id from list_my_agents"
OWN_ONLY = "this design conversation reads only its own agent: leave workspace_id out"
# Review fix 3: a design conversation's transcript belongs to its one workspace (erased with it), so the person's other
# agents and their whole Inbox are read only at the workspace home, never into `brain:<ws>` (the erasure gap).
HOME_ONLY = "this design conversation reads only its own agent: the client's other agents and Inbox are read at the workspace home"
BAD_CURSOR = "that paging cursor is not in the list; call list_my_agents without after"
# What the list of agents shows, said where a new description meets it: matched by its name alone, a described job read as the older
# agent, and the client was told theirs "already exists".
NEW_OR_EXISTING = ("\nThese agents were made earlier, each for its own job. list_my_agents gives their names and states, not what each one "
                   "does, so a similar name or the same kind of business does not show that one of them does the job the client describes. "
                   "A client can have several agents for one business. A message that describes an agent they want is about a new agent; a "
                   "message about an existing one names it or asks how it is doing.")
CARRIED_SHOWN = 8  # NET-NEW: as many names as the most files one message takes (`MAX_ATTACHMENTS_ELEVATED`)
LINE_CHARS = 160   # NET-NEW: one line of an Inbox item, the status line's case-name width doubled

_log = logging.getLogger(__name__)


def _line(value, limit=LINE_CHARS):
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit] + "…"


def _approvals(kernel, authority):
    from agentogami.hosts.approval_routes import approval_service
    return approval_service(kernel, authority)   # the reviewer's exact current eligibility service (05.28)


_BUSY = object()   # `_serving`: the workspace writer stayed busy past its bound


def _serving(kernel, products, principal, wid):
    """The committed build's go-live fact from the person's own ledger: {'put_live': bool, 'channels': [...]}, or None
    before a build or when it cannot be read (a projection: never why the list is missing); `_BUSY` when the writer stayed
    busy. Review fix 7: the writer is taken in its bounded form (a busy resource waits 2 s, then refuses), so a
    held writer never stalls `list_my_agents` without a bound."""
    from brain.ext.workspace import WorkspaceBusy
    from agentogami.hosts.committed_build import WorkspaceError, read_committed_build
    from agentogami.hosts.golive import GoLive, _channels
    try:
        store = products.owned(principal, wid)
        with store.writer(wid, bounded=True):
            _, ref, manifest = read_committed_build(store, wid, principal, store.status(wid),
                                                    client_root=kernel.client.root)
        desired = GoLive.desired(store, wid, principal, ref)
    except WorkspaceBusy:
        return _BUSY
    except (WorkspaceError, OSError, ValueError, KeyError, TypeError):
        return None
    except Exception:   # noqa: BLE001 - a projection
        _log.warning("go-live record unavailable", exc_info=True)
        return None
    put_live = desired is not None and desired[0] == "serve"
    audience = (manifest.get("spec") or {}).get("audience", "customer")
    return {"put_live": put_live, "channels": list(_channels(audience)) if put_live else []}


def home_facet(kernel, products, authority, principal, workspace_id=None):
    """The `_BoundHome` for `principal`: `workspace_id` is a design conversation's own agent, None in the Home conversation."""
    from brain.bound_services import HomeRefused, _BoundHome
    from agentogami.hosts.agent_home import home_agents

    async def agents(after):
        if workspace_id is not None:
            raise HomeRefused(HOME_ONLY)
        listed = list((await home_agents(kernel, products, _approvals(kernel, authority), principal)).agents)
        start = 0
        if after is not None:
            found = next((index for index, agent in enumerate(listed) if agent.workspace_id == after), None)
            if found is None:
                raise HomeRefused(BAD_CURSOR)
            start = found + 1
        page = listed[start:start + AGENTS_PAGE]
        shown, busy = [], False
        for agent in page:
            # One bounded wait per page: the store's in-process writer lock is shared by its workspaces, so once one wait ran
            # out the rest of the page is listed without its go-live fact rather than waiting again for each agent.
            serving = None if agent.version is None or busy else await asyncio.to_thread(
                _serving, kernel, products, principal, agent.workspace_id)
            if serving is _BUSY:
                busy, serving = True, None
            shown.append({"workspace_id": agent.workspace_id, "name": agent.name, "status": agent.status,
                          "committed_version": agent.version, "live_version": agent.live_version,
                          **({} if serving is None else serving)})
        more = start + AGENTS_PAGE < len(listed)
        return {"agents": shown, "total": len(listed), "next": page[-1].workspace_id if more and page else None}

    async def inbox():
        from agentogami.hosts.inbox import read_inbox
        if workspace_id is not None:
            raise HomeRefused(HOME_ONLY)
        read = await read_inbox(kernel, products, _approvals(kernel, authority), principal, checks=True)
        ages = await _approval_ages(kernel, principal, [row.approval.approval_id for row in read.approvals])
        items = []
        for row in read.approvals:
            items.append({"kind": "approval", "agent": row.agent_name, "workspace_id": row.workspace_id,
                          "line": _line(row.approval.description), "waiting_s": ages.get(row.approval.approval_id)})
        for row in read.questions:
            asked = row.context.output.questions
            items.append({"kind": "question", "agent": row.agent_name, "workspace_id": row.workspace_id,
                          "line": _line(asked[0].question if asked else "")})
        for row in read.weekly_alerts:
            items.append({"kind": "weekly_alert", "agent": row.agent_name, "workspace_id": row.workspace_id,
                          "line": _line("still failing: " + ", ".join(row.failed_questions))})
        return {"items": items[:INBOX_ITEMS], "approvals": len(read.approvals), "questions": len(read.questions),
                "weekly_alerts": len(read.weekly_alerts), "more": max(len(items) - INBOX_ITEMS, 0)}

    async def quality(asked, failed_from=None):
        if workspace_id is None:
            if asked is None:
                raise HomeRefused(NEEDS_ID)
            try:
                await asyncio.to_thread(products.owned, principal, asked)
            except Exception:   # noqa: BLE001 - foreign, missing or unreadable: the one answer
                raise HomeRefused(NOT_YOURS) from None
            wid = asked
        else:
            if asked is not None and asked != workspace_id:
                raise HomeRefused(OWN_ONLY)
            wid = workspace_id
        return await quality_facts(kernel, products, authority, principal, wid, failed_from=failed_from)

    return _BoundHome(agents=agents, inbox=inbox, quality=quality, workspace_id=workspace_id)


async def _approval_ages(kernel, principal, approval_ids):
    """{approval id: seconds it has waited} from the approvals' own rows (scoped to the person's tenant)."""
    if not approval_ids:
        return {}
    from sqlalchemy import select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    approvals = tables.approvals
    async with kernel.host.units(scope_of(principal)) as uow:
        rows = (await uow.session.execute(select(approvals.c.approval_id, approvals.c.created_at).where(
            *in_scope(approvals, uow.scope), approvals.c.approval_id.in_(approval_ids)))).all()
    now = kernel.clock()
    return {row.approval_id: max(int((now - row.created_at).total_seconds()), 0) for row in rows}


def _in_words(test):
    """`test` with `result`, its counts in the one sentence the client's page gives (`brain.graded`), and those counts in place of the
    buckets: the pair the page shows (`passed` of `graded`), `not_graded` and, when there is one, `could_not_run`, so what the Brain writes says the same numbers and there is
    no other total to count from. Unchanged when it has no counts yet."""
    from brain import graded
    counts = test.get("totals", test) if test else None
    if not counts or "of" not in counts or "passed" not in counts:
        return test
    passed, of, rest = graded.graded(counts)
    could = graded.unrun(counts, test.get("no_data_cases") or 0)
    pair = {"passed": passed, "graded": of, "failed": of - passed, "not_graded": rest - could, **({"could_not_run": could} if could else {})}
    # `of` beside `totals` says which version was tested; without `totals` (an earlier build's) it is the count of the questions
    kept = {**test, "totals": pair} if "totals" in test else {key: value for key, value in {**test, **pair}.items() if key != "of"}
    return {**kept, "result": graded.said(counts, failed=True, waits=test.get("waits_for_client") or 0,
                                           no_data=test.get("no_data_cases") or 0)}


async def quality_facts(kernel, products, authority, principal, wid, failed_from=None):
    """The status line's self-test facts for `wid` (already owned), as one tool result. with every case of the latest
    self-test that did not pass, whole, fitted to the result limit (`fit_failed`); `failed_from` reads the rest."""
    from agentogami.hosts.agent_home import _display_name
    from agentogami.hosts.brain import _earlier_build, _latest_evaluation, _self_test_cost
    from agentogami.hosts.committed_build import own_builds
    from agentogami.hosts.brain_designer_facts import designer_flow_for
    flow = designer_flow_for(kernel, products, authority)
    latest = await _latest_evaluation(kernel, products, principal, wid, go_live=flow.go_live, every_case=True)
    earlier = None if latest and "totals" in latest else await _earlier_build(kernel, products, principal, wid)
    status = await asyncio.to_thread(lambda: products.owned(principal, wid).status(wid))
    name = await asyncio.to_thread(_display_name, products, principal, wid)
    admission = await _new_self_test(kernel, principal, wid, status.get("spec_ref"), latest, products)
    ref = status.get("spec_ref")
    own = tuple(key for key, _ in own_builds(status))
    if latest is not None and ref:
        latest = {**latest, "of": {"kind": "build", "build": ref.get("version")}}
    # fix 3 (live uc22 turn 6): a candidate's retest that finished after the build's own self-test is what the brain works on
    # now; it is shown, labelled, and the build's self-test stays reachable as `previous`
    previous = None
    retest = await _newest_retest(kernel, principal, wid, ref) if latest and "totals" in latest else None
    if retest is not None:
        shown = await _latest_evaluation(kernel, products, principal, wid, agent_ref=retest["candidate"].model_dump(mode="json"),
                                         every_case=True)
        if shown and shown.get("evaluation_id") == retest["evaluation_id"]:
            previous = {key: latest[key] for key in ("evaluation_id", "of", "totals") if key in latest}
            # A candidate is not a build, so its retest decides no gate (a "gate met" is said only from the build's full test)
            latest = {**shown, "of": {"kind": "candidate_retest", "task": retest["task"], "candidate": retest["candidate"].version,
                                      "gate": candidate_gate(latest.get("build_number"))}}
    if latest and "totals" in latest:
        latest = await _with_diagnosis(products, principal, wid, latest)
    if latest and "totals" in latest and "cost" not in latest:
        cost = await _self_test_cost(kernel, principal, wid, latest["evaluation_id"])
        if cost is not None:
            latest = {**latest, "cost": cost}
    if latest and "go_live" in latest:
        # The designer reads the test's gates under their own name: a report, never Go live's condition
        latest = {("test_gates" if key == "go_live" else key): value for key, value in latest.items()}
    return fit_failed({"workspace_id": wid, "agent_name": name, "committed_build": ref is not None,
                       "latest_self_test": _in_words(latest), **({"previous": _in_words(previous)} if previous else {}),
                       "earlier_build": _in_words(earlier),
                       "new_self_test": admission, "current_set": await current_set_view(kernel, principal, wid, own)}, failed_from)


# What one read_agent_quality result may take, in UTF-8 bytes of the JSON the tool
# sends, so the read is never spilled: the tool's own spill limit (`brain.home_tools.QUALITY_RESULT_TOKENS`, 25,000 units of one
# byte, kernel/dispatch/spill.py), less 1,000 for the kernel's data fence around an untrusted result and a margin.
QUALITY_RESULT_BYTES = 24_000


def _result_bytes(result) -> int:
    """The size of a read as `home_tools._answer` sends it."""
    return len(json.dumps({**result, "untrusted": True}, ensure_ascii=False, sort_keys=True).encode("utf-8"))


def _head(entry) -> dict:
    """A case that did not pass by its first line: its place, id, question (`SET_QUESTION_CHARS`), result and gate."""
    question = str(entry.get("question") or "")
    cut = question if len(question) <= SET_QUESTION_CHARS else question[:SET_QUESTION_CHARS] + "..."
    return {key: (cut if key == "question" else entry[key]) for key in ("n", "id", "question", "result", "gate", "confirmed")
            if key in entry}


def fit_failed(result, failed_from=None):
    """Read_agent_quality's
    `latest_self_test.failed_cases` (`brain.failed_cases`, every case that did not pass, whole) as {count, failed, cases[, more]}
    (`failed`: how many of them failed; the others got no grade), within QUALITY_RESULT_BYTES. All of them whole when the read fits.
    When it does not, every case keeps its head (`_head`), the first ones are given whole while the read fits, and `more` says how
    many and how to read the rest (`failed_from`, the place to start from). With `failed_from`, the read is that page alone: the cases
    from there on, whole, while it fits, and always the first of them whole even when it alone is larger (the kernel spills such a
    result to an artifact that read_artifact reads, so a reason is never cut). The status line's three (`not_passing`) are left out
    here: every one of them is in the list."""
    latest = result.get("latest_self_test")
    if not isinstance(latest, dict) or "failed_cases" not in latest:
        return result
    entries = list(latest["failed_cases"])
    latest = {key: value for key, value in latest.items() if key not in ("failed_cases", "not_passing")}
    count, failed = len(entries), sum(entry.get("result") == "failed" for entry in entries)   # the rest got no grade

    def read(cases, more=None):
        listed = {"count": count, "failed": failed, "cases": cases, **({"more": more} if more else {})}
        if failed_from is None:
            return {**result, "latest_self_test": {**latest, "failed_cases": listed}}
        return {"workspace_id": result.get("workspace_id"), "agent_name": result.get("agent_name"),
                "latest_self_test": {"evaluation_id": latest.get("evaluation_id"), "failed_cases": listed}}

    if failed_from is None:
        whole = read(entries)
        if _result_bytes(whole) <= QUALITY_RESULT_BYTES:
            return whole

        def first(shown):
            return (f"{shown} of {count} are given in full here, the rest by their first line only; read_agent_quality with "
                    f"failed_from={shown + 1} gives the full detail of the rest.")
        cases, shown = [_head(entry) for entry in entries], 0
        for index, entry in enumerate(entries):
            trial = [*cases[:index], entry, *cases[index + 1:]]
            if _result_bytes(read(trial, first(index + 1))) > QUALITY_RESULT_BYTES:
                break
            cases, shown = trial, index + 1
        return read(cases, first(shown))
    rest = entries[failed_from - 1:]
    if not rest:
        return read([], f"There are only {count} cases that did not pass in evaluation {latest.get('evaluation_id')}.")

    def page(taken):
        if len(taken) == len(rest):
            return None
        last = taken[-1]["n"]
        return (f"Cases {failed_from} to {last} are given in full here; read_agent_quality with failed_from={last + 1} gives "
                f"the full detail of the rest.")
    taken = rest[:1]
    for entry in rest[1:]:
        if _result_bytes(read([*taken, entry], page([*taken, entry]))) > QUALITY_RESULT_BYTES:
            break
        taken.append(entry)
    return read(taken, page(taken))


def candidate_gate(build=None):
    """What a candidate's retest decides; review 1: naming the build it was made from ("build vN") when that was read."""
    made = "" if build is None else f" of build v{build}"
    return (f"decides no gate: a candidate{made} is not a build; it goes live only once built on a card")


async def _with_diagnosis(products, principal, wid, latest):
    """The platform's own diagnosis of this self-test (`quality_diagnosis`), compact, or {"pending": true} while one is
    due and not recorded yet (the scanner runs it after the report), or the self-test unchanged when none is due."""
    from agentogami.hosts.quality_diagnosis import diagnosis_of
    try:
        store = await asyncio.to_thread(products.owned, principal, wid)
        found = await asyncio.to_thread(diagnosis_of, store, wid, latest.get("evaluation_id"))
    except Exception:   # noqa: BLE001 - a projection: the self-test is shown as before
        _log.warning("the diagnosis is unavailable", exc_info=True)
        return latest
    if found is not None:
        return {**latest, "diagnosis": found.get("diagnosis") or {"refused": found.get("refused")}}
    gate = latest.get("go_live") or {}
    due = (latest.get("phase") == "completed" and gate.get("met") is False and "full_test" not in (gate.get("missed") or ())
           and int((latest.get("totals") or {}).get("failed") or 0) > 0)
    return {**latest, "diagnosis": {"pending": True}} if due else latest


async def _newest_retest(kernel, principal, wid, committed):
    """fix 3: `quality_improvement.newest_retest` for the person's workspace; None when it cannot be read (a projection)."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.hosts.quality_improvement import newest_retest
    from agentogami.kernel.policy import scope_of
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                         subject_id=principal.subject_id)
    try:
        async with kernel.host.units(scope_of(principal)) as uow:
            return await newest_retest(uow.session, scope, committed)
    except Exception:   # noqa: BLE001 - a projection: the build's own self-test is shown as before
        _log.warning("the newest candidate retest is unavailable", exc_info=True)
        return None


# How many cases of the current set read_agent_quality lists, and how much of each
# question. The live sets were 15 to 21 cases; a set holds at most 100 (MAX_SET_CASES), the rest are counted.
SET_CASES_LISTED = 30
SET_QUESTION_CHARS = 100
SET_NOTE = ("Each case's id names it in a change's payload removes (its exact question does too). never_judged marks a case no "
            "test world here lets the judge see: eval_run refuses the set until it is fixed (made-up data from get_sample_world: "
            "source scenario, privacy normal) or removed.")


async def current_set_view(kernel, principal, wid, builds=()):
    """The cases of
    the workspace's current published set as data (id, question, source, privacy, tile, and `never_judged` where no test world
    here lets the set's judge see it, `test_world.never_judged_here`), at most SET_CASES_LISTED, each question bounded. A case the
    deployment withholds as a safety probe shows the words that stand for it (`quality_evaluation.shown_case_name`), never its
    text. None when there is no current set or it cannot be read (a projection: never a guess)."""
    from agentogami.capabilities.quality.models import QualityScope, normalize_case
    from agentogami.hosts.current_set_cases import current_set, current_set_case_versions
    from agentogami.hosts.quality import _current_world
    from agentogami.hosts.test_world import never_judged_here
    from agentogami.kernel.policy import scope_of
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                         subject_id=principal.subject_id)
    try:
        async with kernel.host.units(scope_of(principal)) as uow:
            found = await current_set(uow.session, scope, builds)
            if found is None:
                return None
            cases = [normalize_case(item["case"]) for item in await current_set_case_versions(uow.session, scope, builds)]
            provider = ((found[1].get("settings") or {}).get("judge") or {}).get("provider")
            blocked = ({digest(case) for case in never_judged_here(cases, await _current_world(uow.session, scope, builds), provider)}
                       if provider else set())
            waiting = await _waiting_for_world(uow.session, scope, cases, builds)   
    except Exception:   # noqa: BLE001 - a projection: said as unread
        _log.warning("the current set's cases are unavailable", exc_info=True)
        return None
    shown = []
    for case in cases[:SET_CASES_LISTED]:
        case_id = digest(case)
        shown.append({"id": case_id, "question": shown_question(case), "source": case.source, "privacy": case.privacy,
                      "tile": case.tile, **({"never_judged": True} if case_id in blocked else {}),
                      **({"waits_for_world_approval": True} if case_id in waiting else {})})
    return {"total": len(cases), "never_judged": len(blocked), "cases": shown, "more": max(len(cases) - SET_CASES_LISTED, 0),
            "note": SET_NOTE + (" " + WAITING_NOTE if waiting else ""),
            **({"waits_for_world_approval": len(waiting)} if waiting else {})}


def shown_question(case):
    """A current case's question as read_agent_quality lists it: its first SET_QUESTION_CHARS characters, or the words that
    stand for it when the deployment withholds it as a safety probe or it is a held-out raised case."""
    from agentogami.capabilities.quality.models import is_held_out
    from agentogami.hosts.quality_evaluation import shown_case_name
    from agentogami.hosts.test_world import case_question
    row = {"id": digest(case), "name": case.input, "source": case.source, "expected": case.expected.model_dump(mode="json"),
           **({"held_out": True} if is_held_out(case) else {})}
    name = shown_case_name(row)
    return case_question(case, SET_QUESTION_CHARS) if name == case.input else name


async def current_case_refs(kernel, principal, wid, builds=()):
    """The cases of the workspace's current published set as (id, question), in the order read_agent_quality
    lists them, so a test the brain names by its exact question or its number in that list is resolved to its id here, from the
    workspace's own records. () when there is no current set or it cannot be read (then nothing is resolved)."""
    from agentogami.capabilities.quality.models import QualityScope, normalize_case
    from agentogami.hosts.current_set_cases import current_set, current_set_case_versions
    from agentogami.kernel.policy import scope_of
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                         subject_id=principal.subject_id)
    try:
        async with kernel.host.units(scope_of(principal)) as uow:
            if await current_set(uow.session, scope, builds) is None:
                return ()
            cases = [normalize_case(item["case"]) for item in await current_set_case_versions(uow.session, scope, builds)]
    except Exception:   # noqa: BLE001 - nothing is resolved from a set that cannot be read
        _log.warning("the current set's cases are unavailable", exc_info=True)
        return ()
    # A held-out case is never found by its exact question (no oracle of its words); its id still names it
    from agentogami.capabilities.quality.models import is_held_out
    from agentogami.capabilities.quality.safety import HELD_OUT_NAME
    return tuple((digest(case), HELD_OUT_NAME if is_held_out(case) else case.input) for case in cases)


# What read_agent_quality's note adds while the current set holds cases of recorded real data the current test world may not
# show the judge (the client has not approved it on its card)
WAITING_NOTE = ("waits_for_world_approval marks a case of real data the platform recorded: the self-test leaves it unjudged until "
                "the client approves the test world on its card (publish_quality_change, kind fixture).")


async def _waiting_for_world(session, scope, cases, builds=()):
    """The ids of `cases` of recorded real data that the workspace's current test world may not show the judge, because the
    client has not approved that world's version on its card (`test_world.waits_for_world_approval`)."""
    from agentogami.hosts.build_task import current_fixture_pin
    from agentogami.hosts.test_world import client_approved_world, recorded_real, waits_for_world_approval
    if not any(map(recorded_real, cases)):
        return set()
    pin = await current_fixture_pin(session, scope, builds)
    approved = pin is not None and await client_approved_world(session, scope, pin.version_id, pin.sha256)
    return {digest(case) for case in cases if waits_for_world_approval(case, approved)}


def digest(case):
    from agentogami.capabilities.quality.models import digest as _digest
    return _digest(case)


async def _new_self_test(kernel, principal, wid, ref, latest, products=None):
    """Whether the brain's `eval_run` of the committed build would be admitted, and why not (§3.2, §3.4).

    A projection of the admission rules for the brain's own start, never the admission itself (the Quality tab, a weekly
    check, a new build or a changed set or test world stay allowed): one open self-test per build (Bakery D4a), and BF.4's
    unchanged-build rule, decided by the admission's own predicate (`quality_unchanged.final_report_now`, the one
    `QualityEvaluation._admission` refuses on) over the set and test world an `eval_run` of the committed build would pin."""
    from agentogami.capabilities.quality.models import QualityScope
    from agentogami.contracts import SpecRef
    from agentogami.hosts.build_approval import returned_builds
    from agentogami.hosts.quality_unchanged import final_report_now, refusal_text
    from agentogami.kernel.policy import scope_of
    if not ref:
        return {"admitted": False, "why_not": "the agent has no build yet"}
    if latest and "totals" not in latest:
        return {"admitted": False, "why_not": f"self-test {latest['evaluation_id']} of this build is still running"}
    scope = QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid,
                         subject_id=principal.subject_id)
    try:
        builds = () if products is None else await asyncio.to_thread(returned_builds, products, principal, wid)
        async with kernel.host.units(scope_of(principal)) as uow:
            final = await final_report_now(uow.session, scope, spec_ref=SpecRef.model_validate(ref).model_dump(mode="json"), builds=builds)
    except Exception:   # noqa: BLE001 - a projection: never the reason the result cannot be read
        _log.warning("the self-test admission fact is unavailable", exc_info=True)
        return {"admitted": None, "why_not": "could not be decided here; the start itself decides"}
    if final is not None:
        return {"admitted": False, "why_not": refusal_text(final)}
    if products is not None:
        # live round 3 (review of 03cd893f): the admission also refuses a test world that pins none of the documents the build reads
        # (QualityEvaluation._admission); read from the same stored facts (`world_pin_facts`: the current world, the build's documents)
        from agentogami.hosts import knowledge_scope
        facts = await knowledge_scope.world_pin_facts(kernel, products, principal, wid)
        if facts is None:
            return {"admitted": None, "why_not": "could not be decided here; the start itself decides"}
        if facts[0] == 0 and facts[1]:
            return {"admitted": False, "why_not": knowledge_scope.unpinned_world_text(
                facts[1], head="evaluation: the test world", then=knowledge_scope.WORLD_RECOVERY)}
    return {"admitted": True, "why_not": None}


async def carried_files(kernel, principal, run_id):
    """The names the message box held when this Home run was started, from the event written with its admission."""
    from sqlalchemy import select
    from agentogami.kernel.policy import scope_of
    from agentogami.kernel.runtime.lifecycle import CARRIED_FILES
    from agentogami.kernel.state import tables
    from agentogami.kernel.state.repositories import in_scope
    events = tables.outbox_events
    async with kernel.host.units(scope_of(principal)) as uow:
        payload = (await uow.session.execute(select(events.c.payload).where(
            *in_scope(events, uow.scope), events.c.run_id == run_id, events.c.type == "progress.notice",
            events.c.payload["kind"].astext == CARRIED_FILES).limit(1))).scalar_one_or_none()
    return tuple(payload["names"]) if payload else ()


def carried_files_line(names):
    """What waits in the message box, as one line of the Home block ('' without files). The names are labels from the person's browser
    (`home_conversation.file_label`), so quoted; it says where the files go, not that they were uploaded."""
    if not names:
        return ""
    one, more = len(names) == 1, len(names) - CARRIED_SHOWN
    listed = ", ".join(f'"{name}"' for name in names[:CARRIED_SHOWN]) + (f" and {more} more" if more > 0 else "")
    return (f"\nAttached in the client's message box for the new agent: {listed} ({len(names)} file{'' if one else 's'}). Not readable here; "
            f"{'it goes' if one else 'they go'} to the new agent's conversation with its first message, and the Brain reads "
            f"{'it' if one else 'them'} there.")


async def home_block(kernel, products, authority, principal, run_id):
    """The `## Workspace home` block's text: counts, what the list of agents does and does not show, and, when the plan limits live
    agents, whether a place is free, and the files waiting in this turn's message box (facts, labelled as data). Never an agent's name or case text."""
    from agentogami.hosts.agent_home import home_agents, live_agents_allowed, live_place
    from agentogami.hosts.inbox import read_inbox
    service = _approvals(kernel, authority)
    try:
        inbox = await read_inbox(kernel, products, service, principal)
        agents = (await home_agents(kernel, products, service, principal, inbox=inbox)).agents
    except Exception:   # noqa: BLE001 - a projection: said plainly, never guessed
        _log.warning("workspace home counts unavailable", exc_info=True)
        return "The workspace counts could not be read this turn. Do not state any count; read them with the home tools."
    # Slice 7: one count per status, so the parts add up to the total; two drafts never read as "live 0, being built 0,
    # needing the client 0" and nothing else (the statuses are `home_agents`', each agent has exactly one)
    count = {status: sum(agent.status == status for agent in agents)
             for status in ("draft", "building", "ready", "live", "needs_you", "unavailable")}
    from brain.phases import live_place_fact
    place = None
    try:
        place = live_place(await live_agents_allowed(kernel, principal), agents)
    except Exception:   # noqa: BLE001 - a projection: no fact, never a guess
        _log.warning("the plan's live places are unavailable", exc_info=True)
    try:
        waiting = carried_files_line(await carried_files(kernel, principal, run_id))
    except Exception:   # noqa: BLE001 - an optional fact: logged, never the turn's failure
        _log.warning("the files in the message box are unavailable", exc_info=True)
        waiting = ""
    return (f"This conversation is the client's workspace home: their whole workspace, no single agent.\n"
            f"Agents: {len(agents)} (drafts {count['draft']}, being built {count['building']}, built and not live "
            f"{count['ready']}, live {count['live']}, needing the client {count['needs_you']}, unavailable {count['unavailable']})."
            f"\nInbox: {len(inbox.approvals)} approvals and {len(inbox.questions)} questions waiting."
            + (NEW_OR_EXISTING if agents else "")
            + ("" if place is None else "\n" + live_place_fact(place, home=True))
            + waiting)
