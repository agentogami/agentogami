"""A typed answer: the check of an answer against the JSON Schema its agent names (`AgentSpec.output`, `OutputSpec`).

One rule, read in two places. The kernel's output check (`kernel/context/typed_answer.py`) reads every text answer of a typed
agent before the SDK takes it, and sends a wrong one back to the model within the run's output retries; runtime's end of a
run reads the stored answer once more after redaction (`kernel/runtime/lifecycle.py`). Events sits below both.

- **What is read as a JSON answer** (`object_text`): text that starts with `{` once its outer spaces are off, or text that
  is one fenced block (```` ``` ```` or ```` ```json ````) holding such text. Any other text is not: it passes when
  `always` is false (the agent may ask, refuse or greet) and goes back to the model when it is true.
- **What is stored**: the bare JSON text, without the fence or the spaces around it, exactly as the model wrote it. The run's
  result stays a string, so every reader sees text as before.
- **What the model is told**: each problem where it is (`$.lines[0].total`) and which rule of the schema it breaks, never the
  value it wrote; at most `ERRORS_SHOWN` of them, in at most `RETRY_CHARS` characters (`retry_text`).

The schema is validated with `jsonschema`'s Draft 2020-12 validator and its format checker. It names no other document
(`contracts.OutputSpec` refuses `$schema`, `$id` and a `$ref` that leaves it), so no reference is ever fetched.

Benchmark: pydantic-ai's own structured output sends a model's invalid JSON back as a retry prompt that lists the
validation errors (`_output.py:_make_retry_prompt`), which is the shape kept here; its errors carry the input value, which
ours leave out. Not taken: an output tool with strict mode or a forced tool choice (the model would have to invent a value
for a field that is truly absent, and could no longer ask or refuse in text).
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from functools import lru_cache
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from agentogami.contracts import OutputSpec
from agentogami.kernel.events.registry import OUTPUT_INVALID

__all__ = ["ERRORS_SHOWN", "NOT_AN_OBJECT", "RETRY_CHARS", "Checked", "OutputInvalid", "check_answer", "object_text",
           "retry_text", "schema_problems"]

# docs/REFERENCE-PARAMETERS.md, "A typed answer": how many of an answer's problems the retry prompt lists, and its length.
ERRORS_SHOWN = 5
RETRY_CHARS = 1_000
_PATH_CHARS = 120   # one problem's place, cut: a key the model invented may be long

NOT_AN_OBJECT = "the answer is not one JSON object"

# One fenced block and nothing else: ``` or ```json, the body, the closing fence.
_FENCED = re.compile(r"\A```(?:json|JSON)?[ \t]*\r?\n(?P<body>.*?)\r?\n?```\Z", re.DOTALL)


class OutputInvalid(Exception):
    """A typed agent's answer did not match its schema once the run's output retries were spent, or no longer matched it
    after redaction. The run fails with the registry's `output_invalid` (runtime reads `run_failure_reason` by name) and no
    answer is stored. The message names no value of the answer."""

    run_failure_reason = OUTPUT_INVALID

    def __init__(self) -> None:
        super().__init__("the answer did not match the agent's answer schema")


@dataclass(frozen=True)
class Checked:
    """`check_answer`'s finding: `text`, the answer to keep (the bare JSON text when it was read as one), and `problems`, each
    in words without a value; none means the answer may stand."""

    text: str
    problems: tuple[str, ...] = ()


def object_text(text: str) -> str | None:
    """The bare JSON text of an answer that is read as a JSON answer (see the module docstring), else None."""
    stripped = text.strip()
    fenced = _FENCED.match(stripped)
    if fenced is not None:
        stripped = fenced.group("body").strip()
    return stripped if stripped.startswith("{") else None


def _no_constant(name: str) -> Any:
    raise ValueError(f"{name} is not JSON")


@lru_cache(maxsize=64)
def _validator(schema: str) -> Draft202012Validator:
    """The validator of one schema, by its canonical JSON (a spec's schema is compiled once per process)."""
    return Draft202012Validator(json.loads(schema), format_checker=Draft202012Validator.FORMAT_CHECKER)


def _where(error: ValidationError) -> str:
    place = "$" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path)
    return place if len(place) <= _PATH_CHARS else place[:_PATH_CHARS] + "..."


