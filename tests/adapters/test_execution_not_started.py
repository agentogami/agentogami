"""H2-03: a refusal before the launch intent is a failure with no effect, never an unknown operation.

Every backend error raised before `journal.begin` returned used to reach dispatch as an unknown effect (it only knew
`ExecutionBusy`), which stopped the run. They are `ExecutionNotStarted` now, with the original error as the cause.
From `journal.begin` on, the journal and the recovery rule decide, so those errors stay as they were.
No Docker: the configuration check is answered by the Docker metadata transport of test_execution_staging.
"""
import hashlib
import subprocess

import pytest

from agentogami.contracts import (AuthorityWidening, BlobRef, ExecFile, ExecutionBusy, GovernanceBypass, GuardViolation,
                                Principal, StaleGeneration, StateUnavailable)
from agentogami.testing.db import run_async
from test_execution_docker import PRINCIPAL, REAL_DIGEST, backend, limits, request
from test_execution_staging import metadata_transport, staged_file  # noqa: F401


def refused_run(adapter, **changes):
    changes.setdefault("image_digest", REAL_DIGEST)
    with pytest.raises(Exception) as caught:
        run_async(adapter.run(request(**changes), limits()))
    return caught.value


def assert_not_started(error, cause, journal, tmp_path):
    from agentogami.adapters.execution import ExecutionNotStarted
    assert type(error) is ExecutionNotStarted and isinstance(error, ExecutionBusy)
    assert type(error.__cause__) is cause, repr(error.__cause__)
    assert str(error) == str(error.__cause__)
    assert journal.events == [] and journal.finished == {}  # no launch intent, no result
    assert list(tmp_path.iterdir()) == []  # the staging tree is gone


def test_an_image_that_is_not_approved_is_not_started(tmp_path, metadata_transport):
    adapter, journal, _ = backend(tmp_path)
    error = refused_run(adapter, image_digest="sha256:" + "b" * 64)
    assert_not_started(error, ValueError, journal, tmp_path)
    assert "not approved" in str(error)


def test_docker_configuration_that_is_unavailable_is_not_started(tmp_path, monkeypatch):
    adapter, journal, _ = backend(tmp_path)
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: subprocess.CompletedProcess(argv, 125, b"", b"down"))
    error = refused_run(adapter)
    assert_not_started(error, RuntimeError, journal, tmp_path)
    assert "configuration is unavailable" in str(error)


def test_a_missing_docker_cli_is_not_started(tmp_path):
    adapter, journal, _ = backend(tmp_path, docker=str(tmp_path / "no-such-docker"))
    assert_not_started(refused_run(adapter), FileNotFoundError, journal, tmp_path)


def test_authority_that_changed_before_launch_is_not_started(tmp_path, metadata_transport):
    calls = []

    async def authorize(req):
        calls.append(req)
        return PRINCIPAL if len(calls) == 1 else Principal(client_id="test-client", tenant_id="test-tenant",
            subject_id="someone-else", kind="user", scopes=frozenset())

    adapter, journal, _ = backend(tmp_path, authorize=authorize)
    error = refused_run(adapter)
    assert_not_started(error, PermissionError, journal, tmp_path)
    assert "authority changed before launch" in str(error) and len(calls) == 2


def test_manifest_bytes_that_do_not_match_are_not_started(tmp_path, metadata_transport):
    adapter, journal, _ = backend(tmp_path, data=b"other bytes!!!")
    error = refused_run(adapter, files=(staged_file(),))
    assert_not_started(error, ValueError, journal, tmp_path)
    assert "manifest bytes do not match" in str(error)


def test_an_unreadable_manifest_blob_is_not_started(tmp_path, metadata_transport):
    async def broken(principal, file):
        raise OSError("artifact store unavailable")

    adapter, journal, _ = backend(tmp_path, read_blob=broken)
    assert_not_started(refused_run(adapter, files=(staged_file(),)), OSError, journal, tmp_path)


def test_authority_that_changed_after_the_launch_intent_is_journaled_stays_uncertain(tmp_path, metadata_transport):
    """The intent is durable from `begin`: only the journal and the recovery rule may call this a non-effect."""
    from agentogami.adapters.execution import ExecutionNotStarted
    calls = []

    async def authorize(req):
        calls.append(req)
        return PRINCIPAL if len(calls) < 3 else Principal(client_id="test-client", tenant_id="test-tenant",
            subject_id="someone-else", kind="user", scopes=frozenset())

    adapter, journal, _ = backend(tmp_path, authorize=authorize)
    error = refused_run(adapter)
    assert type(error) is PermissionError and "after journal admission" in str(error), repr(error)
    assert not isinstance(error, ExecutionNotStarted)
    assert [event[0] for event in journal.events] == ["begun"]


def test_a_journal_begin_that_fails_stays_uncertain(tmp_path, metadata_transport):
    """A lost acknowledgement may mean the intent committed: never a no-effect claim."""
    from agentogami.adapters.execution import ExecutionNotStarted

    class LostAck:
        async def begin(self, *args, **kwargs):
            raise RuntimeError("commit acknowledgement lost")

        async def finish(self, *args):
            raise AssertionError("never reached")

        async def result(self, op_id):
            return None

    adapter, _, _ = backend(tmp_path, journal=LostAck())
    error = refused_run(adapter)
    assert type(error) is RuntimeError and not isinstance(error, ExecutionNotStarted)


class Refused(GuardViolation):
    """Shaped like hosts/task_execution.ExecutionRefused: a refusal that carries the model's reason."""
    model_reason = "run_in_sandbox refused: the task has no execution scope."


RUN_DECIDING = [GuardViolation("no dispatch token"), Refused("refused"), StaleGeneration("stale"),
                StateUnavailable(False), StateUnavailable(True), AuthorityWidening("wider"), GovernanceBypass("bypass")]
IDS = ["guard", "refused-with-reason", "stale", "unavailable", "commit-unknown", "widening", "bypass"]


@pytest.mark.parametrize("error", RUN_DECIDING, ids=IDS)
@pytest.mark.parametrize("where", ["first-authorize", "second-authorize", "blob-read"])
def test_the_kernels_own_run_deciding_errors_pass_through_as_themselves(tmp_path, metadata_transport, error, where):
    """Dispatch lets these end or steer the run (capability.py:_PASS_THROUGH). Wrapped as 'not started' the run would
    carry on and the model would read 'try again'. They are raised before the launch intent as well."""
    calls = []

    async def authorize(req):
        calls.append(req)
        if (where, len(calls)) in {("first-authorize", 1), ("second-authorize", 2)}:
            raise error
        return PRINCIPAL

    async def read(principal, file):
        raise error

    adapter, journal, _ = backend(tmp_path, authorize=authorize, read_blob=read)
    caught = refused_run(adapter, files=(staged_file(),))
    assert caught is error, repr(caught)
    assert journal.events == [] and list(tmp_path.iterdir()) == []
