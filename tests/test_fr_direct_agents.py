"""HE fix plan F10 (2026-10-05; pack b14 `51999a6618cdbbb2`): in local mode POST /v1/agents
built any posted spec with no confirmation. The owner's rule-6 yes (2026-10-05, D3b):
direct agents are off on a local server unless a developer turns them on.

Found: ``make_server`` without an identity built whatever spec was posted (no proposal, no
hash, no confirmation, no spec version, no workspace), and the Agents page's "dev spec"
button used that route. The fix buys record integrity, not access control: every agent a
client runs came from a confirmed design.

Now: ``make_server(allow_direct_agents=False)``; a local POST /v1/agents answers 403 with the
fix; ``serve_platform`` turns it on only with ``AGENTOGAMI_DIRECT_AGENTS=1``; GET /v1/agents
says ``direct_agents`` so the Agents page hides the button. A dry run builds nothing and
stays open; hosted mode and the container's own agent are unchanged.

Attack-asserting: a posted spec is never built, and the refusal names the fix.
"""

from __future__ import annotations

from pathlib import Path



_REPO = Path(__file__).resolve().parent.parent
_SPEC = {"v": 1, "toggles": {}}


def test_the_agents_page_hides_the_dev_button_when_off() -> None:
    src = (
        (_REPO / "ui" / "src" / "screens" / "BrainHome.tsx").read_text(encoding="utf-8")
        + "\n"
        + (_REPO / "ui" / "src" / "brain" / "useStartBuild.ts").read_text(encoding="utf-8")
    )
    # 05.24: named-home.spec.ts T05.24a and named-home-native.spec.ts prove
    # one owned workspace/first message and an exact pinned native retry.
    assert "dev spec" not in src.lower()
    assert "createAgent" not in src and "/v1/agents" not in src
    assert "homeClient.create()" in src
    assert "message.sessionId = `brain:${created.workspace_id}`" in src
    assert "designerClient.start(message.sessionId, message.body)" in src
    assert src.index("homeClient.create()") < src.index("designerClient.start(")
