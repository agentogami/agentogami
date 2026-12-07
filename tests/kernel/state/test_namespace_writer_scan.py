"""04.40 / design8.1: exact schema writer sabotage and opaque SQL refusal."""
from pathlib import Path
import single_writer_scan as scan
from agentogami.kernel.state.writers import WRITERS


def test_namespace_writer_scan_keeps_schema_and_scans_capability_sources(tmp_path):
    (tmp_path/"agentogami/kernel").mkdir(parents=True)
    path=tmp_path/"agentogami/capabilities/tasks/rows.py"; path.parent.mkdir(parents=True)
    path.write_text('from sqlalchemy import text\ntext("UPDATE cap_exec.journal SET state=1")\ntext("UPDATE cap_tasks.tasks SET state=1")\ntext("UPDATE operations SET status=1")\ntext(query)\n',encoding="utf-8",newline="")
    violations=scan.scan_single_writer(tmp_path,WRITERS)
    assert any("cap_exec.journal" in v for v in violations), "schema-qualified capability escape must be reported"
    assert any("operations" in v for v in violations)
    assert any(scan.OPAQUE in v for v in violations)
    assert not any("cap_tasks.tasks" in v for v in violations)


def test_namespace_store_writer_hatch_never_authorizes_opaque_sql(tmp_path):
    path=tmp_path/"agentogami/kernel/state/namespaces.py"; path.parent.mkdir(parents=True)
    path.write_text("from sqlalchemy import text\ntext(query)  # writer-check: capability-store\n",encoding="utf-8",newline="")
    violations=scan.scan_single_writer(tmp_path,WRITERS)
    assert len(violations)==1 and scan.OPAQUE in violations[0], "the scoped Core primitive is never an opaque SQL escape hatch"


def test_namespace_writer_scan_refuses_unregistered_capability_schemas(tmp_path):
    (tmp_path/"agentogami/kernel").mkdir(parents=True)
    path=tmp_path/"agentogami/capabilities/custom/rows.py"; path.parent.mkdir(parents=True)
    path.write_text('from sqlalchemy import Table, MetaData, text\nt = Table("items",MetaData(),schema="cap_custom")\nt.insert()\ntext("UPDATE cap_custom.items SET value=1")\n',encoding="utf-8",newline="")
    violations=scan.scan_single_writer(tmp_path,WRITERS)
    assert len(violations)==2 and all("cap_custom.items" in v and "writer: unknown" in v for v in violations), "unregistered capability schemas have no writer"


def test_rpc_receipt_writer_scan_refuses_other_exec_modules_and_host_sql(tmp_path):
    (tmp_path/'agentogami/kernel').mkdir(parents=True)
    paths = ['agentogami/capabilities/exec/rpc.py', 'agentogami/capabilities/exec/forged.py',
        'agentogami/hosts/forged.py']
    for name in paths:
        path = tmp_path/name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("from sqlalchemy import text\ntext('UPDATE cap_exec.rpc SET result_hash=1')\n",
            encoding='utf-8', newline='')
    violations = scan.scan_single_writer(tmp_path, WRITERS)
    assert len(violations) == 2
    assert all('forged.py' in item and 'cap_exec.rpc' in item for item in violations)
