"""Which test questions a build's card retires, read by the host (`capabilities/quality/build_retire.py` writes them).

The Brain only names ids (`brain.build_agent`'s `retire_tests`). The question, the client's words and the case version come from the
stored case, go into the build's preconditions (so the approval's digest binds exactly what the card lists) and are read again when the
approved build runs."""
from __future__ import annotations

from sqlalchemy import select

from agentogami.capabilities.quality.models import QualityScope
from agentogami.capabilities.quality.service import CLIENT_REQUEST
from agentogami.capabilities.quality.store import workspace_scope
from agentogami.capabilities.quality.tables import versions
from agentogami.capabilities.quality.transition_card import card_facts
from agentogami.hosts.current_set_cases import current_set
from agentogami.kernel.policy import scope_of

NOT_THEIRS = ("brain.build_agent was refused, nothing was asked: retire_tests names {names}, which is no question of the current test set "
              "written from the client's own words (read_agent_quality lists those with source client_request).")
ONLY_ON_THE_CARD = "the test questions a build retires are confirmed only by the client's approval of the build card that lists them"
CHANGED = "a test question this card retires changed after it was shown; prepare again"
WITH_THE_BUILD = (" was written from the client's words, and the design changed since the last build. Name it in brain.build_agent's "
                  "retire_tests instead: the client then approves the change and the questions it retires on one card. Set "
                  "apart_from_build true only when the client wants this question gone and no build is coming for it.")


def quality_scope(principal, wid):
    return QualityScope(client_id=principal.client_id, tenant_id=principal.tenant_id, workspace_id=wid, subject_id=principal.subject_id)


async def listed_tests(units, principal, wid, ids):
    """([{version_id, sha256, revision, question, quote}] for `ids`, the ids that are no such question now), in the order given."""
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
        if row is None or item not in held or row.state != 'approved' or row.payload.get('source') != CLIENT_REQUEST:
            others.append(item)
            continue
        facts = card_facts(row.payload, row.state, 'retired')
        listed.append({'version_id': item, 'sha256': row.sha256, 'revision': row.revision, 'question': facts['question'],
                       'quote': facts.get('quote', '')})
    return listed, others
