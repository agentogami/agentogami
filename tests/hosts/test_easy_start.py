"""A first install from the README's Quickstart (the self-hosting compose file and the OpenRouter preset), as a newcomer meets it.

Barriers found in a first run on 2026-12-21, each pinned here:

- with no model key, compose fills in `local-compose-set-<provider>-api-key`: the host names each such key once at start, with its
  `.env` variable and the two ways to set it, and Studio's Models page says the server's models are not set up (`server_keys`);
- the preset's token is the deployment's operator, as the main deploy file's is, so its holder can set the key in Studio
  (Operator, Models and keys) with no restart;
- the preset's token account is on the paid plan: the owner of their own server does not meet the trial cap meant for strangers;
- every model id the preset asks OpenRouter for is on OpenRouter's public list (a saved copy), at the list's price.

Offline: the OpenRouter list is a fixture (`tests/fixtures/openrouter_models.json`), the key resolver is the environment's.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import shutil
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import yaml

from agentogami.adapters.secrets import EnvSecretResolver, variable_for
from agentogami.contracts import SecretRef
from agentogami.hosts.client import load_client
from agentogami.hosts.provider_keys import ChainedSecrets, ProviderKeys

REPO = Path(__file__).resolve().parents[2]
BRAIN = REPO / "clients" / "brain"
PRESET = BRAIN / "deploy" / "presets" / "openrouter"
OPENROUTER_LIST = REPO / "tests" / "fixtures" / "openrouter_models.json"
PLACEHOLDER = "local-compose-set-openrouter-api-key"   # what docker-compose.yml puts in when OPENROUTER_API_KEY is empty
REAL_KEY = "sk-or-v1-planted-0123456789abcdef"
KEY_VAR = variable_for(SecretRef(secret="openrouter_api_key"))


def staged_preset(tmp_path: Path) -> Path:
    """The brain client with the OpenRouter preset as its deploy folder, as compose mounts it (`AGENTOGAMI_DEPLOY_DIR`)."""
    staged = tmp_path / "brain"
    staged.mkdir()
    shutil.copy2(BRAIN / "agent.yaml", staged / "agent.yaml")
    shutil.copytree(BRAIN / "skills", staged / "skills")
    shutil.copytree(PRESET, staged / "deploy")
    return staged


def preset_kernel(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secrets: Any) -> Any:
    monkeypatch.chdir(BRAIN)
    client = load_client(staged_preset(tmp_path), "prod")

    @contextlib.asynccontextmanager
    async def units(scope: Any):
        yield SimpleNamespace(session=None)

    host = SimpleNamespace(settings=SimpleNamespace(client_id="brain"), units=units, secrets=secrets)
    return SimpleNamespace(host=host, client=client, spec=client.spec)


# ---- barrier 1: a missing model key is said at start, with its variable -------------------------------------------------------

def test_a_placeholder_key_is_named_once_at_start_with_its_env_variable_and_both_ways_to_set_it(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture) -> None:
    from agentogami.hosts.admin_keys import note_placeholder_keys

    kernel = preset_kernel(tmp_path, monkeypatch, EnvSecretResolver({KEY_VAR: PLACEHOLDER}))
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.admin_keys"):
        named = asyncio.run(note_placeholder_keys(kernel))
    assert named == ["OPENROUTER_API_KEY"]
    [line] = [record.getMessage() for record in caplog.records]
    assert "OPENROUTER_API_KEY" in line and ".env" in line and "docker compose up -d" in line
    assert "Operator" in line and "Models and keys" in line, "the second way: Studio's page, with no restart"
    assert "\n" not in line


@pytest.mark.parametrize("where", ["environment", "store"])
def test_a_real_key_in_the_environment_or_in_the_key_store_is_not_named(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, where: str) -> None:
    from agentogami.hosts.admin_keys import note_placeholder_keys

    if where == "environment":
        secrets: Any = EnvSecretResolver({KEY_VAR: REAL_KEY})
    else:   # the operator set the key in Studio: the store holds it, the environment still has the placeholder
        store = ProviderKeys.open(tmp_path / "provider-keys.json")
        asyncio.run(store.set("openrouter_api_key", REAL_KEY, "https://openrouter.ai"))
        secrets = ChainedSecrets(store, EnvSecretResolver({KEY_VAR: PLACEHOLDER}))
    kernel = preset_kernel(tmp_path, monkeypatch, secrets)
    with caplog.at_level(logging.WARNING, logger="agentogami.hosts.admin_keys"):
        assert asyncio.run(note_placeholder_keys(kernel)) == []
    assert caplog.records == []


def test_each_compose_placeholder_stands_for_the_env_variable_the_startup_line_names() -> None:
    """The startup line and Studio name `.env` variables by the key reference (`admin_keys.env_variable`); the compose file maps
    each `AGENTOGAMI_SECRET_<NAME>` to `${<NAME>:-local-compose-set-...}`, so the name said is the one to set."""
    from agentogami.hosts.admin_keys import COMPOSE_PLACEHOLDER, env_variable

    compose = yaml.safe_load((REPO / "docker-compose.yml").read_text(encoding="utf-8"))
    environment = compose["services"]["app"]["environment"]
    placeholders = {name: value for name, value in environment.items() if COMPOSE_PLACEHOLDER in str(value)}
    assert len(placeholders) >= 3
    for name, value in placeholders.items():
        match = re.fullmatch(r"\$\{([A-Z0-9_]+):-(local-compose-set-[a-z0-9-]+)\}", value)
        assert match is not None, name
        ref = name.removeprefix("AGENTOGAMI_SECRET_").lower()
        assert env_variable(ref) == match[1], f"{name}: the line would name {env_variable(ref)}, compose reads {match[1]}"


# ---- barrier 1 (Studio): the Models page says the server's models are not set up --------------------------------------------

class _Auth:
    google = None

    def authenticate(self, request: Any, **_: Any) -> Any:
        from agentogami.contracts import Principal, PrincipalKind
        return Principal(client_id="brain", tenant_id="brain", subject_id="client", kind=PrincipalKind.USER,
                         scopes=frozenset({"tools.read"}))


class _Store:
    async def list_keys(self, *_: Any, **__: Any) -> list:
        return []

    async def get_defaults(self, *_: Any, **__: Any) -> Any:
        from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
        return WorkspaceModelDefaults()


def providers_view(kernel: Any, environ: dict[str, str]) -> dict[str, Any]:
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from agentogami.hosts.provider_api import provider_api_router

    app = FastAPI()
    app.include_router(provider_api_router(kernel, SimpleNamespace(), _Auth(), tenant_store=_Store(), environ=environ))
    answer = TestClient(app).get("/api/providers", headers={"Authorization": "Bearer t"})
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.mark.parametrize(("value", "is_set"), [(PLACEHOLDER, False), (None, False), (REAL_KEY, True)])
def test_the_models_page_hears_which_server_key_the_chat_models_need_and_whether_it_is_set(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str | None, is_set: bool) -> None:
    env = {} if value is None else {KEY_VAR: value}
    kernel = preset_kernel(tmp_path, monkeypatch, EnvSecretResolver(env))
    view = providers_view(kernel, {"AGENTOGAMI_DEPLOYMENT_MODE": "self_hosted"})
    assert view["server_keys"] == [{"variable": "OPENROUTER_API_KEY", "set": is_set}]
    assert REAL_KEY not in json.dumps(view) and PLACEHOLDER not in json.dumps(view), "names only, never a value"


def test_cloud_names_no_server_variable(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    kernel = preset_kernel(tmp_path, monkeypatch, EnvSecretResolver({KEY_VAR: PLACEHOLDER}))
    assert providers_view(kernel, {"AGENTOGAMI_DEPLOYMENT_MODE": "cloud"})["server_keys"] == []


# ---- barriers 3 and 9: the preset's token is the operator, on the paid plan ----------------------------------------------------

def test_the_quickstart_presets_token_is_the_operator_as_the_main_deploy_files_is() -> None:
    main = yaml.safe_load((BRAIN / "deploy" / "prod.yaml").read_text(encoding="utf-8"))["identity"]["tokens"]
    preset = yaml.safe_load((PRESET / "prod.yaml").read_text(encoding="utf-8"))["identity"]["tokens"]
    assert len(preset) == 1 and len(main) == 1
    for field in ("account", "user", "scopes", "roles", "client_staff"):
        assert preset[0][field] == main[0][field], field
    assert "operator" in preset[0]["scopes"] and "operator" in preset[0]["roles"]


def test_the_quickstart_presets_token_account_is_on_the_paid_plan(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from agentogami.contracts import Cost
    from agentogami.hosts.plans import load_plans

    monkeypatch.chdir(BRAIN)
    staged = staged_preset(tmp_path)
    plans = load_plans(SimpleNamespace(root=staged, env="prod"))
    token = yaml.safe_load((PRESET / "prod.yaml").read_text(encoding="utf-8"))["identity"]["tokens"][0]
    assert plans is not None and token["account"] in plans.paid.accounts
    assert plans.paid.day == Cost(amount=50_000_000, currency="USD")


# ---- barrier 4: OpenRouter's own model ids, at its list prices ------------------------------------------------------------------

def _listed() -> dict[str, dict]:
    return {row["id"]: row for row in json.loads(OPENROUTER_LIST.read_text(encoding="utf-8"))["models"]}


def _per_million_micro(usd_per_token: str) -> int:
    return int(Decimal(usd_per_token) * 1_000_000 * 1_000_000)


def test_every_model_the_openrouter_preset_names_is_on_openrouters_list() -> None:
    listed = _listed()
    deploy = yaml.safe_load((PRESET / "prod.yaml").read_text(encoding="utf-8"))
    models = yaml.safe_load((PRESET / "prod.models.yaml").read_text(encoding="utf-8"))
    named = set(deploy["providers"]["openrouter"]["models"])
    for role in models["roles"].values():
        named.update(entry.removeprefix("openrouter:") for entry in (role["model"], *role.get("fallback", ())))
    named.update(model.removeprefix("openrouter:") for model in deploy.get("roles", {}).values())
    missing = sorted(name for name in named if name not in listed)
    assert missing == [], f"not on OpenRouter's list: {missing}"


def test_the_openrouter_presets_prices_are_the_lists() -> None:
    listed = _listed()
    rows = yaml.safe_load((PRESET / "prod.yaml").read_text(encoding="utf-8"))["providers"]["openrouter"]["models"]
    for name, row in rows.items():
        price = listed[name]["pricing"]
        assert row["prices"]["input"] == _per_million_micro(price["prompt"]), name
        assert row["prices"]["output"] == _per_million_micro(price["completion"]), name
        if "input_cache_read" in price:
            assert row["prices"]["cache_read"] == _per_million_micro(price["input_cache_read"]), name
        if "input_cache_write_1h" in price:   # the brain's prompt cache is the 1-hour one
            assert row["prices"]["cache_write"] == _per_million_micro(price["input_cache_write_1h"]), name
        assert row["price_source"].strip() and row["price_date"], name
