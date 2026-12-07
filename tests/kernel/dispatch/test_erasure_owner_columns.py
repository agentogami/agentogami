"""Dispatch's erasure reads three capability tables by name (the module review's finding F6, 2026-10-26).

`kernel/dispatch/erasure.py` declares its own `Table` for `cap_tasks.tasks`, `cap_trg.schedules` and `cap_exec.pr_phases`
(it is the last operation-keyed purge and must find the rows that hold an operation id), because dispatch cannot
import the hosts that own them. No import contract sees that copy, so a host schema change could leave erasure reading a
column that no longer exists, or missing a renamed one, and the purge would fail or leave rows behind. This test keeps
each copy equal to its owner: the same table, the capability's schema, and every column it reads present in the owner's
table with the same type.
"""

from __future__ import annotations

import pytest

from agentogami.hosts.pr_phases import phases
from agentogami.hosts.task_schema import tasks
from agentogami.hosts.trigger_schema import schedules
from agentogami.kernel.dispatch import erasure
from agentogami.kernel.state.namespaces import CAPABILITY_SCHEMAS


@pytest.mark.parametrize(("copy", "owner", "capability"), [
    (erasure._TASK_OPERATIONS, tasks, "tasks"),
    (erasure._TRIGGER_OPERATIONS, schedules, "trg"),
    (erasure._PHASE_OPERATIONS, phases, "exec"),
], ids=["tasks", "schedules", "pr_phases"])
def test_each_table_erasure_reads_matches_its_owner(copy, owner, capability) -> None:
    assert copy.name == owner.name
    assert copy.schema == CAPABILITY_SCHEMAS[capability]
    for column in copy.columns:
        assert column.name in owner.columns, f"{owner.name}.{column.name}: erasure reads a column its owner dropped"
        assert type(column.type) is type(owner.columns[column.name].type), f"{owner.name}.{column.name}: type differs"


def test_the_check_refuses_a_renamed_column() -> None:
    from sqlalchemy import Column, MetaData, Table, Text

    renamed = Table("pr_phases", MetaData(), Column("client_id", Text), Column("operation_id", Text), schema="cap_exec")
    with pytest.raises(AssertionError, match="erasure reads a column its owner dropped"):
        test_each_table_erasure_reads_matches_its_owner(renamed, phases, "exec")
