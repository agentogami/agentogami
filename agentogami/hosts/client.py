"""A client project's files, loaded once when a host starts (work item 02.42 part 1; runtime-hosts.md section 4
"Ports injected by bootstrap" and the 02.42 row; design section 12.2 L1155-1223: a client is a folder with
`agent.yaml`, `deploy/<env>.yaml` and its tools).

- `load_client(root, env)`: the client's `agent.yaml` and `deploy/<env>.yaml`, read with compose's loaders
  (`load_agent_spec`, `load_deploy`), as `agentogami check` reads them, with the deployment's own models for its roles
  (`deploy/<env>.models.yaml`, `with_deploy_models`). A missing file raises `ClientFileMissing`
  (a `FileNotFoundError` naming the file and the root), a refused one compose's `SpecRejected`. The conformance
  suite (`agentogami.testing.conformance.composition`, 02.48) loads the client with it too.
- `check_environment(client)`: the deploy file's `environment:` is the environment the host was started for.
  `agentogami check` refuses a mismatch (`check._environment_mismatch`, rule `environment`): `validate` reads the
  file's own `environment`, so the rules of the env the operator named (prod's finite limits and prices, say)
  would never be applied to it. The host refuses to start on it, as a setting (`SettingsError`).
- `put_client_on_path(root)`: `root`, and `root/src` when the client has one, first on `sys.path` for the life
  of the process. The spec's `tools.modules` are import paths (design section 12.2 L1155, L1183), and compose
  imports them at `validate`, at `register` and at every `assemble`, which is every run, so the path stays.
  `agentogami check` puts the same folders on the path for one check and takes them off after
  (`check._client_importable`).

Pattern from hermes-agent@0a374d167 gateway/run.py:GatewayRunner.__init__ (L3472-3511: the configuration is read
once, before any part of the gateway is built) and agentogami's own hosts/check.py:check_client (the two files and
their loaders) and `_client_importable` (L433-454: `root`, and `root/src` when it is a folder, first on
`sys.path`), with changes: the path is not put back, since the host imports the tools for as long as it runs.
"""

from __future__ import annotations

import importlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from agentogami.contracts import AgentSpec, SpecRejected
from agentogami.hosts.settings import ENV_VAR, SettingsError
from agentogami.kernel.compose import DeploySpec, load_agent_spec, load_deploy

__all__ = ["ClientFileMissing", "ClientFiles", "DeployFileRefused", "DeployModelsRefused", "check_environment", "deploy_models_file",
           "load_client", "put_client_on_path", "with_deploy_models"]


class DeployFileRefused(SpecRejected, ValueError):
    """A file beside the deploy file (`deploy/<env>.thinking.yaml`, `deploy/<env>.route.yaml`) that does not fit, refused at
    start: where, and why, in the loader's own sentence (names of roles, rows, models and levels, never a key). A
    `SpecRejected`, so every caller that stops on a refused spec stops on it; its report holds the one refusal with its
    `where` and `message`. The host's start line is the sentence itself (`refusals.refusal_for`), since `agentogami check`'s
    report reads it too."""

    rule = "deploy-file"

    def __init__(self, where: str, message: str) -> None:
        super().__init__({"refusals": [{"rule": self.rule, "where": where, "message": message}]})
        self.where = where
        self.message = message

    def __str__(self) -> str:
        return f"{self.where}: {self.message}"


class ClientFileMissing(FileNotFoundError):
    """`agent.yaml` or `deploy/<env>.yaml` is not in the client's root. `file` is the file as the operator names
    it (`agent.yaml`, `deploy/dev.yaml`), `root` the folder it was looked for in."""

    def __init__(self, file: str, root: Path) -> None:
        self.file = file
        self.root = root
        super().__init__(f"{file}: not found in the client's root {root}")

    def __str__(self) -> str:
        return str(self.args[0])


@dataclass(frozen=True)
class ClientFiles:
    """The client at `root`, its `agent.yaml` and `deploy/<env>.yaml` loaded."""

    root: Path
    env: str
    spec: AgentSpec
    deploy: DeploySpec


def load_client(root: Path, env: str) -> ClientFiles:
    """The client at `root` on `deploy/<env>.yaml`. Raises `ClientFileMissing` (a `FileNotFoundError`) when a
    file is missing and compose's `SpecRejected` when one is refused."""
    agent_file = root / "agent.yaml"
    deploy_file = root / "deploy" / f"{env}.yaml"
    for path, name in ((agent_file, "agent.yaml"), (deploy_file, f"deploy/{env}.yaml")):
        if not path.is_file():
            raise ClientFileMissing(name, root)
    spec = with_deploy_models(root, env, load_agent_spec(agent_file))
    return ClientFiles(root=root, env=env, spec=spec, deploy=load_deploy(deploy_file))


