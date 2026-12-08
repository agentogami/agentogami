"""item 10 S6.3 (review F2): the single-writer scan's exemption for the host erasure custodians is bounded
by module, by verb AND by table. Synthetic trees in `tmp_path`: a clean custodian is not reported, and each way
of widening the exemption is (the sabotage self-check of T02.13)."""

from __future__ import annotations

from pathlib import Path

import pytest

import single_writer_scan as scan
from agentogami.kernel.state.writers import WRITERS

REPO = Path(__file__).resolve().parents[3]

HEADER = '''
from sqlalchemy import delete, update
from agentogami.hosts.task_schema import tasks, todos
from agentogami.hosts.trigger_schema import schedules
from agentogami.kernel.state import tables
'''

CLEAN = HEADER + '''
async def purge(uow):
    await uow.session.execute(delete(todos))
    await uow.session.execute(delete(tasks))
'''

CASES = {
    "kernel_runs": CLEAN + "\nasync def more(uow):\n    await uow.session.execute(delete(tables.runs))\n",
    "kernel_operations": CLEAN + "\nasync def more(uow):\n    await uow.session.execute(delete(tables.operations))\n",
    "another_capability": CLEAN + "\nasync def more(uow):\n    await uow.session.execute(delete(schedules))\n",
    "opaque_target": CLEAN + "\nasync def more(uow, tbl):\n    await uow.session.execute(delete(tbl))\n",
    "unknown_loop": CLEAN + "\nasync def more(uow, rows):\n    for tbl in rows():\n        await uow.session.execute(delete(tbl))\n",
    "update_beside_deletes": CLEAN + "\nasync def more(uow):\n    await uow.session.execute(update(tasks).values(state='x'))\n",
    "raw_delete": CLEAN + "\nfrom sqlalchemy import text\nasync def more(uow):\n    await uow.session.execute(text('DELETE FROM runs'))\n",
}


def _violations(tmp_path: Path, name: str, source: str) -> list[str]:
    (tmp_path / "agentogami" / "kernel").mkdir(parents=True)
    (tmp_path / "agentogami" / "hosts").mkdir(parents=True)
    (tmp_path / "agentogami" / "hosts" / f"{name}.py").write_text(source)
    return [line for line in scan.scan_single_writer(tmp_path, WRITERS) if f"hosts/{name}.py" in line]


def test_a_clean_custodian_deleting_only_its_own_tables_is_not_reported(tmp_path):
    assert _violations(tmp_path, "task_erasure", CLEAN) == []


@pytest.mark.parametrize("case", sorted(CASES))
def test_every_way_of_widening_the_exemption_is_reported(tmp_path, case):
    assert _violations(tmp_path, "task_erasure", CASES[case]), f"{case} must not be exempt"


def test_the_same_clean_delete_in_an_unlisted_module_is_reported(tmp_path):
    assert _violations(tmp_path, "some_other_erasure", CLEAN), "the exemption names its four modules"


def test_the_real_custodians_are_clean():
    """The tree's own four modules are exempt on exactly their own tables (the rest of the scan has an
    unrelated, older violation in hosts/quality_starter.py that this test does not read)."""
    mine = [line for line in scan.scan_single_writer(REPO, WRITERS)
            if any(f"hosts/{name}.py" in line for name in scan.ERASURE_CUSTODIANS)]
    assert mine == []
    seen = {write.table for write in scan.find_writes(REPO, WRITERS) if write.path.endswith("_erasure.py")
            and "hosts" in write.path}
    assert None not in seen, "a delete the scan cannot name"
    assert set().union(*scan.ERASURE_CUSTODIANS.values()) <= seen, "every allowed table is really deleted"
