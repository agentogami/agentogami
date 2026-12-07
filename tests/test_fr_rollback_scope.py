"""HE fix plan F12 (2026-10-05; pack b14 `51999a6618cdbbb2`, topic `persistence_recovery` R3:
every restore path says what it brings back before it acts): a rollback says what it
restores and what it does not.

Found: a rollback answered with version and agent ids only. The Studio warned that the
conversation would not carry over (false in hosted mode, where the rebuilt agent restores
the shared transcript) and said nothing of workspace files, the memory store, the knowledge
base or effects outside the workspace, none of which goes back.

Now the response (stored with the request id, so a replay carries it) adds ``restored``
(["spec"]), ``not_restored`` (the conversation, workspace files, memory, the knowledge base,
outside effects), ``conversation`` ("carried_over" when hosted, "left_behind" when local,
from the same flag that drives ``restore_history``) and ``file_snapshots`` (".versions/",
where a workspace file's earlier copies are kept). The Studio says the same before the click
and renders the response after it.

Attack-asserting: a rollback never answers without saying what it left as it is.
"""

from __future__ import annotations

import json
from pathlib import Path

_UI = Path(__file__).resolve().parent.parent / "ui"
NOT_RESTORED = ["conversation", "workspace_files", "memory", "knowledge_base",
                "outside_effects"]












def _ops() -> str:
    return (_UI / "src" / "components" / "ops" / "OpsChanges.tsx").read_text(encoding="utf-8")


def test_the_studio_says_it_before_the_click() -> None:
    src = _ops()
    armed = src[src.index("{armed != null && ("):]
    armed = armed[:armed.index("</p>")]
    # a44e2816 (e2e-b M6b) moved the sentence into agent.en.json; the armed paragraph shows it through its key.
    assert 'versions.return.explain' in armed
    explain = json.loads((_UI / "src" / "i18n" / "messages" / "agent.en.json").read_text(encoding="utf-8"))[
        "versions.return.explain"]
    assert "will not carry over" not in explain        # false in hosted mode
    for words in ("workspace files", ".versions", "memory", "knowledge base",
                  "outside the workspace"):
        assert words in explain, words


def test_the_studio_renders_the_response_after_the_click() -> None:
    src = _ops()
    assert "out.not_restored" in src and "out.conversation" in src
    assert 'conversation === "carried_over"' in src
