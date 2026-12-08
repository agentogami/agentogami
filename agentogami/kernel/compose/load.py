"""Reading `agent.yaml` and `deploy/<env>.yaml`, and the spec hash (design section 12.2 L1166-1225;
section 5 L488; work item 02.90).

- `load_agent_spec(path)`: `yaml.safe_load`, then `AgentSpec.model_validate`. `instructions` may name
  a file in the client package (design L1178, `prompts/system.md`): one token with no space, with a
  `/` or `\\` in it or ending `.md` or `.txt`. It is read as UTF-8 relative to the spec's folder, and
  the spec is validated again with the file's text in its place, so the text is checked as inline
  text is. An absolute, home, drive or escaping path is refused (AgentSpec refuses most of those
  first), and so is a missing file or a link that resolves outside the folder.
- `load_deploy(path)`: the same reading, then `DeploySpec.model_validate`.
- `spec_hash(spec)`: sha256 over the canonical JSON of the validated spec (`model_dump(mode="json")`,
  sorted keys, compact separators). The resolved instruction text is part of it, so an edited prompt
  file is a new spec; the tool modules' code is not (they are named by import path).

Every refusal is a `SpecRejected` whose report is `{"refusals": ["<where>: <why>", ...]}`. None
echoes the file's text: a YAML error names its line and PyYAML's problem only (never the snippet
PyYAML quotes), and a validation error is read with `include_input=False`.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, TypeVar

import yaml
from pydantic import BaseModel, ValidationError

from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.refusals import refusal_errors
from agentogami.kernel.compose.deploy import DeploySpec

__all__ = ["load_agent_spec", "load_deploy", "names_a_file", "read_yaml", "refusals_of", "spec_hash"]

_R = TypeVar("_R", bound=BaseModel)


def load_agent_spec(path: str | Path) -> AgentSpec:
    """The validated `agent.yaml` at `path`, its instructions file read (see the module docstring)."""
    path = Path(path)
    raw = read_yaml(path)
    spec = _validate(AgentSpec, raw, path)
    if not names_a_file(spec.instructions):
        return spec
    text = _read_instructions(path.parent, spec.instructions)
    return _validate(AgentSpec, {**raw, "instructions": text}, path)


def load_deploy(path: str | Path) -> DeploySpec:
    """The validated `deploy/<env>.yaml` at `path` (see `compose.deploy`)."""
    path = Path(path)
    return _validate(DeploySpec, read_yaml(path), path)


def spec_hash(spec: AgentSpec) -> str:
    """The spec's content hash, 64 hex digits (see the module docstring)."""
    
    # (L118-126: sha256 over `json.dumps(sort_keys=True, separators=(",", ":"), ensure_ascii=False)`),
    # over the validated spec's JSON dump instead of a redacted payload: the spec holds no secret.
    canonical = json.dumps(spec.model_dump(mode="json"), sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def names_a_file(instructions: str) -> bool:
    """Whether `instructions` name a file in the client package rather than being the text."""
    if any(char.isspace() for char in instructions):
        return False
    return "/" in instructions or "\\" in instructions or instructions.lower().endswith((".md", ".txt"))


def read_yaml(path: Path) -> dict[str, Any]:
    """The YAML mapping in `path`. Raises `SpecRejected` for a file that cannot be read, is not UTF-8,
    does not parse or is not a mapping, naming the line and never quoting the text."""
    # Pattern from hermes-agent@0a374d167 hermes_cli/config.py:require_parseable_user_config (L440-461:
    # `utf-8-sig`, a safe load, and "top-level YAML value must be a mapping, got <type>"), with changes:
    # `yaml.safe_load` for Hermes's `fast_safe_load`, and every failure a refusal, since a missing
    # spec or deploy file is never a first run.
    try:
        with open(path, encoding="utf-8-sig") as stream:
            data = yaml.safe_load(stream)
    except yaml.YAMLError as error:
        where = _yaml_error_location(error)
        at = f" at {where}" if where else ""
        raise SpecRejected({"refusals": [f"{path.name}: formatting error{at}: {_yaml_problem(error)}"]}) from None
    except UnicodeDecodeError:
        raise SpecRejected({"refusals": [f"{path.name}: not UTF-8 text"]}) from None
    except OSError as error:
        raise SpecRejected({"refusals": [f"{path.name}: cannot be read ({type(error).__name__})"]}) from None
    if not isinstance(data, dict):
        raise SpecRejected({"refusals": [f"{path.name}: top-level YAML value must be a mapping, got {type(data).__name__}"]})
    return data


def refusals_of(error: ValidationError) -> list[str]:
    """One `<where>: <why>` per error, without the input (which may be a pasted secret); a name that holds a character outside
    its set says which characters (`agentogami.refusals.refusal_errors`)."""
    refusals = []
    for item in refusal_errors(error):
        where = ".".join(str(part) for part in item["loc"])
        refusals.append(f"{where}: {item['msg']}" if where else item["msg"])
    return refusals


def _validate(model: type[_R], raw: dict[str, Any], path: Path) -> _R:
    try:
        return model.model_validate(raw)
    except ValidationError as error:
        raise SpecRejected({"refusals": [f"{path.name}: {refusal}" for refusal in refusals_of(error)]}) from None


def _read_instructions(folder: Path, name: str) -> str:
    """The text of the instructions file `name`, relative to `folder` (see the module docstring)."""
    relative = PurePosixPath(name.replace("\\", "/"))
    windows = PureWindowsPath(name)
    if relative.is_absolute() or windows.drive or windows.root or name.startswith("~") or ".." in relative.parts:
        raise SpecRejected({"refusals": ["instructions: a file is named relative to the spec's folder, inside it"]})
    root = folder.resolve()
    target = (root / relative).resolve()
    if not target.is_relative_to(root):
        raise SpecRejected({"refusals": ["instructions: the file resolves outside the spec's folder"]})
    if not target.is_file():
        raise SpecRejected({"refusals": [f"instructions: {relative.as_posix()} is not a file in the spec's folder"]})
    try:
        return target.read_bytes().decode("utf-8")
    except UnicodeDecodeError:
        raise SpecRejected({"refusals": [f"instructions: {relative.as_posix()} is not UTF-8 text"]}) from None


# Ported from hermes-agent@0a374d167 hermes_cli/config_read_errors.py:_yaml_error_location (L43-47).
def _yaml_error_location(exc: Exception) -> str:
    """``"line 12"`` from a PyYAML problem mark (1-based), else ``""``."""
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    line = getattr(mark, "line", None)
    return f"line {line + 1}" if isinstance(line, int) else ""


# Ported from hermes-agent@0a374d167 hermes_cli/config_read_errors.py:_yaml_error_details (L50-54), with
# a change: no fallback to `str(exc)`, which quotes the offending text (a secret pasted in the file).
def _yaml_problem(exc: Exception) -> str:
    """Single-line text: the PyYAML problem, or the error's type."""
    problem = getattr(exc, "problem", None)
    text = f"{problem}" if problem else type(exc).__name__
    return " ".join(text.split())
