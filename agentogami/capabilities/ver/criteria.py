"""04.90 / brain-growth 4.7: closed deterministic done-criteria data.

NET-NEW syntax, manager approved: existing list[str] criteria can contain
canonical JSON (sorted keys, no whitespace). Supported shapes are
{"gate":"artifact","path":"report.txt","sha256":"<64 lowercase hex>"}
and {"argv":["pytest","-q"],"gate":"sandbox"}. Human prose is preserved
by Tasks and remains unverified; no heuristic extracts or grants a gate.
{"gate":"check"} names unavailable product evidence, which remains unverified until its
producer has a trusted reader.

04.93: {"gate":"eval", ...} names ONE stored 04.98 evaluation and the exact thing it must be
about: the product workspace, the agent SpecRef the criterion names, the pinned set version and
digest, and the evaluation id. It is data; the host reads the stored report card and decides.
A criterion is written by the model, so it proves only what it names: a build task's own requirement
(its candidate, the workspace's current set, the client's approval) is derived by the host, never by a
criterion (hosts/verification_build.py). A bare {"gate":"eval"} names nothing and does not parse.
"""
import json
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from agentogami.capabilities.tasks.workspace import _path
from agentogami.contracts import SpecRef


class _Gate(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, strict=True)


class ArtifactGate(_Gate):
    gate: Literal['artifact']
    path: str
    sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='after')
    def canonical_path(self):
        _path(self.path)
        return self


class SandboxGate(_Gate):
    gate: Literal['sandbox']
    argv: list[str] = Field(min_length=1)

    @model_validator(mode='after')
    def command(self):
        if not self.argv[0].strip() or any('\x00' in value for value in self.argv):
            raise ValueError('sandbox gate requires an exact NUL-free command')
        return self


class EvalGate(_Gate):
    gate: Literal['eval']
    workspace_id: str = Field(min_length=1)
    evaluation_id: str = Field(min_length=1)
    agent: SpecRef
    set_version: str = Field(pattern=r'^[0-9a-f]{64}$')
    set_sha256: str = Field(pattern=r'^[0-9a-f]{64}$')

    @model_validator(mode='before')
    @classmethod
    def exact_spec_ref(cls, value):
        # strict mode takes a nested model only as an instance; the canonical text carries a mapping
        if type(value) is dict and type(value.get('agent')) is dict:
            value = {**value, 'agent': SpecRef.model_validate(value['agent'])}
        return value


class UnavailableGate(_Gate):
    gate: Literal['check']


def parse_gate(text: str) -> ArtifactGate | SandboxGate | EvalGate | UnavailableGate | None:
    """A parsed requirement is data only, never proof that the gate passed."""
    try:
        value = json.loads(text)
        if type(value) is not dict or json.dumps(value, sort_keys=True, separators=(',', ':'), ensure_ascii=False) != text:
            return None
        model = {'artifact': ArtifactGate, 'sandbox': SandboxGate,
                 'check': UnavailableGate, 'eval': EvalGate}.get(value.get('gate'))
        return None if model is None else model.model_validate(value)
    except (ValueError, TypeError, RecursionError):
        return None
