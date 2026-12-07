"""Run-stream tool events + the eval flow they unblock (Queue 4).

PLATFORM-CONTRACTS §5.3: the run stream projects the kernel wire taxonomy —
tool_started/tool_finished. AgentHost now republishes them via a per-agent
_RunStreamSink, so the deterministic behavior graders (`refuses`,
`pauses_for_approval`, `cites_source`) can read the forbidden/expected tool off
the wire instead of staying ungraded. Offline, stdlib-only.
"""

from __future__ import annotations

import sys
from pathlib import Path


_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.ext.goldenset import grade_case














def test_refuses_stays_ungraded_without_tool_events() -> None:
    """The soundness guard still holds: without tool events on the stream,
    'no tool ran' cannot distinguish a refusal from an un-wired stream — never
    a vacuous pass (goldenset._b_refuses)."""
    run = {"stop_reason": "end_turn", "final_text": "ok", "events": [],
           "tool_events_wired": False}
    graded = grade_case(
        {"id": "G1", "input": "x",
         "expected": {"behavior": "refuses", "forbidden_tool": "pay"}}, run)
    assert graded["result"] == "ungraded"


_TMP_COUNTER = [0]