def _scalar(value: Any) -> str:
    """A rule's own value from the schema (never the answer's), when it is short enough to say."""
    text = json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 80 else text[:80] + "..."


def _broken(error: ValidationError) -> str:
    """Which rule of the schema `error` breaks, in words from the schema alone."""
    rule, wanted = error.validator, error.validator_value
    if rule == "required" and isinstance(error.instance, Mapping):
        missing = [name for name in wanted if name not in error.instance]
        return "is missing " + ", ".join(_scalar(name) for name in missing)
    if rule == "type":
        return f"must be of type {_scalar(wanted)}"
    if rule == "enum":
        return "must be one of the values the schema lists"
    if rule == "const":
        return "must be the value the schema gives"
    if rule in ("additionalProperties", "unevaluatedProperties"):
        return "has a property the schema does not allow"
    if rule == "format":
        return f"must be in the format {_scalar(wanted)}"
    if isinstance(wanted, (str, int, float, bool)) or wanted is None:
        return f"breaks the schema's `{rule}` rule ({_scalar(wanted)})"
    return f"breaks the schema's `{rule}` rule"


def _plain_schema(spec: OutputSpec) -> dict:
    """The schema as plain dicts and lists. The contract keeps it frozen (read-only mappings, tuples) and thaws it when it
    serializes, so the contract's own dump is the public way to the plain value; the validator needs plain types."""
    return spec.model_dump(by_alias=True)["schema"]


def schema_problems(spec: OutputSpec) -> tuple[str, ...]:
    """Where `spec`'s schema is not a valid Draft 2020-12 JSON Schema (its meta-schema), in words without a value; `()` when it
    is. `compose.validate` refuses such a spec, so the output check never compiles one."""
    meta = Draft202012Validator(Draft202012Validator.META_SCHEMA)
    found = []
    for error in meta.iter_errors(_plain_schema(spec)):
        place = "schema" + "".join(f"[{part}]" if isinstance(part, int) else f".{part}" for part in error.absolute_path)
        found.append(f"{place[:_PATH_CHARS]} breaks the JSON Schema rule `{error.validator}`")
        if len(found) >= ERRORS_SHOWN:
            break
    return tuple(found)


def check_answer(spec: OutputSpec, text: str, *, object_required: bool | None = None) -> Checked:
    """`text` read against `spec` (see the module docstring). `object_required` is `spec.always` unless given: runtime asks for
    an object after redaction when the answer was one before."""
    required = spec.always if object_required is None else object_required
    bare = object_text(text)
    if bare is None:
        return Checked(text, (NOT_AN_OBJECT,) if required else ())
    try:
        value = json.loads(bare, parse_constant=_no_constant)
    except ValueError as error:
        where = f" (line {error.lineno}, column {error.colno})" if isinstance(error, json.JSONDecodeError) else ""
        return Checked(bare, (f"the answer is not valid JSON{where}",))
    if not isinstance(value, dict):
        return Checked(bare, (NOT_AN_OBJECT,))
    validator = _validator(json.dumps(_plain_schema(spec), sort_keys=True, ensure_ascii=False))
    problems: list[str] = []
    for error in validator.iter_errors(value):
        problems.append(f"{_where(error)} {_broken(error)}")
        if len(problems) > ERRORS_SHOWN:
            break
    return Checked(bare, tuple(problems))


def retry_text(problems: tuple[str, ...]) -> str:
    """The retry prompt for an answer with `problems` (the SDK appends "Fix the errors and try again."): what is wrong, at most
    `ERRORS_SHOWN` problems and `RETRY_CHARS` characters, and what to send instead."""
    if problems == (NOT_AN_OBJECT,):
        return ("Your answer must be one JSON object that matches the answer schema your instructions describe, and it was not "
                "a JSON object. Reply again with only that JSON object.")
    head = "Your answer must be one JSON object that matches the answer schema. It did not:"
    tail = "Reply again with only the corrected JSON object."
    lines = [f"- {problem}" for problem in problems[:ERRORS_SHOWN]]
    if len(problems) > ERRORS_SHOWN:
        lines.append("- and more")
    body = "\n".join(lines)
    room = RETRY_CHARS - len(head) - len(tail) - 2
    if len(body) > room:
        body = body[:room - 3] + "..."
    return f"{head}\n{body}\n{tail}"
