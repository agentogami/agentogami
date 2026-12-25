"""Which test questions a build's card retires, read by the host (`capabilities/quality/build_retire.py` writes them).

The platform itself lists every question that leaves a blank to fill in (`unanswerable_tests`), and never holds a build for one: a list that
cannot be read is empty, and without a card the questions stay.

The Brain only names ids (`brain.build_agent`'s `retire_tests`), of any question of the current test set, whoever wrote it. The question,
the client's words (where it was written from them) and the case version come from the stored case, go into the build's preconditions (so the
approval's digest binds exactly what the card lists) and are read again when the approved build runs."""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.models import QualityScope, digest
from agentogami.capabilities.quality.store import workspace_scope
from agentogami.capabilities.quality.tables import evaluation_jobs, versions
from agentogami.capabilities.quality.transition_card import card_facts
from agentogami.hosts.current_set_cases import current_set
from agentogami.kernel.dispatch.receipt import receipt_parts
from agentogami.kernel.policy import scope_of
from agentogami.kernel.state import tables
from agentogami.kernel.state.repositories import in_scope

NOT_CURRENT = ("brain.build_agent was refused, nothing was asked: retire_tests names {names}, which is no question of the current test set "
               "(read_agent_quality lists its questions by id).")
ONLY_ON_THE_CARD = "the test questions a build retires are confirmed only by the client's approval of the build card that lists them"
# What the Brain reads of the questions with a blank its build retired
BLANK_NOTE = ("Each left a blank such as [item] to fill in, so no answer could pass. Before the self-test it starts, the platform asks its "
              "case writer for new ones from the client's own words.")
CHANGED = "a test question this card retires changed after it was shown; prepare again"
WITH_THE_BUILD = (" waits for the build: the design changed since the last one. Name it in brain.build_agent's retire_tests instead, with "
                  "every other question the new design makes wrong: the client then approves the change and the questions it retires on "
                  "one card. Set apart_from_build true only when the client wants this question gone and no build is coming for it.")
TEST_FIRST = (" would open a card, and the version built in this turn has no self-test yet: the test would wait for the client's answer. "
              "Run the self-test first. If it cannot start, leave the question in the set and tell the client; they can have it taken out in "
              "their next message.")


def quality_scope(principal, wid):
    return QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid, subject_id=principal.subject_id)


async def unanswerable_tests(units, principal, wid) -> list[str]:
    """The ids of the current set's questions that leave a blank to fill in (`client_requests.case_blank`), in the set's order: no answer
    can pass one, and a set from before the check of blanks carries them from build to build. The platform puts them on the build card by
    itself. A question from a customer's own conversation or recorded real data is never one of them: its words are what was said."""
    from agentogami.capabilities.quality.client_requests import case_blank
    from agentogami.hosts.current_set_cases import current_set_case_versions
    async with units(scope_of(principal)) as uow:
        held = await current_set_case_versions(uow.session, quality_scope(principal, wid))
    return [digest(row['case']) for row in held if row['case'].get('source') not in ('feedback', 'real_data') and case_blank(row['case'])]


async def listed_tests(units, principal, wid, ids):
    """([{version_id, sha256, revision, question, quote}] for `ids`, the ids that are no such question now), in the order given. `blank`
    is there, True, for a question that leaves a blank to fill in: the card says so."""
    from agentogami.capabilities.quality.client_requests import case_blank
    scope, wanted = quality_scope(principal, wid), tuple(dict.fromkeys(ids))
    async with units(scope_of(principal)) as uow:
        found = await current_set(uow.session, scope)
        rows = {row.version_id: row for row in (await uow.session.execute(select(versions.c.version_id, versions.c.sha256,
            versions.c.revision, versions.c.state, versions.c.payload).where(*workspace_scope(versions, scope), versions.c.kind == 'case',
            versions.c.version_id.in_(wanted)))).all()}
    held = set() if found is None else {pin.get('version_id') for pin in found[1].get('cases', ())}
    listed, others = [], []
    for item in wanted:
        row = rows.get(item)
        if row is None or item not in held or row.state != 'approved':
            others.append(item)
            continue
        facts = card_facts(row.payload, row.state, 'retired')
        listed.append({'version_id': item, 'sha256': row.sha256, 'revision': row.revision, 'question': facts['question'],
                       'quote': facts.get('quote', ''), **({'blank': True} if case_blank(row.payload) else {})})
    return listed, others


async def built_untested(uow, identity, wid) -> bool:
    """Whether this very run built the version that has no self-test yet, so a card opened now makes the client's test wait for it."""
    ops, jobs = tables.operations, evaluation_jobs
    receipt = (await uow.session.execute(select(ops.c.receipt).where(*in_scope(ops, uow.scope), ops.c.run_id == identity.run_id,
        ops.c.tool == 'brain.build_agent', ops.c.resource_key == f'brain:workspace:{wid}', ops.c.status == 'succeeded')
        .order_by(ops.c.completed_at.desc()).limit(1))).scalar_one_or_none()
    built = (receipt_parts(receipt)[0] or {}).get('spec_ref') if receipt else None
    if not built:
        return False
    return (await uow.session.execute(select(jobs.c.op_id).where(*in_scope(jobs, uow.scope), jobs.c.workspace_id == wid,
        jobs.c.claim['request']['agent_version'] == built).limit(1))).first() is None
