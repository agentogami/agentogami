"""04.42 bounded host writer: starter rows never grant general DML authority."""
from pathlib import Path
import pytest
from agentogami.kernel.state.writers import WRITERS
from single_writer_scan import scan_single_writer


@pytest.mark.parametrize("body", [
    "update(tasks).values(objective='substituted')",
    "update(tasks).values(**changes)",
    "delete(tasks)",
    "insert(tables.runs).values(run_id='forged')",
    "update(starts).values(fingerprint='substituted')",
    "text('UPDATE cap_tasks.tasks SET objective = :value')",
])
def test_task_starter_writer_refuses_unapproved_columns_and_kernel_dml(tmp_path, body):
    (tmp_path / "agentogami/kernel").mkdir(parents=True)
    writer = tmp_path / "agentogami/hosts/task_starter_rows.py"
    writer.parent.mkdir(parents=True)
    writer.write_text("from sqlalchemy import insert, update, delete, text\n"
        "from agentogami.kernel.state import tables\n"
        "from agentogami.hosts.task_schema import tasks\n"
        "from agentogami.hosts.task_start_schema import starts\n" + body + "\n", encoding="utf-8")
    assert scan_single_writer(tmp_path, WRITERS), "private starter ownership must not authorize this write"


def test_task_starter_writer_is_the_only_host_capability_writer(tmp_path):
    (tmp_path / "agentogami/kernel").mkdir(parents=True)
    writer = tmp_path / "agentogami/hosts/other.py"
    writer.parent.mkdir(parents=True)
    writer.write_text("from sqlalchemy import update\nfrom agentogami.hosts.task_schema import tasks\n"
                      "update(tasks).values(state='active', revision=1)\n", encoding="utf-8")
    assert scan_single_writer(tmp_path, WRITERS), "another host cannot borrow starter row ownership"


def test_task_starter_real_host_writes_stay_bounded():
    assert scan_single_writer(Path(__file__).resolve().parents[3], WRITERS) == []
