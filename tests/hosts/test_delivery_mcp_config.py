"""phase 2, the parts of the MCP server that need no host: the delivery file's two keys, the agent's nginx, the Origin rule, the
numbers (docs/REFERENCE-PARAMETERS.md "Developer platform") and the dependency boundary."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from pydantic import ValidationError

from agentogami.hosts.delivery import DeliveryConfig
from agentogami.hosts.developer_gateway import allowed_call, origin_allowed
from agentogami.hosts.package import _nginx

ROOT = Path(__file__).resolve().parents[2]


def test_mcp_is_off_unless_the_file_says_so_and_the_purpose_is_bounded():
    assert DeliveryConfig().mcp is False and DeliveryConfig().agent_purpose is None
    assert DeliveryConfig.model_validate({"mcp": True, "agent_purpose": "x" * 280}).agent_purpose == "x" * 280
    for bad in ({"mcp": "yes"}, {"mcp": 1}, {"agent_purpose": ""}, {"agent_purpose": "x" * 281}, {"agent_purpose": 5}, {"mcpp": True}):
        with pytest.raises(ValidationError):
            DeliveryConfig.model_validate(bad)


def test_the_agents_nginx_proxies_exactly_mcp_unbuffered_and_no_other_mcp_path():
    text = _nginx()
    block = re.search(r"location = /mcp \{(.*?)\n    \}", text, re.S)
    assert block is not None, "an exact location: /mcp itself and nothing under it"
    assert "proxy_pass http://app:" in block.group(1) and "proxy_buffering off;" in block.group(1) and "proxy_read_timeout 3600s;" in block.group(1)
    assert "proxy_set_header Host $host;" in block.group(1)
    assert not re.search(r"location (~ )?(\^)?/mcp", text.replace("location = /mcp", "")), "no prefix or regex location for /mcp"


@pytest.mark.parametrize("origin,host,public,allowed", [
    (None, "agent.test", None, True), ("https://agent.test", "agent.test", None, True), ("http://AGENT.test:8080", "agent.test", None, True),
    ("https://agent.test", "agent.test:8443", None, True), ("https://app.example.test", "aklive-x-ui:8080", "https://app.example.test", True),
    ("https://evil.net", "agent.test", None, False), ("https://agent.test.evil.net", "agent.test", None, False),
    ("https://agent.test@evil.net", "agent.test", None, False), ("null", "agent.test", None, False), ("", "agent.test", None, False),
    ("file://", "agent.test", None, False), ("javascript:alert(1)", "agent.test", None, False), ("https://agent.test/path", "agent.test", None, False),
    ("https://agent.test?x=1", "agent.test", None, False), ("https://agent.test", None, None, False), ("https://agent.test", "", None, False),
    ("https://[::1]", "[::1]:8000", None, True), ("ftp://agent.test", "agent.test", None, False),
    ("https://app.example.test.evil.net", "aklive-x-ui:8080", "https://app.example.test", False)])
def test_origin_allowed(origin, host, public, allowed):
    assert origin_allowed(origin, host, public_url=public) is allowed


def test_the_assertion_reaches_post_mcp_and_no_other_method_or_path_of_it():
    assert allowed_call("POST", "/mcp")
    for method, path in (("GET", "/mcp"), ("DELETE", "/mcp"), ("PUT", "/mcp"), ("POST", "/mcp/"), ("POST", "/mcp/x"), ("POST", "/mcpx"), ("POST", "/MCP")):
        assert not allowed_call(method, path), (method, path)


def test_every_number_of_the_server_is_a_labelled_row_of_the_reference_parameters():
    from agentogami.hosts import delivery_mcp
    table = (ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
    for name, value in (("ASK_WAIT_S", 50), ("GET_RUN_MAX_WAIT_S", 60), ("PROGRESS_EVERY_S", 10), ("agent_purpose", 280)):
        assert re.search(rf"`{name}`[^\n]*NET-NEW", table), name
    assert (delivery_mcp.ASK_WAIT_S, delivery_mcp.GET_RUN_MAX_WAIT_S, delivery_mcp.PROGRESS_EVERY_S) == (50.0, 60, 10.0)
    assert delivery_mcp.ASK_WAIT_S < 100, "Cloudflare cuts a request that is silent for 100 s"


def test_a_host_without_mcp_true_never_imports_the_mcp_module():
    import subprocess
    import sys
    code = ("import sys; from agentogami.hosts import api, delivery, delivery_openai, developer_gateway; "
            "print('agentogami.hosts.delivery_mcp' in sys.modules)")
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=ROOT, env={"PYTHONPATH": str(ROOT), "PATH": "/usr/bin"})
    assert done.returncode == 0, done.stderr
    assert done.stdout.split() == ["False"], "the module (and its session manager) is imported only when a delivery file says mcp: true"


def test_a_cookie_alone_is_no_credential_even_where_the_authenticator_would_take_it():
    """The appliance owner's session cookie authenticates `/api` routes; here it must not (a page of another site could ride it): a
    request with no `Authorization: Bearer` and no gateway assertion is the 401 before the authenticator is asked."""
    import asyncio
    from types import SimpleNamespace

    import httpx

    from agentogami.contracts import Principal, PrincipalKind
    from agentogami.hosts.delivery_mcp import McpEndpoint

    asked: list[str] = []
    who = Principal(client_id="c1", tenant_id="t1", subject_id="owner", kind=PrincipalKind.USER, scopes=frozenset({"text.read"}))

    class CookieAuth:
        gateway = None

        def authenticate(self, request):
            asked.append("asked")
            return who       # a cookie (or anything) signs in

    kernel = SimpleNamespace(spec=SimpleNamespace(name="bakery", audience="customer", capabilities={}))
    endpoint = McpEndpoint(kernel, CookieAuth(), DeliveryConfig(mcp=True))

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=endpoint), base_url="http://agent.test") as client:
            body = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
            cookie = await client.post("/", headers={"Cookie": "owner_session=abc", "Content-Type": "application/json",
                                                     "Accept": "application/json, text/event-stream"}, json=body)
            basic = await client.post("/", headers={"Authorization": "Basic YTpi", "Content-Type": "application/json",
                                                    "Accept": "application/json, text/event-stream"}, json=body)
            return cookie, basic

    cookie, basic = asyncio.run(go())
    assert cookie.status_code == basic.status_code == 401 and asked == []
    assert cookie.headers["www-authenticate"] == basic.headers["www-authenticate"] == 'Bearer realm="agentogami"', "no bearer token came: no error="
    assert cookie.content == basic.content


if (ROOT / "docs" / "ops" / "DEVOPS-HANDOVER.md").is_file():
    def test_the_devops_handover_has_a_smoke_check_that_runs_in_bash_the_oauth_probe_rule_and_the_site_gate():
        text = (ROOT / "docs" / "ops" / "DEVOPS-HANDOVER.md").read_text(encoding="utf-8")
        section = text[text.index("**The MCP smoke check (phase 2)**"):text.index("## 6. Gmail login")]
        assert 'H=(-H "Authorization: Bearer alk_..."' in section and section.count('"${H[@]}"') >= 4, "an array, expanded as one word per argument"
        assert "H='-H" not in section, "a quoted string of options would reach curl as ONE argument"
        assert "/.well-known/oauth-" in text and "404" in text[text.index("/.well-known/oauth-"):text.index("/.well-known/oauth-") + 700]
        assert "NOT the single-page app" in text
        step = text[text.index("10. **The website's Developers page**"):text.index("Check it works:")]
        assert "/developers/mcp" in step and "Stop and a Start" in step and "phase 2 is live" in step and '"Coming"' in step

def test_the_upstream_numbers_are_labelled_and_the_pool_rationale_says_what_really_happened():
    table = (ROOT / "docs" / "REFERENCE-PARAMETERS.md").read_text(encoding="utf-8")
    for name in ("UPSTREAM_CONCURRENT", "UPSTREAM_CONNECTIONS"):
        assert re.search(rf"`{name}`[^\n]*\*\*NET-NEW\*\*", table), name
    assert "far above the 4-in-flight rule" not in table, "the old rationale was wrong: long polls filled the shared pool"
    from agentogami.hosts import agent_gateway
    assert (agent_gateway.UPSTREAM_CONCURRENT, agent_gateway.UPSTREAM_CONNECTIONS) == (40, 50)
