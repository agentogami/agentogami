"""05.53 in `agentogami package`: the chat page, the widget script and the proxy routes of a delivered agent.

- A project with a delivery file that has a widget needs `chat.html` and `widget.js` in the built page, or the package
  is refused with nothing written; the secret names the file holds reach `app.env.example` (names only, never a value).
- nginx serves `/chat` and `/widget.js` and proxies `/widget/` and `/v1/` to the app unbuffered; a project with no delivery
  file packages as before (no `chat.html` needed).
- An internal agent with a widget block never reaches nginx: the package refuses it.
"""

from __future__ import annotations

import yaml
from test_package import _package, assets, project  # noqa: F401

from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef

SESSION = variable_for(SecretRef(secret="widget/session"))
IDENTITY = variable_for(SecretRef(secret="widget/identity"))


def widget_file(project, **widget):
    deploy = project / "deploy" / "prod.yaml"
    data = yaml.safe_load(deploy.read_text())
    data["channels"] = ["public_widget"]
    deploy.write_text(yaml.safe_dump(data, sort_keys=False))
    block = {"public_key": "pk_live_0123456789abcdef", "allowed_origins": ["https://shop.example.com"], "account": "t1",
             "scopes": [], "session_secret": {"secret": "widget/session"},
             "identity_secret": {"secret": "widget/identity"}, **widget}
    (project / "deploy" / "prod.delivery.yaml").write_text(yaml.safe_dump({"docs": True, "widget": block}))


def test_package_serves_the_chat_page_and_widget_and_proxies_their_routes(project, assets, tmp_path):
    ui, _ = assets
    widget_file(project)
    (ui / "chat.html").write_text("<!doctype html><title>chat</title>")
    (ui / "widget.js").write_text("/* widget */")
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    conf = (out / "nginx.conf").read_text()
    for location in ("location /widget/", "location /v1/", "location = /mcp", "location = /chat", "location = /widget.js"):
        assert location in conf, location
    assert conf.count("proxy_pass http://app:8000") == 7 and conf.count("proxy_buffering off") == 7  # /api, the attachment upload route, /widget/, /v1/, 's /mcp, 05.56's /c/ and 's Google callback
    assert "try_files /chat.html =404" in conf and "try_files /widget.js =404" in conf
    env_example = (out / "app.env.example").read_text()
    assert f"{SESSION}=" in env_example and f"{IDENTITY}=" in env_example
    assert "pk_live_" not in env_example, "no public key or value in the env example"
    assert (out / "ui" / "chat.html").is_file() and (out / "ui" / "widget.js").is_file()
    assert (out / "project" / "deploy" / "prod.delivery.yaml").is_file(), "the delivery file travels with the project"
    assert "/widget.js" in (out / "RUNBOOK.md").read_text()


