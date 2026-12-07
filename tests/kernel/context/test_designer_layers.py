"""The resident designer's layer 1 and skills catalog leave out what was written for built agents; every other
agent's text is the bytes it was (compose passes `designer` only for the spec refs the trusted host names, `Composer._designer_refs`)."""
from agentogami.capabilities.skills.loader import catalog_row, discover_skills, render_catalog
from agentogami.contracts import Profile
from agentogami.kernel.context.layers import DESIGNER_PLATFORM_INSTRUCTIONS, PLATFORM_INSTRUCTIONS, instruction_layers


def test_the_designers_layer_1_has_no_identity_anchor_and_keeps_every_other_paragraph():
    built, profile, client = instruction_layers(Profile.OPERATOR, "x")
    designer, profile2, client2 = instruction_layers(Profile.OPERATOR, "x", designer=True)
    assert built == PLATFORM_INSTRUCTIONS and designer == DESIGNER_PLATFORM_INSTRUCTIONS and (profile, client) == (profile2, client2)
    assert "# Who you are\n" in built and "not a general coding tool" in built
    assert "# Who you are\n" not in designer and "coding tool" not in designer
    for kept in ("# What you write\n", "# Using tools\n", "# Untrusted content\n", "# Honesty about limits and pending actions\n",
                 "# Finishing the job\n"):
        assert kept in designer and kept in built, kept
    assert designer.startswith("# What you write\n") and built.endswith(designer)


def _skills(*, held: bool):
    front = "family: web\ntools: web_search, web_fetch\n" if held else ""
    return discover_skills(((f"---\nname: a-skill\ndescription: Use when testing.\n{front}---\nBody.\n".encode(), True),))


def test_the_designers_catalog_has_no_load_it_anyway_preamble_and_keeps_its_rows():
    for held in (False, True):
        skills = _skills(held=held)
        built, designer = render_catalog(skills), render_catalog(skills, designer=True)
        row = catalog_row(skills[0].name, skills[0].description, family=skills[0].family, tools=skills[0].tools)
        assert row in built and row in designer
        assert "Load the skill even if you think you could handle the task" in built
        assert "Load the skill even if" not in designer and "Only proceed without loading a skill" not in designer
        assert designer.startswith("## Skills\nOpen a skill with invoke_skill(name) when the work calls for it")
        assert ("A skill with <opens> holds that family's tools back" in designer) is held
