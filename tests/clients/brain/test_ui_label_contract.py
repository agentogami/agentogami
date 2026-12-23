"""The brain names only screens and buttons that exist in Studio.

Owner, production 2026-11-05: the brain told the client to use "the review card" (Studio's panel is titled "Review your agent"),
"the run console" (the tab is "Try & runs", under More), to "try it first there" on a panel that has no try, and to press
"Continue with the designer" when that button was not shown. Every UI label the brain quotes in its prompt, its tool texts and its
facts must be one of Studio's own English labels (ui/src/i18n/messages/*.en.json), each "English" ("Persian") pair must be one
message in both languages, and the names of screens that do not exist must not come back. Offline: reads the files and renders
the static prompt; no model.
"""
from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from brain import kernel, prompt

REPO = Path(__file__).resolve().parents[3]
BRAIN = REPO / "clients" / "brain"
MESSAGES = REPO / "ui" / "src" / "i18n" / "messages"
# The brain's own texts that reach the model: the prompt, the tool descriptions and hints, the build facts, the status line, the
# playbooks it loads.
SOURCES = [BRAIN / "src" / "brain" / name for name in
           ("prompt.py", "tool_text.py", "facts.py", "phases.py", "connection_tools.py", "designer_ops.py")]
SKILLS = sorted((BRAIN / "skills").glob("*/SKILL.md"))
# Each Studio label the brain names (unquoted ones too), and the message it must match.
# "Try & runs" is no place in Studio any more (the try card in Talk), and no brain text names it.
LABELS = ("Continue with Brain", "Run the self-test again", "Review your agent", "More", "Quality",
          "Go live", "Skip",   # "Accept the risk" and "Try one more version" are no Studio labels any more
          "Who it serves", "Act with approvals")   # TD-1 review M-3: the build card's labels shaping-the-draft names
FORBIDDEN = ("review card", "run console", "try it first there", "or tell you.")


def _messages(lang: str) -> dict[str, str]:
    found: dict[str, str] = {}
    for path in sorted(MESSAGES.glob(f"*{lang}.json")):
        if path.name == f"{lang}.json" or path.name.endswith(f".{lang}.json"):
            found.update(json.loads(path.read_text(encoding="utf-8")))
    return found


def _is_label(text: str, values) -> bool:
    """A label is a message's whole text, or its leading words before a placeholder ("Accept the risk of {gates} failing")."""
    return any(value == text or (value.startswith(text + " ") and "{" in value[len(text):]) for value in values)


def _flat(text: str) -> str:
    """Source text as the model reads it: Python's adjacent string pieces joined, escaped newlines and wraps folded to spaces."""
    text = re.sub(r'"\s*\n\s*"', "", text)
    text = text.replace("\\n", " ")
    return " ".join(text.split())


def _current(path: Path) -> str:
    """The source, less what only the frozen prompt versions render: facts.py's `cannot_lines` feeds only the p5-p10 prompt
    (prompt.py), whose p7 and p8 renders are pinned byte for byte (tests/test_brain_p8.py, tests/test_brain_p9.py)."""
    text = path.read_text(encoding="utf-8")
    if path.name == "facts.py":
        start = text.index("def cannot_lines(")
        end = text.index("\ndef ", start + 1)
        text = text[:start] + text[end:]
    return text


def _brain_texts() -> dict[str, str]:
    texts = {path.name: _flat(_current(path)) for path in SOURCES}
    texts.update({f"skills/{path.parent.name}": _flat(path.read_text(encoding="utf-8")) for path in SKILLS})
    texts["rendered p11 prompt"] = _flat(prompt.render_static_prompt(prompt_version="p11", tools=kernel.prompt_tool_names()))
    texts["rendered p12 prompt"] = _flat(prompt.render_static_prompt(prompt_version="p12", tools=kernel.prompt_tool_names()))
    texts["agent.yaml"] = _flat((BRAIN / "agent.yaml").read_text(encoding="utf-8"))
    return texts


@pytest.mark.parametrize("label", LABELS)
def test_every_label_the_brain_names_is_a_studio_label_and_is_named(label):
    assert _is_label(label, _messages("en").values()), f"{label!r} is not one of Studio's English labels"
    assert any(label in text for text in _brain_texts().values()), f"{label!r} is no longer named: drop it from LABELS"


def test_every_quoted_english_and_persian_pair_is_one_studio_message():
    """`"English" ("Persian")` in the prompt names a button or a hand-off in both languages: both are the same message's text."""
    core = _brain_texts()["rendered p11 prompt"]
    pairs = re.findall(r'"([^"]+)" \("([^"]+)"\)', core)
    assert len(pairs) >= 3, pairs
    en, fa = _messages("en"), _messages("fa")
    for english, persian in pairs:
        keys = [key for key, value in en.items() if value == english]
        assert keys, f"{english!r} is not a Studio label"
        assert any(fa.get(key) == persian for key in keys), f"{persian!r} is not the Persian of {english!r} ({keys})"


