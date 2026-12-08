"""Issue #160, request 4: a refused name says which characters are not allowed.

A spec name (`_SpecName`, `^[A-Za-z0-9._-]+$`) that holds another character is refused without its input, because a
refused field may hold a pasted secret. The refusal now also names up to five DISTINCT characters outside the allowed
set: never an allowed character and never the value, so a secret's letters and digits cannot appear. A control
character is named, never printed, so a refusal cannot carry a forged line. Every other error is word for word what it
was.
"""

from __future__ import annotations

import dataclasses
from typing import Any

import pytest
import yaml
import buildspec_golden_writer as writer
from compose_harness import AGENT_YAML
from pydantic import ValidationError

from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.kernel.compose import load_agent_spec
from agentogami.refusals import refusal_errors

PLAIN = {"include_url": False, "include_context": False, "include_input": False}


def _raw() -> dict[str, Any]:
    return yaml.safe_load(AGENT_YAML.read_text(encoding="utf-8"))


def _error(**changes: Any) -> ValidationError:
    raw = _raw()
    raw.update(changes)
    with pytest.raises(ValidationError) as caught:
        AgentSpec.model_validate(raw)
    return caught.value


def _version_message(value: str) -> str:
    (item,) = [item for item in refusal_errors(_error(version=value)) if item["loc"] == ("version",)]
    return item["msg"]


def test_a_version_with_an_at_sign_names_that_character() -> None:
    message = _version_message("1@2")
    assert message.startswith("String should match pattern '^[A-Za-z0-9._-]+$'")
    assert "'@'" in message
    assert "1" not in message.replace("A-Za-z0-9", "") and "2" not in message.replace("A-Za-z0-9", "")


def test_a_pasted_secret_in_a_name_field_shows_only_its_disallowed_character() -> None:
    message = _version_message("sk-abc@def")
    assert "'@'" in message
    assert "sk" not in message and "abc" not in message and "def" not in message


def test_a_space_is_shown_as_a_space_and_a_non_ascii_letter_as_itself() -> None:
    assert "a space" in _version_message("a b")
    assert "'é'" in _version_message("café")


def test_six_different_bad_characters_name_five_and_say_there_are_more() -> None:
    message = _version_message("1@#$%^&2")
    assert all(f"'{char}'" in message for char in "@#$%^") and "'&'" not in message
    assert "1 more" in message


def test_the_same_bad_character_is_named_once() -> None:
    message = _version_message("a@b@c@")
    assert message.count("'@'") == 1 and "more" not in message


def test_control_characters_and_newlines_are_named_never_printed() -> None:
    message = _version_message("1\n2\r3\t4\x07 ‮")
    assert all(char not in message for char in "\n\r\t\x07 ‮")
    assert "a newline" in message and "a tab" in message


def test_an_empty_name_and_other_errors_are_word_for_word_what_they_were() -> None:
    error = _error(version="")
    assert refusal_errors(error) == error.errors(**PLAIN)
    other = _error(unknown_key=1, models={})
    assert refusal_errors(other) == other.errors(**PLAIN)
    secretish = _error(version="sk-abc@def")
    others = [item for item in refusal_errors(secretish) if item["loc"] != ("version",)]
    assert others == [item for item in secretish.errors(**PLAIN) if item["loc"] != ("version",)]


def test_the_refusal_never_carries_the_input_or_an_allowed_character() -> None:
    error = _error(version="Zq9-secret.value@")
    text = repr(refusal_errors(error))
    assert "secret" not in text and "Zq9" not in text


def test_loading_an_agent_yaml_names_the_character(tmp_path) -> None:
    raw = _raw()
    raw["version"] = "sk-abc@def"
    path = tmp_path / "agent.yaml"
    path.write_text(yaml.safe_dump(raw), encoding="utf-8")
    with pytest.raises(SpecRejected) as caught:
        load_agent_spec(path)
    said = " | ".join(caught.value.report["refusals"])  # type: ignore[index]
    assert "version: String should match pattern" in said and "'@'" in said
    assert "sk-abc" not in said and "def" not in said


def test_compiling_a_build_spec_names_the_character() -> None:
    from agentogami.buildspec_compile import to_agentspec
    from agentogami.buildspec_schema import BuildSpecError

    meta = dataclasses.replace(writer.archetype_meta("probe"), version="sk-abc@def")
    with pytest.raises(BuildSpecError) as caught:
        to_agentspec({"v": 1, "system_prompt": "You help with notes."}, meta)
    said = str(caught.value)
    assert "version: String should match pattern" in said and "'@'" in said
    assert "sk-abc" not in said and "def" not in said


def test_the_designers_refusal_names_the_character() -> None:
    from brain import designer_ops as ops

    said = ops._plain(refusal_errors(_error(version="sk-abc@def")))
    (message,) = [message for where, message in said if where == "version"]
    assert "'@'" in message and "sk-abc" not in message


def test_a_designer_batch_that_names_a_role_badly_is_told_which_character() -> None:
    from agentogami.hosts import brain_designer_ops as engine
    from brain import designer_ops as ops

    base = AgentSpec.model_validate(engine.new_draft("ws_000000000000", model="m:main", max_output_tokens=1000).spec)
    request = ops.OpsRequest.model_validate({"ops": [{
        "op": "set_model", "role": "my role@x", "model": "m:main", "max_output_tokens": 100,
        "evidence": {"kind": "client_words", "text": "a faster model please"}}]})
    with pytest.raises(ops.OpsRefused) as caught:
        engine.apply_ops(base, request, defaults=ops.Defaults(embedding_model="m:embed", embedding_max_output_tokens=1))
    text = str(caught.value.findings)
    assert "a space" in text and "'@'" in text
