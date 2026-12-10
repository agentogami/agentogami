"""The run-time reading of an owner's model settings (hosts/byok_runtime.py), offline with a fake vault, and billing's rule that an
attempt which cost the platform nothing charges no credits. Attack-asserting: an address the vault holds that Cloud does not allow is
refused before it is used, a local server is refused on Cloud, and a BYOK attempt on a Claude model with real token counts is never
priced from its tokens."""
from __future__ import annotations

import asyncio
import contextlib
from types import SimpleNamespace
from typing import Any

import pytest

from agentogami.contracts import Secret, SecretErrorKind, SecretUnavailable, SpecRejected
from agentogami.hosts.billing import Billing
from agentogami.hosts.byok_runtime import (
    AgentModelChoices,
    ByokKeyUnavailable,
    agent_billing_mode,
    effective_settings,
    read_model_settings,
)
from agentogami.hosts.tenant_providers import WorkspaceModelDefaults
from agentogami.kernel.budget.hooks import SettledAttempt

WID = "ws_0123456789ab"
KEY = "sk-tenant-fake-0123456789abcdef"


class _Vault:
    """The two reads the hook makes of `TenantProviderStore`, over a dict."""

    def __init__(self, rows: dict[str, tuple[str, str, str]] | None = None, defaults: WorkspaceModelDefaults | None = None) -> None:
        self.rows = dict(rows or {})
        self.defaults = defaults or WorkspaceModelDefaults()

    async def resolve_key(self, session: Any, *, client_id: str, tenant_id: str, provider_id: str) -> tuple[Secret, str, str]:
        if provider_id not in self.rows:
            raise SecretUnavailable(provider_id, SecretErrorKind.NOT_CONFIGURED)
        key, wire, url = self.rows[provider_id]
        return Secret(key), wire, url

    async def get_defaults(self, session: Any, *, client_id: str, tenant_id: str) -> WorkspaceModelDefaults:
        return self.defaults


def _units(scope: Any) -> Any:
    @contextlib.asynccontextmanager
    async def unit():
        yield SimpleNamespace(session=None)
    return unit()


def _hook(saved: dict[str, Any] | None, vault: _Vault, mode: str = "cloud") -> AgentModelChoices:
    return AgentModelChoices(client_id="c1", units=_units, store=vault, owner_of=lambda wid: "t1", settings_of=lambda wid: saved,
                             deployment_mode=mode)


def _choice(hook: AgentModelChoices) -> Any:
    return asyncio.run(hook(SimpleNamespace(name=WID)))


def test_a_byok_choice_carries_the_vaults_key_wire_and_address_and_resolves_the_key_again_at_use() -> None:
    vault = _Vault({"anthropic": (KEY, "anthropic", "https://api.anthropic.com")})
    choice = _choice(_hook({"model_id": "anthropic:claude-sonnet-4-6", "billing_mode": "byok", "thinking_level": "low"}, vault))
    provider = choice.provider
    assert (choice.billing_mode, provider.billing_mode, provider.wire, provider.base_url) == (
        "byok", "byok", "anthropic", "https://api.anthropic.com")
    assert provider.api_key.reveal() == KEY and provider.account == "byok:anthropic" and provider.thinking == "low"
    vault.rows["anthropic"] = ("sk-rotated-fake-0123456789abcd", "anthropic", "https://api.anthropic.com")
    assert asyncio.run(provider.key_source()).reveal() == "sk-rotated-fake-0123456789abcd"
    del vault.rows["anthropic"]
    with pytest.raises(SecretUnavailable) as gone:
        asyncio.run(provider.key_source())
    assert gone.value.name == "byok:anthropic"


def test_attack_cloud_refuses_a_stored_address_that_is_not_the_providers_pinned_origin() -> None:
    vault = _Vault({"openai": (KEY, "openai", "http://169.254.169.254/latest")})
    with pytest.raises(ByokKeyUnavailable) as refused:
        _choice(_hook({"model_id": "openai:gpt-4.1-mini", "billing_mode": "byok"}, vault))
    assert "address" in refused.value.report["refusals"][0] and KEY not in str(refused.value.report)


def test_attack_a_byok_choice_on_a_provider_that_takes_no_key_is_refused() -> None:
    with pytest.raises(ByokKeyUnavailable):
        _choice(_hook({"model_id": "managed:claude-sonnet-4-6", "provider": "managed", "billing_mode": "byok"}, _Vault()))


