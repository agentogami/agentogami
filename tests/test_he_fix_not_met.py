"""HE fix plan item 9 — "Not met", never "Not met yet" (prompt p9; card: system_prompt_arch).

Found at HEAD: part 3 of the closing summary is headed "Not met yet", and the prompt's
rule about what this build cannot do ("in the present tense; never \"coming\", \"soon\"
or \"in a later version\"") leaves "yet" out; in G7, R1 told the client "Two things this
build can't do yet". "Yet" promises a later build. HE: "the closing summary's \"3. Not
met yet\" becomes \"3. Not met\"; add \"yet\" to the words never used about what this
build cannot do." The rule stays scoped to what this build cannot do: "No default yet" is
a research label the prompt quotes, and stays. p8 renders byte for byte
(``tests/test_brain_p9.py``).
"""

from __future__ import annotations

import re

import pytest

from brain.prompt import render_system_prompt
from tests.legacy_brain_names import names as legacy_tool_names

VERSIONS = ("v0", "v1", "v2", "v3")


def _names(tmp_path, version: str) -> list[str]:
    return legacy_tool_names(version, "p9")


def _render(tmp_path, version: str, prompt_version: str = "p9") -> str:
    return render_system_prompt(stage="design", version=version, prompt_version=prompt_version,
                                tools=_names(tmp_path, version),
                                research="Research pack X is active.")


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.mark.parametrize("version", VERSIONS)
def test_he_acceptance_part_3_is_not_met(tmp_path, version) -> None:
    prompt = _render(tmp_path, version)
    assert "\n3. Not met: " in prompt
    assert "Not met yet" not in prompt


@pytest.mark.parametrize("version", VERSIONS)
def test_yet_joins_the_words_never_used_about_what_this_build_cannot_do(tmp_path,
                                                                        version) -> None:
    prompt = _flat(_render(tmp_path, version))
    assert ('in the present tense; never "coming", "soon", "yet" or "in a later version"'
            in prompt)


@pytest.mark.parametrize("version", VERSIONS)
def test_the_prompt_says_yet_only_in_that_rule_and_the_quoted_research_label(
        tmp_path, version) -> None:
    prompt = _flat(_render(tmp_path, version))
    allowed = ('"yet"', '"No default yet"')
    found = [prompt[max(0, m.start() - 12):m.end() + 2]
             for m in re.finditer(r"\byet\b", prompt, re.IGNORECASE)]
    stray = [f for f in found if not any(a in f for a in allowed)]
    assert not stray, stray


def test_p8_keeps_not_met_yet(tmp_path) -> None:
    prompt = _render(tmp_path, "v0", "p8")
    assert "\n3. Not met yet: " in prompt
    assert '"soon" or "in a later version"' in _flat(prompt)
