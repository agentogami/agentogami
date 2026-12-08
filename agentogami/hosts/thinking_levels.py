"""A deployment's thinking level per model role, in `deploy/<env>.thinking.yaml` beside the deploy file:

    roles:            # model role -> off | low | medium | high; a role left out sends what it always sent
      main: low
      judge: off

A role is a spec's model role (`main`, `client`, `critic_judge`, ...), the deployment's evaluation `judge` or the knowledge
`summarizer`. The composer sends each role's level to every model of its chain (`Composer(_thinking=...)`, the gateway's
`thinking_settings`). The file sits beside the deploy file, as the direct route's model ids do (`route_models.py`), so the deploy
file's schema and the contracts are unchanged: an image that predates this file ignores it and sends the provider's default.

Checked at start, each refusal one line naming the place: a file that is not this shape, a level not in the set, the `embedding`
role (an embedding model does not think), and, for the spec's own roles, a level a model of the role's chain cannot take (the
gateway's sentence, `ThinkingRefused`), so nothing is sent. The judge's and the summarizer's models are chosen later (the
evaluator's pin, the account's plan): a level they cannot take is refused when the composer builds them.
"""
from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, StringConstraints, ValidationError

from agentogami.hosts.client import DeployFileRefused
from agentogami.kernel.gateway import ThinkingRefused, provider_type, thinking_settings

__all__ = ['ThinkingLevelsRefused', 'load_thinking_levels', 'thinking_levels_file']

_Role = Annotated[str, StringConstraints(strict=True, pattern=r'^[A-Za-z0-9._-]+$', max_length=64)]


class _ThinkingFile(BaseModel):
    model_config = ConfigDict(extra='forbid', frozen=True, hide_input_in_errors=True)
    roles: dict[_Role, Literal['off', 'low', 'medium', 'high']] = {}


class ThinkingLevelsRefused(DeployFileRefused):
    """The thinking file does not fit: where, and why (the host's start line and `agentogami check` both say it)."""

    rule = 'thinking'


def thinking_levels_file(root: Path, env: str) -> Path:
    return Path(root) / 'deploy' / f'{env}.thinking.yaml'


def load_thinking_levels(root: Path | None, env: str, deploy: Any, spec: Any = None) -> dict[str, str]:
    """`{role: level}` from the file, or `ThinkingLevelsRefused` (the module docstring). No file is `{}`: every role as before."""
    where = f'deploy/{env}.thinking.yaml'
    path = None if root is None else thinking_levels_file(root, env)
    if path is None or not path.is_file():
        return {}
    try:
        raw = yaml.safe_load(path.read_text(encoding='utf-8'))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise ThinkingLevelsRefused(where, 'is not readable YAML') from None
    if not isinstance(raw, dict):
        raise ThinkingLevelsRefused(where, 'must be a mapping')
    try:
        levels = dict(_ThinkingFile.model_validate(raw).roles)
    except ValidationError as refused:
        first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
        raise ThinkingLevelsRefused(f'{where}:{".".join(str(part) for part in first["loc"]) or "(file)"}',
                                    f'is refused: {first["msg"]} (the levels are off, low, medium, high)') from None
    if 'embedding' in levels:
        raise ThinkingLevelsRefused(f'{where}:roles.embedding', 'an embedding model takes no thinking level')
    roles = {} if spec is None else (getattr(spec, 'models', None) or {})
    for role, level in levels.items():
        role_spec = roles.get(role)
        for model_id in () if role_spec is None else (role_spec.model, *(role_spec.fallback or ())):
            provider_name, _, model_name = str(model_id).partition(':')
            provider = deploy.providers.get(provider_name)
            if provider is None:
                continue   # the composer's own check names a model the deploy file does not have
            kind = provider_type(provider.wire, model_name, provider.server, provider.base_url,
                                 getattr(provider.models.get(model_name), 'reasoning_echo', False))
            try:
                thinking_settings(provider.wire, model_name, level, kind)
            except ThinkingRefused as refused:
                raise ThinkingLevelsRefused(f'{where}:roles.{role}', f'{model_id}: {refused}') from None
    return levels
