"""Prompt p9, p8 kept (HE fix plan round, 2026-10-05).

The HE fix plan's brain-facing items land in one new prompt version, p9 (the owner's D4:
all fixes, then the one G7 run; HE's add-on: "keep p7 and p8 byte for byte"): F8 (what a
design may set), F11 (the briefing and needs as fenced, capped data), item 7 (the cheap
path out of a refusal), item 9 ("Not met"), A1 (the always-on sentence from the gated
tools) and A2 (planning's plan-first mode is asked, not enforced). Every p9 behaviour is
keyed to the prompt version; p8 renders, describes its tools and answers byte for byte as
at 30229d1, before this round (the confirmation re-run's recordings replay at p8).

Attack-asserting: each forbidden thing REFUSES and writes nothing.
"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from brain.prompt import render_system_prompt
from brain.ext.research import ResearchStore, research_prompt_rule
from brain.ext.workspace import WorkspaceStore
from tests.legacy_brain_names import names as legacy_tool_names

FIX = Path(__file__).resolve().parent / "fixtures" / "research"
B14 = FIX / "pack-b14-budgets.js"          # TEST FIXTURE: the labelled b14 budgets subset
B14_ID = "610e405cf3707e32"
VERSIONS = ("v0", "v1", "v2", "v3")


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _flat(text: str) -> str:
    return " ".join(text.split())


@pytest.fixture()
def platform(tmp_path):
    store = WorkspaceStore(tmp_path / "workspaces")
    rs = ResearchStore(store.root / ".platform")
    rs.copy_in(B14, B14_ID)
    return store, rs


# --------------------------------------------------------------------------- #
# the version, and p8 kept byte for byte (taken at 30229d1, before this round)
# --------------------------------------------------------------------------- #

# render_system_prompt at p8 with the tools each brain version sends and the b14 fixture
# pack active: (stage "understand" with the research rule; stage "design", briefing "B",
# needs "- [S1] n", research "Research snapshot X rule.")
P8_SHA256 = {
    "v0": ("ccf1c88cf7470b532efbb39873d40f820a37dff9ca7cf2658ed0968c21183e0d",
           "3872c32818e13d33438cc07673d64da66c5be625f5bf98bde7940f26687d1dc0"),
    "v1": ("d129edc60ba689b07945d1a2951be4f9284889a0f8acf9c7df97a2c8a07a7220",
           "311fbd8a3b14b8ae0efab1f6769cdaec5606a7e24b42d2862db6660feae7cdba"),
    "v2": ("4334fb3a59c63b3ac73ab5209c2ed55d776bf57c6c1941fbc0b7f3a8dd071b97",
           "74dbf2095b4eb31311e6c2ac88c291ef118cf7529ac656136d42e6597a7fd42c"),
    "v3": ("fca3f4332c96c4b7152d6b4f136e517d25ec1d0ff09c979cc355dcd9b0adbc77",
           "205a519a9436d2cd07585bf6d5430b1710428520bca33c9f1ba480ab794f6f5e"),
}

def test_p9_is_the_current_version_and_p5_to_p8_are_kept() -> None:
    from brain import prompt
    assert prompt.PROMPT_VERSION == "p9"
    assert prompt.PROMPT_VERSIONS == ("p5", "p6", "p7", "p8", "p9")


@pytest.mark.parametrize("version", VERSIONS)
def test_p8_renders_byte_for_byte(platform, version) -> None:
    store, rs = platform
    names = legacy_tool_names(version, "p8", research=True)
    plain, full = P8_SHA256[version]
    assert _sha(render_system_prompt(stage="understand", version=version, prompt_version="p8",
                                     research=research_prompt_rule(rs), tools=names)) == plain
    assert _sha(render_system_prompt(stage="design", version=version, briefing="B",
                                     needs="- [S1] n", research="Research snapshot X rule.",
                                     prompt_version="p8", tools=names)) == full


def test_p9_refuses_to_render_without_the_sent_tools() -> None:
    with pytest.raises(ValueError, match="tools"):
        render_system_prompt(stage="understand", prompt_version="p9")
