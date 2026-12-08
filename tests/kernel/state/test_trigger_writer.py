"""04.81: the private occurrence writer has no general host DML authority."""
import pytest
from agentogami.kernel.state.writers import WRITERS
from single_writer_scan import scan_single_writer


def _plant(root, body, filename='trigger_rows.py'):
    (root / 'agentogami/kernel').mkdir(parents=True)
    path = root / 'agentogami/hosts' / filename
    path.parent.mkdir(parents=True)
    path.write_text('from sqlalchemy import insert, update, delete, text\n'
        'from agentogami.hosts.trigger_schema import occurrences, schedules, receipts\n'
        'from agentogami.hosts.task_schema import tasks\n'
        'from agentogami.kernel.state import tables\n' + body + '\n', encoding='utf-8')


def test_trigger_writer_accepts_only_occurrence_constructor_and_mutable_state(tmp_path):
    _plant(tmp_path, "def insert_occurrence(values):\n    insert(occurrences).values(**values)\n"
        "update(occurrences).values(status='admitted', run_id='run')\n"
        "update(occurrences).values(delivery_status='delivered')")
    assert scan_single_writer(tmp_path, WRITERS) == []


@pytest.mark.parametrize('body', [
    "update(occurrences).values(client_id='other')", "update(occurrences).values(tenant_id='other')",
    "update(occurrences).values(schedule_id='other')", "update(occurrences).values(scheduled_for='other')",
    "update(occurrences).values(request_key='other')", "update(occurrences).values(revision=2)",
    "update(occurrences).values(occurrence_id='other')", "update(occurrences).values(**changes)",
    "insert(occurrences).values(**values)", "delete(occurrences)",
    "update(schedules).values(state='active')", "insert(receipts).values(receipt_id='x')",
    "update(tasks).values(state='active')", "insert(tables.runs).values(run_id='x')",
    "text('UPDATE cap_trg.occurrences SET run_id = :value')", "session.execute(sql)",
])
def test_trigger_writer_refuses_frozen_fields_other_tables_and_opaque_sql(tmp_path, body):
    _plant(tmp_path, body)
    assert scan_single_writer(tmp_path, WRITERS)


def test_trigger_writer_privilege_cannot_be_borrowed_by_other_hosts(tmp_path):
    _plant(tmp_path, "update(occurrences).values(status='admitted', run_id='x')", 'other.py')
    assert scan_single_writer(tmp_path, WRITERS)
