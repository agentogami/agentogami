"""P1-02 through the real tool path: dispatch, the task execution scope, TaskSandboxHost and a real container.

Ordinary output that the workspace's credential guard dislikes (a failing assertion that shows a dict with 'password',
`api_key = None`, a DSN) used to make `run_in_sandbox` unknown and stop the run, although the code had already run.
It is stored with the matching lines withheld now, and the operation is what the exit code says.
"""
import hashlib

import pytest

from test_run_code import code_rig
from test_task_mutations import capability_rows, mutate

pytestmark = [pytest.mark.postgres, pytest.mark.docker]

WITHHELD = b"[line withheld: it looked like a credential]"


def sha(data):
    return hashlib.sha256(data).hexdigest()


def stored_outputs(rig):
    return {row["path"].rsplit("/", 1)[-1]: row for row in capability_rows(rig, "files") if row["path"].startswith(".execution/")}


@pytest.mark.parametrize("code,stdout,stderr", [
    ("print(\"AssertionError: assert {'password': 'abc'} == {'password': 'xyz'}\")",
     WITHHELD + b"\n", b""),
    ("import sys; print('ok'); sys.stderr.write('{\"api_key\": null}\\n')", b"ok\n", WITHHELD + b"\n"),
    ("print('postgresql://user:pw123@db.example.com/app'); print('tail')", WITHHELD + b"\ntail\n", b""),
    ("import sys; sys.stdout.buffer.write(b'caf\\xe9\\n')", "caf�\n".encode(), b""),
], ids=["assertion-dict", "stderr-json-null", "dsn", "not-utf8"])
def test_credential_shaped_output_is_stored_masked_and_the_run_is_not_unknown(runtime_db, monkeypatch, tmp_path, code, stdout, stderr):
    rig, authority, task = code_rig(runtime_db, monkeypatch, tmp_path, wall_time=60.0)
    run = mutate(rig, "run_in_sandbox", {"task": task["task_id"], "argv": ["python", "-u", "-c", code], "egress_hosts": []})
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert operation["status"] == "succeeded", (operation["status"], rig.code_errors)
    assert rig.result(run).status.value == "completed" and rig.result(run).unresolved_operations == ()
    files = stored_outputs(rig)
    assert files["stdout.txt"]["sha256"] == sha(stdout) and files["stderr.txt"]["sha256"] == sha(stderr)


def test_a_failing_exit_code_is_still_a_result_not_a_refusal(runtime_db, monkeypatch, tmp_path):
    rig, authority, task = code_rig(runtime_db, monkeypatch, tmp_path, wall_time=60.0)
    code = "import sys; sys.stderr.write('api_key = None\\n'); sys.exit(3)"
    run = mutate(rig, "run_in_sandbox", {"task": task["task_id"], "argv": ["python", "-u", "-c", code], "egress_hosts": []})
    [operation] = runtime_db.rows("operations", "run_id=:r", {"r": run})
    assert operation["status"] == "succeeded" and operation["receipt"]["destination"]["exit_code"] == 3
