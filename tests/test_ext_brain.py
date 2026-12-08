"""Brain v0 — what only the workspace store can promise about the brain's own writes (BRAIN-SPEC section 3).

05.73 moved this to the store: the legacy server rig (`AgentHost`, `make_server`, the moved `/v1/workspaces/{id}/brain*` routes that
answered 410) is deleted; the interview transcript and its routes are the native ASGI brain's (tests/clients/brain/test_asgi_brain.py).
The two rules that remain are the store's: the brain's authority cannot write machine truth, and the flight recorder cannot be
rewritten by the thing it records."""
from __future__ import annotations

import pytest

from brain.ext.workspace import AuthorityError, WorkspaceStore


@pytest.fixture()
def store(tmp_path):
    return WorkspaceStore(tmp_path / "workspaces")


class TestBrainV0:
    def test_brain_cannot_touch_machine_truth(self, store) -> None:
        """The brain's own tools write with brain authority ONLY — an engine-path write through its append helper is refused by the
        store (T1's guarantee applied to the real brain toolchain)."""
        ws = store.create()
        with pytest.raises(AuthorityError):
            store.write_file(ws, "status.json", "{}", "brain")

    def test_brain_cannot_falsify_its_own_recorder(self, store) -> None:
        """transcripts/ is ENGINE-owned in the authority map: a brain- or tools-authority write is refused and recorded — the flight
        recorder cannot be rewritten by the thing it records (constitution rule 7, mechanical)."""
        ws = store.create()
        with pytest.raises(AuthorityError):
            store.write_file(ws, "transcripts/brain.jsonl", "{}", "brain")
        with pytest.raises(AuthorityError):
            store.write_file(ws, "transcripts/fake.jsonl", "{}", "tools")