def test_attack_local_models_are_refused_on_cloud_and_run_on_the_local_address_when_self_hosted() -> None:
    saved = {"model_id": "ollama:qwen3:14b", "provider": "ollama", "billing_mode": "local", "num_ctx": 32768}
    with pytest.raises(SpecRejected):
        _choice(_hook(saved, _Vault(), "cloud"))
    provider = _choice(_hook(saved, _Vault(), "self_hosted")).provider
    assert (provider.base_url, provider.server, provider.model_name, provider.window, provider.billing_mode) == (
        "http://localhost:11434/v1", "ollama", "qwen3:14b", 32768, "local")
    assert provider.key_source is None


def test_a_managed_choice_brings_no_provider_and_carries_only_tuning() -> None:
    choice = _choice(_hook({"model_id": "managed:claude-sonnet-4-6", "billing_mode": "managed", "temperature": 0.4,
                            "extra_params": {"top_p": 0.9}}, _Vault()))
    assert (choice.billing_mode, choice.provider, choice.temperature, dict(choice.extra_params)) == ("managed", None, 0.4, {"top_p": 0.9})


def test_effective_settings_prefer_the_agents_own_then_byok_or_local_defaults_else_none() -> None:
    byok_defaults = WorkspaceModelDefaults(billing_mode="byok", default_llm="openrouter:openai/gpt-4.1-mini")
    own = effective_settings({"model_id": "anthropic:claude-sonnet-4-6", "billing_mode": "managed"}, byok_defaults)
    assert (own.billing_mode, own.provider_id, own.model_id) == ("managed", "anthropic", "claude-sonnet-4-6")
    default = effective_settings(None, byok_defaults)
    assert (default.billing_mode, default.provider_id, default.model_id) == ("byok", "openrouter", "openai/gpt-4.1-mini")
    assert effective_settings(None, WorkspaceModelDefaults()) is None
    assert agent_billing_mode(None) == "managed" and agent_billing_mode(default) == "byok"


def test_unreadable_settings_are_no_settings(tmp_path) -> None:
    (tmp_path / "design").mkdir()
    (tmp_path / "design" / "model-settings.json").write_text("{not json", encoding="utf-8")
    assert read_model_settings(tmp_path) is None
    assert read_model_settings(tmp_path / "nowhere") is None


def test_regression_a_zero_cost_attempt_on_a_claude_model_charges_no_credits_whatever_its_tokens() -> None:
    """Regression: `credits_for` priced every Claude attempt from its token buckets, so a run on the tenant's own key (settled at
    zero platform spend) would have been charged list-price credits for tokens the tenant's provider bills."""
    billing = Billing.__new__(Billing)   # `credits_for` needs nothing else for a zero-cost attempt (no pricing table is read)
    attempt = SettledAttempt(attempt_id="a1", client_id="c1", tenant_id="t1", run_id="r1", purpose="main",
                             model="claude-sonnet-4-6", currency="USD", actual=0,
                             usage={"input_tokens": 120_000, "output_tokens": 4_000, "cache_read_tokens": 0, "cache_write_tokens": 0})
    assert billing.credits_for(attempt) == 0


def test_go_live_is_told_the_provider_wire_and_model_of_a_byok_agent_and_never_its_key() -> None:
    vault = _Vault({"openrouter": (KEY, "openai", "https://openrouter.ai/api/v1")})
    saved = {"model_id": "openrouter:openai/gpt-4.1-mini", "provider": "openrouter", "billing_mode": "byok", "max_output_tokens": 2048}
    route = asyncio.run(_hook(saved, vault).serve_route(WID))
    assert {k: route[k] for k in ("provider_id", "wire", "model_id", "max_output")} == (
        {"provider_id": "openrouter", "wire": "openai", "model_id": "openai/gpt-4.1-mini", "max_output": 2048})
    assert KEY not in repr(route)
    assert asyncio.run(_hook({"model_id": "anthropic:claude-sonnet-4-6", "billing_mode": "managed"}, vault).serve_route(WID)) is None
    assert asyncio.run(_hook(None, vault).serve_route(WID)) is None


def test_attack_go_live_of_a_byok_agent_without_its_key_is_refused_by_name() -> None:
    saved = {"model_id": "openrouter:openai/gpt-4.1-mini", "provider": "openrouter", "billing_mode": "byok"}
    with pytest.raises(ByokKeyUnavailable) as refused:
        asyncio.run(_hook(saved, _Vault()).serve_route(WID))
    assert "Models & Providers" in refused.value.report["refusals"][0]
