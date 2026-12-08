"""03.09 repair: revision history can repeat content; compose still deduplicates under its lock."""

from datetime import datetime, timezone

import pytest
from sqlalchemy import insert, select
from sqlalchemy.exc import IntegrityError

from agentogami.contracts import PolicySpec, Scope
from agentogami.kernel.policy.content import policy_content, policy_hash
from agentogami.kernel.policy.revisions import record_revision, revision_of
from agentogami.kernel.state import SqlUnitOfWorkFactory, tables
from test_state_migration_0002 import _alembic_upgrade, _script

pytestmark = pytest.mark.postgres
AT = datetime(2026, 10, 12, 9, tzinfo=timezone.utc)


def history_row(revision):
    return dict(client_id="history-client", tenant_id="*", revision=revision,
                content_hash=policy_hash(PolicySpec()), content=policy_content(PolicySpec()),
                author="operator", effective_at=AT)


def test_policy_history_upgrade_preserves_rows_and_allows_reengagement(empty_state_db):
    db = empty_state_db
    _alembic_upgrade(db, "0002")
    db.insert(tables.policy_revisions, history_row(1))
    before = db.execute(select(tables.policy_revisions))
    _alembic_upgrade(db, "head")
    assert db.execute(select(tables.policy_revisions)) == before
    db.insert(tables.policy_revisions, history_row(2))
    assert db.execute(select(tables.policy_revisions.c.revision).order_by(tables.policy_revisions.c.revision)) == [(1,), (2,)]
    with pytest.raises(IntegrityError) as refused:
        db.insert(tables.policy_revisions, {**history_row(2), "content_hash": "0" * 64})
    assert refused.value.orig.diag.constraint_name == "pk_policy_revisions"
    revision = _script().get_revision("0003")
    assert revision.down_revision == "0002" and not hasattr(revision.module, "downgrade")


def test_policy_hash_lookup_keeps_earliest_publication_and_compose_dedupe(state_db):
    # Physical insertion order is deliberately opposite revision order.
    state_db.insert(tables.policy_revisions, history_row(2))
    state_db.insert(tables.policy_revisions, history_row(1))

    async def check(engine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope(client_id="history-client", tenant_id="t1")) as uow:
            found = await revision_of(uow, "history-client", PolicySpec())
            assert found.revision == 1
            assert await record_revision(uow, "history-client", PolicySpec(), author="compose", effective_at=AT) == found

    state_db.run(check)
    assert state_db.execute(select(tables.policy_revisions.c.revision).order_by(tables.policy_revisions.c.revision)) == [(1,), (2,)]
