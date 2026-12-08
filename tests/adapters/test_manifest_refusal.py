"""The sandbox's manifest checks refuse a run whose files it cannot stage, and say why in words the model can act on.

Live run par-s2-p14-0202 (uc22, Stack 2, 2026-11-26): the designer's workbench grew past the operator's 65,536-byte manifest
ceiling (its try transcripts under work/tries/ alone came to 75 KB), and from then on every run_code and test_scaffold was
refused before start. The model read "The sandbox could not start ... Try the call again shortly", retried for four turns and
told the client the platform's sandbox was down; the operator's log said only "did not start: ValueError". A check that
refuses the same files on every retry is not a transient start failure: the refusal names the limit and the files, and the
operator's log says the same. The checks themselves still refuse what they must, before any blob read, staging or journal.
"""
import hashlib

import pytest

from agentogami.contracts import BlobRef, ExecFile, ExecutionBusy
from agentogami.testing.db import run_async
from test_execution_docker import REAL_DIGEST, backend, limits, request


def _file(path, size):
    return ExecFile(path=path, ref=BlobRef(name="b" * 32, sha256=hashlib.sha256(b"").hexdigest(), size=size))


def _refused(tmp_path, files, **options):
    reads = []

    async def read(principal, file):
        reads.append(file)
        return b""
    adapter, journal, _ = backend(tmp_path, read_blob=read, **options)
    with pytest.raises(ExecutionBusy) as caught:
        run_async(adapter.run(request(image_digest=REAL_DIGEST, files=files), limits()))
    assert reads == [] and journal.events == [] and list(tmp_path.iterdir()) == [], "refused before any read or staging"
    return caught.value


def test_files_past_the_ceiling_are_refused_with_the_limit_and_the_largest_files_never_try_again(tmp_path):
    from agentogami.adapters.execution import ExecutionNotStarted
    files = (_file("work/agent/tools/follow_up.py", 14_144), _file("work/tries/1.json", 18_676),
             _file("work/tries/2.json", 16_741), _file("work/tries/3.json", 39_446), _file("work/notes/BUSINESS.md", 1_257))
    error = _refused(tmp_path, files)
    assert isinstance(error, ExecutionNotStarted), "still a proven non-effect for dispatch"
    reason = error.model_reason
    assert reason != ExecutionNotStarted.model_reason
    assert "again shortly" not in reason and "could not start" not in reason, reason
    total = 14_144 + 18_676 + 16_741 + 39_446 + 1_257 + sum(len(f.path) for f in files)
    assert f"{total:,} bytes" in reason and "65,536 bytes" in reason, reason
    # the largest files, largest first, so the model knows what to shrink
    assert reason.index("work/tries/3.json (39,446 bytes)") < reason.index("work/tries/1.json (18,676 bytes)"), reason
    assert "BUSINESS.md" not in reason, "only the largest few are named"
    assert str(tmp_path) not in reason, "no host path"
    # the operator's log line is the error's own text (dispatch logs a refusal's message only when it is the host's words)
    assert str(error) == reason and error.__cause__ is None


@pytest.mark.parametrize("paths, named", [
    (("../escape",), "../escape"), (("x\\y",), "x\\\\y"), (("folder/NUL",), "folder/NUL"),
    (("x", "X"), "'X'"), (("x", "x/child"), "'x/child'"),
])
def test_a_path_the_sandbox_cannot_stage_is_refused_by_name(tmp_path, paths, named):
    from agentogami.adapters.execution import ExecutionNotStarted
    error = _refused(tmp_path, tuple(_file(path, 0) for path in paths))
    assert isinstance(error, ExecutionNotStarted)
    reason = error.model_reason
    assert named in reason and "again shortly" not in reason and "could not start" not in reason, reason
    assert str(error) == reason