def test_rf23_the_p12_texts_name_studio_labels_in_both_languages_as_one_message():
    """RF-23: p12's tool additions and the after-a-self-test playbook (the Next moves are gone) quote Studio's labels as
    p11's prose did, "English" ("Persian"): each pair is one Studio message (the host does not know the client's UI language)."""
    from brain import tool_text
    texts = [_flat(value) for value in (*tool_text.P12_ADDITIONS.values(), *tool_text.P12_DESCRIPTIONS.values())]   # TD-1: and p12's descriptions
    for name in ("after-a-self-test", tool_text.READING_PLAYBOOK, tool_text.DRAFT_PLAYBOOK):   # TD-1: and its two playbooks
        texts.append(_flat((BRAIN / "skills" / name / "SKILL.md").read_text(encoding="utf-8")))
    pairs = [pair for text in texts for pair in re.findall(r'"([^"]+)" \("([^"]+)"\)', text)]
    assert {english for english, _ in pairs} >= {"Run the self-test again", "Continue with Brain"}, pairs
    en, fa = _messages("en"), _messages("fa")
    for english, persian in pairs:
        keys = [key for key, value in en.items() if value == english]
        assert keys, f"{english!r} is not a Studio label"
        assert any(fa.get(key) == persian for key in keys), f"{persian!r} is not the Persian of {english!r} ({keys})"
    # The places they name are Studio's own (agentogami/hosts/place_names.py, tests/hosts/test_place_names.py)
    for label in ("the Go live card in Talk", "the Test report in Talk", '"Who it serves"', '"Act with approvals"'):
        assert any(label in text for text in texts), label


# Studio has no "Accept the risk" button and no "Try one more version" card any more. The live packs
# (p13, p13l and p14: their prompts, tool texts, playbooks, cards, the status line and the facts block) never name them. The frozen
# rollback packs p11 and p12 keep their text byte for byte (their prompts are pinned by hash; p11's still offers "Accept the risk"),
# so the rendered p11 and p12 prompts and the source that holds them (prompt.py's p11 and p12 cores) are exempt here.
GONE = ("Accept the risk", "Try one more version")


def _live_texts() -> dict[str, str]:
    from brain.prompt_p14 import p14_static
    texts = {name: text for name, text in _brain_texts().items() if name not in ("rendered p11 prompt", "rendered p12 prompt",
                                                                                  "prompt.py")}
    texts["rendered p13 prompt"] = _flat(prompt.render_static_prompt(prompt_version="p13", tools=kernel.prompt_tool_names()))
    texts["rendered p14 prompt"] = _flat(p14_static())
    texts.update({f"skills/{path.parent.parent.name}/{path.parent.name}": _flat(path.read_text(encoding="utf-8"))
                  for path in sorted((BRAIN / "skills").glob("*/*/SKILL.md"))})
    for name in ("agent.p13l.yaml", "agent.p14.yaml"):
        texts[name] = _flat((BRAIN / "rollback" / name).read_text(encoding="utf-8"))
    return texts


@pytest.mark.parametrize("label", GONE)
def test_d780_the_live_packs_never_name_a_studio_control_that_is_gone(label):
    found = [where for where, text in _live_texts().items() if label in text]
    assert not found, (label, found)


# prompt.py's source also holds the frozen p5-p8 renders, which keep their old words byte for byte (tests/test_brain_p8.py,
# tests/test_brain_p9.py: recorded runs replay at p8). The current version is checked where it is read: the rendered p11 prompt and
# agent.yaml; every other source is checked whole.
FROZEN_SOURCES = ("prompt.py",)


@pytest.mark.parametrize("name", FORBIDDEN)
def test_the_screens_that_do_not_exist_are_never_named(name):
    found = [where for where, text in _brain_texts().items() if name in text and where not in FROZEN_SOURCES]
    assert not found, (name, found)


def test_the_planted_old_names_are_caught():
    """Plant: the old sentences, as the brain read them before fail the checks above."""
    old = _flat('asking: "You can go live from the review card, or try it first there."\n'
                '"tries it in the "\n    "run console"')
    assert all(name in old for name in FORBIDDEN[:3])
    assert not _is_label("Review card", _messages("en").values())


def test_go_live_credential_refusals_name_studio_buttons():
    """A Go live refused for a credential tells the person which button to press (their card and the Brain both show the
    sentence); each name is the whole English label of a Studio message ("Start" alone is none)."""
    source = (REPO / "agentogami" / "hosts" / "golive_credentials.py").read_text(encoding="utf-8")
    text = " ".join(re.sub(r"'\s*\n\s*f?'", "", source).split())   # the sentences' wrapped pieces joined
    named = set(re.findall(r"\b(?:press|click) ([A-Z][a-z]+(?: (?:in|live|again))?)", text))
    assert "Go live" in named, named
    assert not named - set(_messages("en").values()), f"not Studio labels: {named - set(_messages('en').values())}"