def test_package_without_a_delivery_file_needs_no_chat_page(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    assert "app.env.example" in {path.name for path in out.iterdir()}
    assert SESSION not in (out / "app.env.example").read_text()


def test_package_refuses_a_widget_project_without_the_built_widget(project, assets, tmp_path, capsys):
    widget_file(project)
    code, out = _package(project, assets, tmp_path)
    assert code != 0 and not out.exists(), "nothing is written"
    assert "chat.html" in capsys.readouterr().err


def test_package_refuses_an_internal_agent_with_a_widget(project, assets, tmp_path, capsys):
    ui, _ = assets
    (ui / "chat.html").write_text("x")
    (ui / "widget.js").write_text("x")
    widget_file(project)
    agent = project / "agent.yaml"
    data = yaml.safe_load(agent.read_text())
    data["audience"] = "internal"
    agent.write_text(yaml.safe_dump(data, sort_keys=False))
    code, out = _package(project, assets, tmp_path)
    assert code != 0 and not out.exists()
    # `validate`'s own rule (internal agents take no customer channel) refuses it before any delivery file is read.
    assert "is refused" in capsys.readouterr().err


def test_package_turns_on_proxy_trust_for_the_rate_limit_address(project, assets, tmp_path):
    """The app limits per client address; behind the package's nginx (which sets X-Forwarded-For to $remote_addr) the
    Dockerfile says so, and nowhere else is the header trusted (hosts/delivery_limits.py)."""
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    assert "ENV AGENTOGAMI_TRUST_PROXY=1" in (out / "Dockerfile").read_text()
    assert "proxy_set_header X-Forwarded-For $remote_addr;" in (out / "nginx.conf").read_text()


def test_runbook_says_never_to_publish_the_app_port_and_what_a_proxy_in_front_does(project, assets, tmp_path):
    """Review N1: the proxy trust is a property of the deployment, so the runbook states it."""
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    runbook = (out / "RUNBOOK.md").read_text()
    assert "Never publish the app's own port" in runbook and "real_ip" in runbook and "shares that proxy's address" in runbook
    import yaml
    app = yaml.safe_load((out / "compose.yaml").read_text())["services"]["app"]
    assert "ports" not in app, "the app service publishes no port; only nginx does"


def test_package_proxies_the_helper_link_without_logging_it_and_hands_the_app_its_egress_ip(project, assets, tmp_path):
    """05.56: `/c/{token}` is a bearer secret in the address. nginx proxies that one path to the app and does not access-log it;
    the image carries the fixed egress IP the guided steps and the helper's page show (only when it was supplied)."""
    code, out = _package(project, assets, tmp_path, "--egress-ip", "203.0.113.7")
    assert code == 0
    conf = (out / "nginx.conf").read_text()
    block = conf[conf.index("location /c/ {"):]
    block = block[:block.index("}")]
    assert "access_log off;" in block and "error_log /dev/null;" in block and "proxy_pass http://app:" in block and "X-Forwarded-For $remote_addr" in block
    assert "ENV AGENTOGAMI_EGRESS_IP=203.0.113.7" in (out / "Dockerfile").read_text()
    assert "do not paste such a link" in (out / "RUNBOOK.md").read_text()
    code, none = _package(project, assets, tmp_path, out="none")
    assert code == 0 and "AGENTOGAMI_EGRESS_IP" not in (none / "Dockerfile").read_text()


def test_runbook_names_the_knowledge_load_only_for_a_project_that_carries_knowledge(project, assets, tmp_path):
    """The operator's step is in the runbook when, and only when, the project has `knowledge/`."""
    code, plain = _package(project, assets, tmp_path, out="plain")
    assert code == 0 and "knowledge load" not in (plain / "RUNBOOK.md").read_text()
    (project / "knowledge" / "site").mkdir(parents=True)
    (project / "knowledge" / "site" / "manifest.json").write_text("{}")
    code, loaded = _package(project, assets, tmp_path, out="loaded")
    runbook = (loaded / "RUNBOOK.md").read_text()
    assert code == 0 and "docker compose exec app agentogami knowledge load --env prod" in runbook and "--dry-run" in runbook
    assert runbook.index("docker compose up -d --wait") < runbook.index("knowledge load")


def test_nginx_does_not_log_the_google_callbacks_code_and_state_and_proxies_it_like_api():
    """review finding 4: Google's callback carries the sign-in `code` and `state` in its query string. An exact location
    (it wins over `/api/`) that is neither access-logged nor error-logged, with the proxy settings of `/api/`."""
    from agentogami.hosts.package import _nginx

    conf = _nginx()

    def block(opening: str) -> str:
        text = conf[conf.index(opening):]
        return text[:text.index("}")]

    callback = block("location = /api/auth/google/callback {")
    assert "access_log off;" in callback and "error_log /dev/null;" in callback
    proxy = [line.strip() for line in block("location /api/ {").splitlines()[1:] if line.strip()]
    assert proxy and all(line in [x.strip() for x in callback.splitlines()] for line in proxy), "the same proxy settings as /api/"
    assert conf.count("access_log off;") == 2  # /c/ and the callback, and nothing else is silenced