_Role = Annotated[str, StringConstraints(strict=True, pattern=r"^[A-Za-z0-9._-]+$", max_length=64)]


class _DeployModelRole(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    model: Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)]
    fallback: tuple[Annotated[str, StringConstraints(strict=True, min_length=1, max_length=200)], ...] = ()
    max_output_tokens: Annotated[int, Field(strict=True, gt=0)] | None = None


class _DeployModelsFile(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)
    roles: dict[_Role, _DeployModelRole] = {}


def deploy_models_file(root: Path, env: str) -> Path:
    return Path(root) / "deploy" / f"{env}.models.yaml"


def with_deploy_models(root: Path, env: str, spec: AgentSpec) -> AgentSpec:
    """The deployment's own models for the roles of its agent, from `deploy/<env>.models.yaml` beside the deploy file:

        roles:                 # role -> its model and fallback chain; a role left out keeps agent.yaml's
          main: {model: openai:gpt-5.4, fallback: [anthropic:claude-opus-4-6]}
          client: {model: openai:gpt-5.4-mini, max_output_tokens: 8192}

    A role replaces agent.yaml's `model` and `fallback` (none given is none) and keeps its `max_output_tokens` unless the file
    gives one; a role agent.yaml does not have must give it. One generated agent.yaml then serves dev and prod, each on the
    models its deploy file serves. Like the route and thinking files, it sits beside the deploy file, so the deploy file's
    schema and the contracts are unchanged. No file: the spec as it is. Refused by place (`DeployFileRefused`, rule `models`):
    a file that is not this shape, and an `embedding` role that names another model than agent.yaml's (a knowledge index is
    pinned to its model): it may only move that model to another provider, such as a local server. That every model is
    one the deploy file serves is compose's own check of the resulting spec, at start and in `agentogami check`."""
    where = f"deploy/{env}.models.yaml"
    path = deploy_models_file(root, env)
    if not path.is_file():
        return spec
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        raise DeployModelsRefused(where, "is not readable YAML") from None
    if not isinstance(raw, dict):
        raise DeployModelsRefused(where, "must be a mapping")
    try:
        roles = _DeployModelsFile.model_validate(raw).roles
    except ValidationError as refused:
        first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
        raise DeployModelsRefused(f'{where}:{".".join(str(part) for part in first["loc"]) or "(file)"}',
                                  f'is refused: {first["msg"]}') from None
    data = spec.model_dump(mode="json")
    if "embedding" in roles:
        # The same model on another provider (a local server) reads the same index; another model would need every document
        # embedded again. A fallback is another provider's answer to the same question, which the embedding gateway does not take.
        pinned = (data["models"].get("embedding") or {}).get("model", "").partition(":")[2]
        provider, _, name = roles["embedding"].model.partition(":")
        if not provider or not pinned or name != pinned or roles["embedding"].fallback:
            raise DeployModelsRefused(f"{where}:roles.embedding", "the embedding model is not chosen here: a knowledge index is "
                                      "pinned to the model it was embedded with. Name the same model on another provider"
                                      + (f" (<provider>:{pinned})" if pinned else "") + ", without a fallback")
    for role, given in roles.items():
        current = data["models"].get(role) or {}
        limit = given.max_output_tokens or current.get("max_output_tokens")
        if limit is None:
            raise DeployModelsRefused(f"{where}:roles.{role}", "is a role agent.yaml does not have: give its max_output_tokens")
        data["models"][role] = {**current, "model": given.model, "fallback": list(given.fallback), "max_output_tokens": limit}
    try:
        return type(spec).model_validate(data)
    except ValidationError as refused:
        first = refused.errors(include_url=False, include_input=False, include_context=False)[0]
        raise DeployModelsRefused(f'{where}:{".".join(str(part) for part in first["loc"]) or "(file)"}',
                                  f'is refused: {first["msg"]}') from None


class DeployModelsRefused(DeployFileRefused):
    """The models file does not fit: where, and why (names of roles and models only)."""

    rule = "models"


def check_environment(client: ClientFiles) -> None:
    """Refuse a deploy file whose `environment:` is not the env that names it (see the module docstring), with a
    `SettingsError` naming `AGENTOGAMI_ENV`. The two names are environment names, never a secret."""
    if client.deploy.environment != client.env:
        raise SettingsError(
            ENV_VAR,
            f"is {client.env}, and deploy/{client.env}.yaml says environment: {client.deploy.environment}: set "
            f"environment: {client.env} in that file, so its name and its environment agree",
        )


def put_client_on_path(root: Path) -> None:
    """`root`, and `root/src` when it is a folder, first on `sys.path` for good (see the module docstring); an
    entry already there is not added twice."""
    entries = [str(root), str(root / "src")] if (root / "src").is_dir() else [str(root)]
    for entry in reversed(entries):
        if entry not in sys.path:
            sys.path.insert(0, entry)
    importlib.invalidate_caches()
