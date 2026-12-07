"""The words a resumed model reads of a resolved write are the same whether dispatch replays the call (a worker died
inside it, so no result was stored) or the history shows its stored result as its resolution (kernel/runtime/resolved_history)."""
import ast
from pathlib import Path

from agentogami.kernel.runtime.resolved_history import resolution_sentence

ROOT = Path(__file__).resolve().parents[3]


def test_a_persons_and_an_operators_resolution_read_as_theirs_and_never_show_the_evidence():
    assert resolution_sentence("not_applied", {"source": "person", "note": "secret-ish note"}) == (
        "The person recorded this action as not applied; do not repeat it without asking.")
    assert resolution_sentence("applied", {"ticket": "ops-15"}) == (
        "An operator recorded this action as applied; do not repeat it without asking.")
    assert resolution_sentence("compensated", ["not", "a", "mapping"]).startswith("An operator recorded")


def test_dispatch_replay_says_the_same_words():
    source = (ROOT / "agentogami/kernel/dispatch/capability.py").read_text(encoding="utf-8")
    replay = next(node for node in ast.walk(ast.parse(source))
                  if isinstance(node, ast.AsyncFunctionDef) and node.name == "_replay")
    text = ast.unparse(replay)
    assert "f'{who} recorded this action as {said}; do not repeat it without asking.'" in text
    assert "'The person' if isinstance(evidence, Mapping) and evidence.get('source') == 'person' else 'An operator'" in text
