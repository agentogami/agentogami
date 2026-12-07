"""The designer's advice library, the skills of the lean profile p14.

A card is experience, not a procedure: a few sentences of what tends to work and what has bitten us, which the designer may ignore.
These tests keep a later edit from turning a card back into a rule: each card stays within its size, and outside quotations it holds
no command word ("always", "never", "must", "do not", "first ... then"), no numbered step and no checklist. They also hold the
wire-up: p14 pins exactly the cards under skills/advice/, each one listed in the catalog, and the one skill the p14 prompt names
(designing-agent-instructions) is among them. Offline: no model, no database.
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

from agentogami.capabilities.skills.loader import discover_skills, render_catalog
from agentogami.kernel.events.estimate import estimate_tokens_rough
from brain import kernel

ADVICE = kernel.BRAIN_CLIENT / "skills" / "advice"
CARDS = sorted(path.parent.name for path in ADVICE.glob("*/SKILL.md"))
MAP_CARD = "platform-modules"      # the map of the modules may be longer (the brief: card 10 is a map)
MAX_WORDS, MAP_MAX_WORDS = 150, 320
# the catalog of the 14 cards as the gateway estimates it: 699 tokens when the library was written, with a little room
CATALOG_MAX_TOKENS = 760

QUOTED = re.compile(r'"[^"\n]*"|“[^”\n]*”')
COMMAND = re.compile(r"\b(always|never|must|do not|don't)\b", re.IGNORECASE)
FIRST_THEN = re.compile(r"\bfirst\b[^.;:!?]*\bthen\b", re.IGNORECASE)
NUMBERED = re.compile(r"^\s*\d+[.)]\s", re.MULTILINE)
CHECKBOX = re.compile(r"^\s*[-*]\s*\[[ xX]?\]", re.MULTILINE)
INSIDER = re.compile(r"\b(uc\d+\w*|D-\d{3}|pilot_client|outside engineer|head-to-head|baseline)\b", re.IGNORECASE)


def _card(name: str) -> tuple[str, str, str]:
    """(front matter name, description, body) of one card, as the skills loader reads them."""
    raw = (ADVICE / name / "SKILL.md").read_bytes()
    (skill,) = discover_skills(((raw, True),))
    return skill.name, skill.description, skill.body


def test_the_library_holds_the_fourteen_cards_and_p14_pins_exactly_them():
    assert len(CARDS) == 14, CARDS
    assert set(kernel.playbooks_for("p14")) == {f"advice/{name}" for name in CARDS}
    assert len(kernel.playbooks_for("p14")) == len(CARDS)
    names = [_card(name)[0] for name in CARDS]
    assert len(set(names)) == len(names), names
    # the p14 prompt (prompt_p14.py, another builder's) names this skill: the card under that name answers it
    assert "designing-agent-instructions" in names


@pytest.mark.parametrize("name", CARDS)
def test_a_card_is_advice_within_its_size(name):
    _, description, body = _card(name)
    words = len(body.split())
    assert words <= (MAP_MAX_WORDS if name == MAP_CARD else MAX_WORDS), (name, words)
    assert "\n" not in description and len(description) <= 200, description
    for text in (description, body):
        plain = QUOTED.sub("", text)
        assert not COMMAND.findall(plain), (name, COMMAND.findall(plain))
        assert not FIRST_THEN.search(plain), (name, FIRST_THEN.search(plain).group(0))
        assert not NUMBERED.search(plain), (name, "a numbered step")
        assert not CHECKBOX.search(plain), (name, "a checklist")
        # read cold: the designer knows no case code, decision number or study name (those stay in docs/brain-lessons/LEDGER.md)
        assert not INSIDER.findall(text), (name, INSIDER.findall(text))


def test_a_command_word_in_a_card_is_caught():
    """The check itself, on a sentence it must refuse and the same words quoted from a client."""
    for text in ("You must pin it.", "Always test.", "First read the file, then build.", "1. Read the file", "- [ ] tested"):
        plain = QUOTED.sub("", text)
        assert (COMMAND.search(plain) or FIRST_THEN.search(plain) or NUMBERED.search(plain) or CHECKBOX.search(plain)), text
    assert not COMMAND.search(QUOTED.sub("", 'The client wrote "never send on Sundays".'))


def test_the_catalog_lists_every_card_on_one_line_within_its_budget():
    raws = tuple(((ADVICE / name / "SKILL.md").read_bytes(), True) for name in CARDS)
    catalog = render_catalog(discover_skills(raws), designer=True)
    rows = [line for line in catalog.splitlines() if line.strip().startswith("<skill>")]
    assert len(rows) == len(CARDS)
    assert estimate_tokens_rough(catalog) <= CATALOG_MAX_TOKENS, estimate_tokens_rough(catalog)
