"""The older designer (p13) is told, where it writes a designed tool, the facts it otherwise met only as refusals or as a slow
agent (live build par-s2-old4-0801, the lead follow-up use case, 2026-11-27): four proposals of one tool (a missing bad-input
test, workspace files in the manifest, no return annotation), and a tool that took the client's 100-row list as a `str`
argument, so the built agent's model typed the list again on every call (30 s and about 14,600 output tokens a call; median
reply 41 s). Every p13 build in the logs of rounds 1 and 2 typed the data as `str`; the lean designer's builds used `File`.

Each fact is checked against the code that enforces it, so the text cannot drift from the platform."""
from __future__ import annotations

import re

from brain import tool_text


TEXT = tool_text.P13_DESCRIPTIONS["propose_domain_tool"]


def test_the_return_types_named_are_exactly_the_ones_the_purity_rule_accepts():
    from agentogami.hosts.pure_tools import RETURN_TYPES
    named = re.search(r"its return annotated \(-> ([^)]+)\)", TEXT)
    assert named, TEXT
    assert set(re.split(r", | or ", named.group(1))) == set(RETURN_TYPES)


def test_the_formatting_named_is_the_one_the_purity_rule_accepts():
    from agentogami.hosts.pure_tools import impurity
    manifest = {"name": "t", "side_effects": False, "secret_refs": [], "egress": [], "reads": [], "writes": []}
    tests = "def test_x():\n    assert True\n"
    assert "f-strings (not .format)" in TEXT
    assert ".format" in (impurity(manifest, "def t(x: str) -> str:\n    return '{}'.format(x)\n", tests) or "")
    assert impurity(manifest, "def t(x: str) -> str:\n    return f'{x}'\n", tests) is None


def test_the_clients_data_goes_by_reference_and_finished_text_is_placed():
    assert "(export: File)" in TEXT and "(message) when they paste it" in TEXT
    assert "is -> Reply, not str" in TEXT and "never retyped" in TEXT
    # why it matters, in the designer's terms: the agent's model types every argument on every call
    assert "types every argument in full on each call" in TEXT


def test_the_spill_size_named_is_the_designed_tools_result_limit():
    from agentogami.contracts import ToolSpec
    limit = ToolSpec.model_fields["max_result_tokens"].default   # one token is one byte of the result
    assert f"over {limit:,} characters" in TEXT


def test_the_tests_and_manifest_facts_match_the_checks_that_refuse_them():
    """The bad-input test is advice (no name rule), and what the manifest's reads and writes say is not read: code that
    opens a file is what is refused."""
    import pytest
    from agentogami import custom_tools
    from brain.ext.scaffold import ScaffoldError, ScaffoldManifest, check_test_composition
    manifest = ScaffoldManifest.from_dict({"name": "split_leads", "version": 1, "purpose": "p", "side_effects": False,
                                           "secret_refs": [], "egress": [], "dependencies": [], "reads": [], "writes": [],
                                           "traces_to": []})
    assert "at least two" in TEXT and "a case with bad input" in TEXT and "test_rejects_*" not in TEXT
    assert "opens no file" in TEXT and "reads and writes empty" not in TEXT
    happy = "def test_counts():\n    assert True\n"
    with pytest.raises(ScaffoldError, match="at least two tests"):
        check_test_composition(happy, manifest)
    check_test_composition(happy + "\n\ndef test_second():\n    assert True\n", manifest)
    described = {"name": "t", "version": 1, "side_effects": False, "reads": ["rules text passed as argument"]}
    assert custom_tools.declaration_of(described, "def t(x: str) -> str:\n    return x\n", "sha256:" + "0" * 64)
    with pytest.raises(ValueError, match="opens a file"):
        custom_tools.declaration_of(described, "def t(x: str) -> str:\n    return open(x).read()\n", "sha256:" + "0" * 64)


def test_the_frozen_rollback_keeps_its_text():
    assert "File" not in tool_text.P12_DESCRIPTIONS["propose_domain_tool"]
    assert "Reply" not in tool_text.P12_DESCRIPTIONS["propose_domain_tool"]
