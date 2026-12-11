"""The System card says yes or no for "configured", and never a secret (offline, no database; the card on a real host
is in `test_admin_people.py`). "Configured" is the resolver's answer for the feature's secret references: a reference that does
not resolve (`SecretUnavailable`), resolves to a placeholder or fails any other way is no. The planted values must not appear in
the answer, in a number derived from one, or in the log."""
from __future__ import annotations

import asyncio
import json
import logging
from types import SimpleNamespace
from typing import Any

import pytest

from agentogami import __version__
from agentogami.contracts import SecretRef, SecretUnavailable
from agentogami.hosts import api as api_module
from agentogami.hosts.admin_system import configured, system_view, version_text
from agentogami.kernel.compose.deploy import WebDeploySpec

KEY = "planted-embedding-key-value-888"
WEB_KEY, WEB_URL = "planted-web-key-value-777", "https://planted.example/web"


class Resolver:
    def __init__(self, **values: Any) -> None:
        self.values = values

    async def resolve(self, ref: SecretRef) -> Any:
        value = self.values.get(ref.secret, SecretUnavailable(ref.secret, "not_configured"))
        if isinstance(value, Exception):
            raise value
        return SimpleNamespace(reveal=lambda: value)


def kernel_with(resolver: Resolver, *, embedding: bool = True, web: bool = True, spec_web: bool = False) -> Any:
    """`web`: the deploy file binds the web capability to `web_key` / `web_url`; `spec_web`: the agent's spec selects it
    (the brain's `'web': {}`), with no deploy binding at all."""
    served = SimpleNamespace(models={"embed-1": object()}, api_key=SecretRef(secret="embed_key"))
    deploy = SimpleNamespace(providers={"openrouter": served},
                             capabilities={"web": WebDeploySpec(api_key=SecretRef(secret="web_key"),
                                                                base_url=SecretRef(secret="web_url"))} if web else {})
    spec = SimpleNamespace(models={"embedding": SimpleNamespace(model="openrouter:embed-1")} if embedding else {"main": None},
                           capabilities={"web": {}} if spec_web else {})
    return SimpleNamespace(client=SimpleNamespace(deploy=deploy), spec=spec, host=SimpleNamespace(secrets=resolver))


@pytest.fixture(autouse=True)
def healthy(monkeypatch: pytest.MonkeyPatch) -> None:
    async def yes(request: Any, kernel: Any) -> bool:
        return True
    monkeypatch.setattr(api_module, "host_is_healthy", yes)


def view(kernel: Any, google: bool = False) -> dict[str, Any]:
    return asyncio.run(system_view(kernel, SimpleNamespace(google=object() if google else None), SimpleNamespace()))


def test_each_feature_is_yes_only_when_its_secrets_resolve_to_a_usable_value() -> None:
    everything = Resolver(embed_key=KEY, web_key=WEB_KEY, web_url=WEB_URL)
    shown = view(kernel_with(everything), google=True)
    assert shown["web_search"] is True and shown["knowledge_embeddings"] is True and shown["google_signin"] is True
    assert set(shown) == {"version", "contracts_version", "healthy", "google_signin", "web_search", "knowledge_embeddings", "brain_skills",
                          "keys_missing"}
    assert shown["keys_missing"] is None, "no Studio product layer, no provider keys page, nothing counted"
    cases = [
        (Resolver(embed_key=KEY, web_url=WEB_URL), {"web_search": False, "knowledge_embeddings": True}),   # no key
        (Resolver(embed_key="changeme", web_key=WEB_KEY, web_url=WEB_URL), {"web_search": True, "knowledge_embeddings": False}),
        (Resolver(embed_key="", web_key="  ", web_url=WEB_URL), {"web_search": False, "knowledge_embeddings": False}),
        (Resolver(embed_key=RuntimeError("boom: " + KEY), web_key=WEB_KEY, web_url=WEB_URL),
         {"web_search": True, "knowledge_embeddings": False}),   # any other failure is no too
    ]
    for resolver, expected in cases:
        got = view(kernel_with(resolver))
        assert {k: got[k] for k in expected} == expected, resolver.values.keys()
        assert got["google_signin"] is False
    assert view(kernel_with(everything, embedding=False, web=False))["knowledge_embeddings"] is False
    assert view(kernel_with(everything, embedding=False, web=False))["web_search"] is False


