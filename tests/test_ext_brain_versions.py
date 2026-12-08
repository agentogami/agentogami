"""Brain version ladder — BRAIN-SPEC §9.6, the legacy prompt side.

v0 (Build only) → v1 (+ Intake + Verify) → v2 (+ Connections + scaffold). What stays here is what the legacy prompts (p6 to p8)
say for each version, rendered against the tool lists each version sent (`tests/legacy_brain_names.py`).

05.74 retired the tool-behaviour half with the legacy factory (`make_brain_tools`, no production caller); each retired test and the
native test that covers its behaviour:
- v0/v1/v2 exact tool sets: tests/clients/test_brain_client.py::test_brain_tools_have_governed_write_classes and
  tests/hosts/test_brain_census_classes.py::test_designer_tool_census_classes (the brain's real inventory and classes);
- no brain tool accepts a credential value: tests/capabilities/test_brain_native_tools.py::test_no_native_brain_tool_takes_a_secret_value;
- record_connection_need writes no credential: tests/capabilities/test_brain_connection_actions.py
  (test_connection_actions_declare_bounded_secret_free_native_arguments);
- propose_domain_tool scaffolds but never registers, and refuses unsafe code: tests/hosts/test_brain_intake_tools_native.py::
  test_propose_domain_tool_scaffolds_through_the_static_checks_and_versions_are_immutable;
- run_agent_test defers / runs the injected runner: tests/hosts/test_quality_evaluation_native.py (eval_run and run_agent_test).
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from brain.prompt import render_system_prompt
from tests.legacy_brain_names import names


def test_prompt_block_matches_version() -> None:
    v0 = render_system_prompt(stage="understand", version="v0", prompt_version="p7")
    v1 = render_system_prompt(stage="understand", version="v1", prompt_version="p7")
    v2 = render_system_prompt(stage="understand", version="v2", prompt_version="p7")
    assert "version (v0)" in v0 and "version (v1)" not in v0
    assert "Intake" in v1 and "NOT in this version" in v1           # p7 (honesty round)
    assert "STILL NOT available" in render_system_prompt(            # p6, kept
        stage="understand", version="v1", prompt_version="p6")
    assert "record_connection_need" in v2
    # the v0 default is unchanged (no version kwarg == v0):
    assert render_system_prompt(stage="understand", prompt_version="p7") == v0


def test_p8_states_each_version_from_the_tools_it_sends() -> None:
    # p8 (next round): no hand-written version paragraph; the tool list and the
    # cannot-list come from the sent tools (system_prompt_arch R3; test_brain_p8.py)
    sent = {v: sorted(names(v)) for v in ("v0", "v1", "v2")}
    p8 = {v: " ".join(render_system_prompt(stage="understand", version=v,
                                           tools=sent[v]).split()) for v in sent}
    assert "ingest_document" not in p8["v0"] and "load documents or websites" in p8["v0"]
    assert "ingest_document" in p8["v1"] and "take a file upload" in p8["v1"]
    assert "record_connection_need" in p8["v2"] and "record_connection_need" not in p8["v1"]
    assert render_system_prompt(stage="understand", tools=sent["v0"]) == \
        render_system_prompt(stage="understand", version="v0", tools=sent["v0"])
