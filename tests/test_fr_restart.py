"""HE fix plan F5 (2026-10-05; pack b14 `51999a6618cdbbb2`, topic `persistence_recovery`):
a restart must not lose the agents, the design conversation or a confirmed build.

Found: the platform server started with rehydrate off, so every confirmed agent was gone
after a restart. The brain rebuilt its assistant over ``transcripts/brain.jsonl`` without
loading it, so the designer forgot the conversation. A spec's build-once record answered
any later confirm of the same content, even after a newer version superseded its agent
(confirm A, B, then A again gave A's dead id) or when a restart had left the agent unloaded.

Steps 1a (with the guard), 2 and 3 as corrected in the reflection
(`docs/reports/2026-10-05-he-fix-plan-reflection.md` F5); step 1b, a transcript file per
local agent, stays later (owner decision D3c):
- 1a: ``serve_platform`` turns rehydrate on. In local mode only the platform-bound
  ``transcripts/client.jsonl`` is restored, because restoring rewrites the file and a local
  design may name a file of its own.
- 2: the brain restores its transcript when it rebuilds the workspace assistant.
- 3: the record is used only when it names the current version and agent; that agent is
  rehydrated under the build lock if it is missing.
A call left pending is marked interrupted by ``restore_history`` (no resume, no paid call
at start-up), and the Run console says so in words.

Attack-asserting: a caller's own file is never rewritten, and a confirm never answers
with an agent that is not live.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from clients.brain.test_asgi_brain import brain_api_db, brain_client

from clients.brain.test_asgi_brain import assert_canonical_reopen

_REPO = Path(__file__).resolve().parent.parent
















# -- step 1a ------------------------------------------------------------------------------






# -- step 2 -------------------------------------------------------------------------------

@pytest.mark.postgres
def test_the_designer_remembers_the_conversation_after_a_restart(brain_api_db, brain_client, tmp_path, monkeypatch) -> None:
    assert_canonical_reopen(brain_api_db, brain_client, tmp_path, monkeypatch)


@pytest.mark.postgres
@pytest.mark.slow
def test_a_design_call_left_pending_reads_as_interrupted(pg_schema, brain_client, tmp_path) -> None:
    from clients.brain.test_journeys_stage2 import assert_hard_kill_resume
    assert_hard_kill_resume(pg_schema, brain_client, tmp_path)


# -- step 3 -------------------------------------------------------------------------------