def test_the_answer_and_the_log_never_carry_a_secret_value_a_length_or_a_prefix(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    resolver = Resolver(embed_key=RuntimeError("boom: " + KEY), web_key=WEB_KEY, web_url=WEB_URL)
    shown = view(kernel_with(resolver))
    raw = json.dumps(shown)
    for secret in (KEY, WEB_KEY, WEB_URL, KEY[:8], WEB_KEY[:8], "planted"):
        assert secret not in raw and secret not in caplog.text
    numbers = [v for v in shown.values() if isinstance(v, (int, float)) and not isinstance(v, bool)]
    assert numbers == [], "booleans and text only: no length, count or other number"
    assert all(isinstance(shown[k], bool) for k in ("healthy", "google_signin", "web_search", "knowledge_embeddings"))


def test_configured_needs_at_least_one_reference() -> None:
    assert asyncio.run(configured(kernel_with(Resolver()))) is False


def test_the_version_carries_the_engines_commit_only_when_it_is_a_full_sha() -> None:
    sha = "0123456789abcdef0123456789abcdef01234567"
    assert version_text({}) == __version__ and version_text({"AGENTOGAMI_ENGINE_COMMIT": ""}) == __version__
    assert version_text({"AGENTOGAMI_ENGINE_COMMIT": sha}) == sha[:8]
    assert version_text({"AGENTOGAMI_ENGINE_COMMIT": sha.upper()}) == sha[:8]
    for bad in (sha[:39], sha + "0", "z" * 40, "main", sha[:12] + " <script>"):
        assert version_text({"AGENTOGAMI_ENGINE_COMMIT": bad}) == __version__


def test_production_shows_the_short_commit_and_its_date_never_the_unbumped_package_version() -> None:
    """Owner, 2026-11-04: "0.1.0 (a5db631cc56c)" read as release 0.1.0. A hosted build shows `a5db631c · 2026-11-04`."""
    sha = "a5db631cc56c0123456789abcdef0123456789ab"
    shown = version_text({"AGENTOGAMI_ENGINE_COMMIT": sha, "AGENTOGAMI_ENGINE_COMMIT_DATE": "2026-11-04"})
    assert shown == "a5db631c · 2026-11-04" and __version__ not in shown
    assert version_text({"AGENTOGAMI_ENGINE_COMMIT": sha, "AGENTOGAMI_ENGINE_COMMIT_DATE": " 2026-11-04\n"}) == "a5db631c · 2026-11-04"
    # A date that is not a plain calendar day is dropped, never echoed (the card shows the commit alone).
    for bad in ("2026-13-01", "2026-02-30", "2026-11-04T20:40:00Z", "04/11/2026", "2026-11-04 <script>", "yesterday", ""):
        assert version_text({"AGENTOGAMI_ENGINE_COMMIT": sha, "AGENTOGAMI_ENGINE_COMMIT_DATE": bad}) == "a5db631c", bad
    # A date without a valid commit shows nothing new: the package version, as in a local checkout.
    assert version_text({"AGENTOGAMI_ENGINE_COMMIT_DATE": "2026-11-04"}) == __version__


# --- web search needs its key only; the base URL is optional ('s default origin) ----------------------------------------------


def web_search(resolver: Resolver, **kernel: Any) -> bool:
    return view(kernel_with(resolver, embedding=False, **kernel))["web_search"]


def test_web_search_is_yes_with_a_usable_key_and_no_base_url_configured() -> None:
    """Stack 1's case: the key is loaded, `WATERCRAWL_BASE_URL` is not. `WaterCrawlProvider._open` falls back to the accepted default origin only for the not-configured answer, so the page says yes."""
    assert web_search(Resolver(web_key=WEB_KEY)) is True                    # a deploy binding, no base URL secret
    assert web_search(Resolver(web_key=WEB_KEY, web_url=WEB_URL)) is True   # both set
    assert web_search(Resolver(WATERCRAWL_API_KEY=WEB_KEY), web=False, spec_web=True) is True, \
        "the brain's `'web': {}` with no deploy binding reads the default references (WATERCRAWL_API_KEY / _BASE_URL)"
    assert web_search(Resolver(WATERCRAWL_API_KEY=WEB_KEY, WATERCRAWL_BASE_URL=WEB_URL), web=False, spec_web=True) is True


def test_web_search_is_no_without_a_key_or_with_a_placeholder_key_or_an_unusable_base_url() -> None:
    assert web_search(Resolver()) is False                                         # nothing set
    assert web_search(Resolver(web_url=WEB_URL)) is False                          # a base URL alone is not a key
    assert web_search(Resolver(web_key="changeme")) is False                       # a placeholder key
    assert web_search(Resolver(web_key="  ")) is False and web_search(Resolver(web_key="your_api_key_here")) is False
    assert web_search(Resolver(web_key=WEB_KEY, web_url="changeme")) is False, "a base URL that IS set but is a placeholder"
    assert web_search(Resolver(web_key=WEB_KEY, web_url=SecretUnavailable("web_url", "auth_failed"))) is False, \
        "only the not-configured answer falls back to the default origin"
    assert web_search(Resolver(web_key=WEB_KEY, web_url=RuntimeError("boom"))) is False
    assert web_search(Resolver(WATERCRAWL_API_KEY="changeme"), web=False, spec_web=True) is False
    assert web_search(Resolver(), web=False, spec_web=True) is False               # selected by the spec, no key anywhere
    assert web_search(Resolver(WATERCRAWL_API_KEY=WEB_KEY), web=False, spec_web=False) is False, "web search is not on at all"
