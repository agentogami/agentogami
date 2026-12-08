"""04.86: the human custody writer grants no generic host namespace DML."""
from pathlib import Path
import pytest
from agentogami.kernel.state.writers import WRITERS
from single_writer_scan import scan_single_writer


def test_credential_row_writer_has_exact_single_table_registration():
    violations = scan_single_writer(Path(__file__).resolve().parents[3], WRITERS)
    assert violations == [], "credential custody requires exact bounded writer registration: " + repr(violations)


@pytest.mark.parametrize("module,statement", [
    ("other", "insert(sealed).values(**values)"),
    ("credential_rows", "update(sealed).values(owner_subject_id='forged')"),
    ("credential_rows", "delete(sealed)"),
    # The one delete custody owns ends a pending pasted key only; the same delete without that filter, or elsewhere, is refused
    ("credential_rows", "def delete_pasted(uow, row):\n    delete(sealed).where(sealed.c.ref == row['ref'])"),
    ("credential_rows", "def delete_other(uow, row):\n    delete(sealed).where(sealed.c.kind == 'pasted')"),
    ("credential_rows", "def delete_pasted(uow, row):\n    delete(sealed).where(sealed.c.kind == 'http')"),
    ("credential_rows", "update(sealed).values(**changes)"),
    ("credential_rows", "insert(tables.runs).values(run_id='forged')"),
    ("credential_rows", "text('UPDATE cap_credentials.sealed SET ciphertext = :value')"),
    # 05.56: a link row changes only by being used or withdrawn, from its own writer only.
    ("other", "insert(invites).values(**values)"),
    ("other", "update(invites).values(revoked_at='now')"),
    ("credential_rows", "update(invites).values(used_at='now')"),
    ("credential_invite_rows", "update(invites).values(expires_at='2099-01-01')"),
    ("credential_invite_rows", "update(invites).values(owner_subject_id='forged')"),
    ("credential_invite_rows", "update(invites).values(ref='other-ref')"),
    ("credential_invite_rows", "update(invites).values(**changes)"),
    ("credential_invite_rows", "delete(invites)"),
    ("credential_invite_rows", "update(sealed).values(revision=5)"),
    ("credential_invite_rows", "text('UPDATE cap_credentials.invites SET used_at = now()')"),
])
def test_credential_writer_rejects_other_modules_owner_changes_and_opaque_sql(tmp_path, module, statement):
    (tmp_path / "agentogami/kernel").mkdir(parents=True)
    writer = tmp_path / ("agentogami/hosts/" + module + ".py")
    writer.parent.mkdir(parents=True)
    writer.write_text("from sqlalchemy import insert, update, delete, text\n"
        "from agentogami.kernel.state import tables\n"
        "from agentogami.hosts.credential_schema import invites, sealed\n" + statement + "\n", encoding="utf-8")
    assert scan_single_writer(tmp_path, WRITERS), "custody never grants this write"


def test_credential_invite_writer_is_registered_with_exactly_its_two_updates_and_one_constructor():
    """The real writer passes (the scan's other, unrelated findings are not this test's business), and its pins are real."""
    violations = scan_single_writer(Path(__file__).resolve().parents[3], WRITERS)
    assert [line for line in violations if "credential" in line] == []
    ok = tmp_scan("update(invites).values(used_at='now')\nupdate(invites).values(revoked_at='now')\n"
                  "def insert_invite(uow, values):\n    insert(invites).values(**values)\n")
    assert ok == [], "the writer's own two updates and its constructor are what the scan allows"


def tmp_scan(source):
    import tempfile
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        (root / "agentogami/kernel").mkdir(parents=True)
        writer = root / "agentogami/hosts/credential_invite_rows.py"
        writer.parent.mkdir(parents=True)
        writer.write_text("from sqlalchemy import insert, update, delete\n"
            "from agentogami.hosts.credential_schema import invites\n" + source, encoding="utf-8")
        return scan_single_writer(root, WRITERS)
