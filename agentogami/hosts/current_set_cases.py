"""05.27 / 05.54 / 04.96: the cases of the workspace's CURRENT set, and only those.

Publishing a set stores each of its cases as an approved version and never retires the version a new set replaced
(retirement is `transition_case`'s, a separate approval). So "every approved case version" holds superseded and dropped
cases too. The one answer to "which cases does this workspace test with now" is the current set pin
(`build_task.current_set_pin`: the approved set whose approving operation is newest, a tie fails closed) and that set
manifest's case pins. The Advanced case list, the editor's next set, the starter questions and the 04.96 coverage report
all read through here, so a superseded or dropped case never counts and never comes back.
"""
from sqlalchemy import select

from agentogami.capabilities.quality.models import digest
from agentogami.capabilities.quality.store import _scope, approved_case_versions
from agentogami.capabilities.quality.tables import versions
from agentogami.hosts.build_task import current_set_pin


async def current_set(conn, scope, builds=()):
    """(the current set pin, its stored manifest payload), or None when no set can be named exactly. `builds`: `build_task._current_pin`'s."""
    pin = await current_set_pin(conn, scope, builds)
    if pin is None:
        return None
    row = (await conn.execute(select(versions.c.payload, versions.c.sha256).where(
        *_scope(versions, scope), versions.c.kind == 'set', versions.c.version_id == pin.version_id,
        versions.c.state == 'approved'))).mappings().first()
    if row is None or digest(row['payload']) != row['sha256']:
        return None
    return pin, row['payload']


async def current_set_case_versions(conn, scope, builds=()):
    """`approved_case_versions`' shape (`{'state', 'case'}`), limited to the current set's still-approved cases.

    Same ownership rule as `approved_case_versions` (it runs first and refuses a foreign owner or an inactive root).
    No current set means no current case: nothing is guessed from the pool.
    """
    approved = await approved_case_versions(conn, scope)
    if not approved:
        return ()
    found = await current_set(conn, scope, builds)
    if found is None:
        return ()
    pinned = {pin['version_id'] for pin in found[1].get('cases', ())}
    return tuple(item for item in approved if digest(item['case']) in pinned)
