"""T05.52a and T05.52b, `agentogami package` (work item 05.52; release.md section 4).

`package` writes, from a client project (the exported ladder project is `agentogami new`'s layout), a Dockerfile on a
digest-pinned base image, a hardened Compose file with three services (the app: one host and its worker; Postgres with
pgvector; the chat page) and a runbook. `--up` is a local try: it builds, boots, migrates (`migrate`, then
`migrate --contract`), runs a smoke chat, and writes a delivery receipt only after reading the image digest and the
health check back. These tests run `main(argv)` in-process in a temporary folder; the Docker CLI is a fake that records
its calls (the real try is `agentogami package --up`, recorded in the item's evidence).
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

import pytest
import yaml

import agentogami
from agentogami.hosts import package as package_module
from agentogami.hosts.cli import main

PLANTED_KEY = "sk-planted-Hq7w3n-package-key-5e0a92"
PLANTED_DSN = "postgresql://planted-user:Zk9fQ2-package-dsn-81c4d7@db.invalid/planted"
PINNED = re.compile(r"@sha256:[0-9a-f]{64}$")
VERSION = agentogami.__version__
REPO = Path(agentogami.__file__).resolve().parent.parent


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A generated client project with planted env files, and the planted values in this process's environment."""
    root = tmp_path / "acme-agent"
    assert main(["new", "acme-agent", "--dir", str(root)]) == 0
    (root / ".env").write_text(f"AGENTOGAMI_SECRET_ANTHROPIC_API_KEY={PLANTED_KEY}\n")
    (root / "deploy" / "prod.env").write_text(f"POSTGRES_DSN={PLANTED_DSN}\n")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ANTHROPIC_API_KEY", PLANTED_KEY)
    monkeypatch.setenv("AGENTOGAMI_SECRET_POSTGRES_DSN", PLANTED_DSN)
    return root


@pytest.fixture
def assets(tmp_path):
    """A built chat page and a wheel of the running release (its bytes are never opened, only hashed)."""
    ui = tmp_path / "assets" / "dist"
    (ui / "assets").mkdir(parents=True)
    (ui / "index.html").write_text("<!doctype html><title>chat</title>")
    (ui / "assets" / "app.js").write_text("console.log(1)")
    wheel = tmp_path / "assets" / f"agentogami-{VERSION}-py3-none-any.whl"
    wheel.write_bytes(b"not a real wheel, hashed only")
    return ui, wheel


def _package(project, assets, tmp_path, *extra, out="out"):
    ui, wheel = assets
    target = tmp_path / out
    code = main(["package", str(project), "--out", str(target), "--ui-dist", str(ui), "--wheel", str(wheel), *extra])
    return code, target


class _ComposeLoader(yaml.SafeLoader):
    """Compose's merge tags (`!override`) read as their plain value."""


_ComposeLoader.add_multi_constructor("!", lambda loader, suffix, node: loader.construct_sequence(node)
                                     if isinstance(node, yaml.SequenceNode) else loader.construct_mapping(node))


def _compose(out: Path) -> dict:
    return yaml.safe_load((out / "compose.yaml").read_text())


def _tree_text(out: Path) -> str:
    return "\n".join(path.name + "\n" + path.read_text(errors="ignore") for path in sorted(out.rglob("*")) if path.is_file())


# ---- T05.52a ---------------------------------------------------------------------------------------------------


def test_package_writes_hardened_compose_without_secrets(project, assets, tmp_path, capsys):
    code, out = _package(project, assets, tmp_path, "--egress-ip", "203.0.113.7")
    assert code == 0, capsys.readouterr().err
    compose = _compose(out)
    assert set(compose["services"]) == {"app", "postgres", "ui"}
    for name, service in compose["services"].items():
        assert service["cap_drop"] == ["ALL"], name
        assert "no-new-privileges:true" in service["security_opt"], name
        assert service["read_only"] is True, name
        assert service["healthcheck"]["test"], name
        assert service.get("privileged") is not True and "cap_add" not in service, name
        assert "network_mode" not in service and "pid" not in service, name
        assert PINNED.search(service["image"]) or name == "app", name  # the app's image is built from a pinned base
    published = [port for service in compose["services"].values() for port in service.get("ports", [])]
    assert published and all(str(port).startswith("127.0.0.1:") for port in published)
    assert "ports" not in compose["services"]["postgres"] and "ports" not in compose["services"]["app"]
    assert compose["services"]["app"]["env_file"] == ["app.env"]
    assert compose["services"]["postgres"]["env_file"] == ["db.env"]
    # Secrets by env file only: nothing in `environment` is a secret, and the files named are not written.
    assert not (out / "app.env").exists() and not (out / "db.env").exists()
    for service in compose["services"].values():
        assert not any("SECRET" in str(key).upper() or "PASSWORD" in str(key).upper()
                       for key in (service.get("environment") or {}))
    example = (out / "app.env.example").read_text()
    assert "AGENTOGAMI_SECRET_ANTHROPIC_API_KEY=" in example and "AGENTOGAMI_SECRET_POSTGRES_DSN=" in example
    assert all(line.split("=", 1)[1] == "" for line in example.splitlines() if line and not line.startswith("#"))
    # Nothing planted reaches the package: no env file copied, no value written anywhere.
    everything = _tree_text(out)
    assert PLANTED_KEY not in everything and PLANTED_DSN not in everything and "Zk9fQ2" not in everything
    assert not [path for path in out.rglob("*") if path.is_file() and (path.name == ".env" or (
        path.suffix == ".env"))]
    ignore = (out / ".dockerignore").read_text().split()
    assert ".env" in ignore and "*.env" in ignore
    capture = capsys.readouterr()
    assert PLANTED_KEY not in capture.out + capture.err


CREDENTIAL_FILES = [".npmrc", ".netrc", ".pypirc", "server.pem", "tls.key", "ca.crt", "bundle.p12", "id_rsa", "id_rsa.pub",
                    "id_ed25519", "credentials.json", "credentials", "api.token", "auth.json", ".env.production", "prod.env",
                    "secrets/db.txt", ".ssh/config", "deploy/secrets/key.txt", "src/acme_agent/tls.key", "src/.npmrc"]


def test_package_copies_no_credential_file_wherever_it_sits(project, assets, tmp_path):
    marker = "PLANTED-credential-marker-3d91"
    for name in CREDENTIAL_FILES:
        path = project / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(marker)
    (project / "notes.txt").write_text("ordinary file")  # an ordinary file is still copied
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    for name in CREDENTIAL_FILES:
        assert not (out / "project" / name).exists(), name
    assert (out / "project" / "notes.txt").read_text() == "ordinary file"
    assert marker not in _tree_text(out)
    ignore = (out / ".dockerignore").read_text().split()
    assert "**/.env" in ignore and "**/*.pem" in ignore and "**/.npmrc" in ignore


def test_package_dockerfile_is_pinned_unprivileged_and_bakes_no_secret(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    text = (out / "Dockerfile").read_text()
    lines = text.splitlines()
    froms = [line for line in lines if line.startswith("FROM ")]
    assert froms and all(PINNED.search(line.split()[1]) for line in froms)
    assert re.search(r"^USER \S+", text, re.M) and "USER root" not in lines
    assert not [line for line in lines if re.match(r"^(ENV|ARG)\b.*(SECRET|PASSWORD|TOKEN|KEY|DSN)", line, re.I)]
    assert hashlib.sha256(assets[1].read_bytes()).hexdigest() in text
    assert any(line.startswith("HEALTHCHECK") for line in lines)
    assert (out / "wheels" / assets[1].name).read_bytes() == assets[1].read_bytes()
    assert (out / "project" / "agent.yaml").is_file() and not (out / "project" / ".env").exists()
    assert not (out / "project" / "deploy" / "prod.env").exists()


def test_package_health_check_is_the_hosts_healthz_not_a_tcp_connect(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    probe = _compose(out)["services"]["app"]["healthcheck"]["test"]
    assert probe[:3] == ["CMD", "python", "-c"] and "/api/healthz" in probe[3]
    assert "create_connection" not in probe[3] and "'ok'" in probe[3]
    dockerfile = (out / "Dockerfile").read_text()
    assert "HEALTHCHECK" in dockerfile and "/api/healthz" in dockerfile
    assert "TCP connect" not in (out / "RUNBOOK.md").read_text()
    # The probe is real Python that exits 0 only for status ok (a stub server answers each case).
    import http.server, subprocess, sys, threading
    for status, body, expect in ((200, b'{"status": "ok"}', 0), (200, b'{"status": "degraded"}', 1),
                                 (503, b'{"status": "degraded"}', 1)):
        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(status); self.send_header("Content-Type", "application/json"); self.end_headers()
                self.wfile.write(body)
            def log_message(self, *args): pass
        server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        code = subprocess.run([sys.executable, "-c", probe[3].replace("8000", str(server.server_port))]).returncode
        server.shutdown()
        assert code == expect, (status, body)


def test_package_ui_serves_the_build_and_proxies_api_without_buffering(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    conf = (out / "nginx.conf").read_text()
    assert "location /api/" in conf and "proxy_pass http://app:8000" in conf
    assert "proxy_buffering off" in conf  # the run events are an SSE stream
    assert "server_tokens off;" in conf
    csp = re.search(r"add_header Content-Security-Policy \"([^\"]+)\" always;", conf)
    assert csp, "a Content-Security-Policy header"
    for directive in ("default-src 'self'", "connect-src 'self'", "frame-ancestors 'none'"):
        assert directive in csp.group(1)
    assert "unsafe-eval" not in csp.group(1) and "*" not in csp.group(1)
    assert (out / "ui" / "index.html").is_file()
    ui = _compose(out)["services"]["ui"]
    assert all(str(volume).endswith(":ro") for volume in ui["volumes"])


def test_package_networks_ui_reaches_only_app_and_only_app_reaches_postgres(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    compose = _compose(out)
    services = compose["services"]
    networks = {name: set(service.get("networks", [])) for name, service in services.items()}
    assert networks["postgres"] and networks["ui"] and networks["app"]
    assert not networks["ui"] & networks["postgres"]
    assert networks["app"] & networks["ui"] and networks["app"] & networks["postgres"]
    assert compose["networks"]["backend"]["internal"] is True  # the database has no route out
    assert networks["postgres"] == {"backend"} and all(n in compose["networks"] for s in networks.values() for n in s)


def test_package_refuses_an_unpinned_base_image_and_writes_nothing(project, assets, tmp_path, capsys):
    for bad in ("python:3.12-slim", "python:3.12-slim@sha256:abc", "python@sha256:" + "z" * 64, "python:latest"):
        code, out = _package(project, assets, tmp_path, "--base-image", bad)
        assert code == 2, bad
        assert "digest" in capsys.readouterr().err
        assert not out.exists()


def test_package_refuses_an_inline_secret_in_the_deploy_file(project, assets, tmp_path, capsys):
    deploy = project / "deploy" / "prod.yaml"
    before = deploy.read_text()
    deploy.write_text(before.replace("api_key: { secret: anthropic_api_key }", f"api_key: {PLANTED_KEY}"))
    assert deploy.read_text() != before
    code, out = _package(project, assets, tmp_path)
    assert code == 2 and not out.exists()
    capture = capsys.readouterr()
    assert "agentogami package: agent.yaml or deploy/prod.yaml is refused" in capture.err
    assert "agentogami check --env prod" in capture.err and "invalid choice" not in capture.err
    assert PLANTED_KEY not in capture.out + capture.err


def test_package_refuses_a_wheel_that_is_not_the_pinned_release(project, assets, tmp_path, capsys):
    ui, wheel = assets
    other = wheel.with_name("agentogami-9.9.9-py3-none-any.whl")
    other.write_bytes(wheel.read_bytes())
    code, out = _package(project, (ui, other), tmp_path)
    assert code == 2 and not out.exists()
    assert "9.9.9" in capsys.readouterr().err


def test_package_leaves_sys_path_and_modules_as_it_found_them(project, assets, tmp_path):
    import sys
    path_before, modules_before = list(sys.path), set(sys.modules)
    code, _out = _package(project, assets, tmp_path)
    assert code == 0 and sys.path == path_before
    assert not [name for name in set(sys.modules) - modules_before if name.split(".")[0] == "acme_agent"]


def test_package_never_overwrites(project, assets, tmp_path, capsys):
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "keep.txt").write_text("mine")
    code, out = _package(project, assets, tmp_path)
    assert code == 2 and (out / "keep.txt").read_text() == "mine" and not (out / "compose.yaml").exists()
    err = capsys.readouterr().err
    assert "agentogami package: --out:" in err and "is not empty" in err and "invalid choice" not in err


def test_package_has_no_offline_provider_in_the_deliverable(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    # The package's own files (the client's copied project is the client's, and says what it likes).
    text = "\n".join(path.read_text().lower() for path in out.iterdir() if path.is_file())
    assert "fake" not in text and "offline" not in text and "smoke" not in text
    assert not (out / ".smoke").exists()


def test_runbook_names_one_container_per_client_the_egress_ip_and_the_migration_order(project, assets, tmp_path):
    code, out = _package(project, assets, tmp_path, "--egress-ip", "203.0.113.7")
    assert code == 0
    runbook = (out / "RUNBOOK.md").read_text()
    assert "one container per client" in runbook.lower()
    assert "203.0.113.7" in runbook and "Fixed egress IP" in runbook
    assert runbook.index("agentogami migrate --env prod`") < runbook.index("agentogami migrate --env prod --contract")
    code, other = _package(project, assets, tmp_path, out="other")
    assert code == 0 and "NOT YET SUPPLIED" in (other / "RUNBOOK.md").read_text()
    code, bad = _package(project, assets, tmp_path, "--egress-ip", "not-an-ip", out="bad")
    assert code == 2 and not bad.exists()


def test_chat_page_dev_proxy_reaches_the_host_api():
    config = (REPO / "ui" / "vite.config.ts").read_text()
    # 05.22 (de0868cc): the proxy target is `api`, which AGENTOGAMI_API_URL may point elsewhere (the Ring-3 run points it at
    # serve_offline); without it the target is still the host's default port.
    assert re.search(r'const api = process\.env\.AGENTOGAMI_API_URL \?\? "http://127\.0\.0\.1:8000";', config)
    assert re.search(r'proxy:\s*\{\s*"/api":\s*api,', config)
    # the chat page's own calls go to /widget/v1 (ui/src/chat/api.ts), so the dev proxy must forward that path too,
    # as the packaged nginx does; without it the page loads in dev and every call returns the dev server's 404
    assert "/widget/v1" in (REPO / "ui" / "src" / "chat" / "api.ts").read_text()
    assert re.search(r'"/widget":\s*api', config)


# ---- T05.52b ---------------------------------------------------------------------------------------------------

DIGEST = "sha256:" + "a1" * 32


class FakeDocker:
    """The Docker CLI, recorded. `health` answers `docker inspect`'s health status, `digest` the image read-back."""

    def __init__(self, *, health="healthy", digest=DIGEST, fail_on=None, running=None):
        self.health, self.digest, self.fail_on, self.calls = health, digest, fail_on, []
        self.running = digest if running is None else running  # the image the container runs
        self.overlay = self.smoke_deploy = ""  # the .smoke/ files as they were while the stack was up

    def __call__(self, args, *, timeout=600):
        args = list(args)
        self.calls.append(args)
        for arg in args:
            if arg.endswith("compose.smoke.yaml") and not self.overlay:
                folder = Path(arg).parent
                self.overlay = (folder / "compose.smoke.yaml").read_text()
                self.smoke_deploy = next(folder.glob("deploy-*.yaml")).read_text()
        if self.fail_on and self.fail_on in args:
            return 1, "boom"
        if args[:2] == ["image", "inspect"]:
            return (0, self.digest) if self.digest else (1, "")
        if args[:1] == ["inspect"]:
            return 0, self.running if "{{.Image}}" in args else self.health
        if "ps" in args and "-q" in args:
            return 0, "cafebabe"
        return 0, ""

    def verbs(self):
        return [next((word for word in call if word in {"build", "up", "run", "down", "ps"}), call[0]) for call in self.calls]


def _up(project, assets, tmp_path, docker, smoke=lambda url, token: (True, "ok"), **kw):
    out = tmp_path / "out"
    if not out.exists():
        code, out = _package(project, assets, tmp_path)
        assert code == 0
    result = package_module.up(out, docker=docker, smoke=smoke, project_name="agentogami-pkg-test", **kw)
    return out, result


def test_package_receipt_needs_boot_and_read_back(project, assets, tmp_path):
    docker = FakeDocker()
    out, result = _up(project, assets, tmp_path, docker)
    assert result.ok, result.reason
    receipt = json.loads((out / "receipt.json").read_text())
    assert receipt["status"] == "smoke_passed"
    assert receipt["image"]["digest"] == DIGEST and receipt["health"] == {"service": "app", "status": "healthy"}
    assert receipt["steps"] == {"built": True, "booted": True, "migrated": True, "smoke_passed": True}
    assert receipt["provider"] == "offline-smoke" and receipt["agentogami_version"] == VERSION
    assert PLANTED_KEY not in json.dumps(receipt)
    # build, then the database, then migrate and migrate --contract, then the stack, then smoke.
    verbs = docker.verbs()
    assert verbs.index("build") < verbs.index("up") < verbs.index("run")
    migrations = [" ".join(call) for call in docker.calls if "agentogami" in call and "migrate" in call]
    assert len(migrations) == 2 and "--contract" not in migrations[0] and migrations[1].endswith("--contract")
    first_up_all = max(i for i, verb in enumerate(verbs) if verb == "up")
    assert verbs.index("run") < first_up_all  # the stack starts after both migrations
    assert verbs[-1] == "down"  # a local try tears down


def test_package_receipt_is_not_written_for_a_container_that_fails_its_health_check(project, assets, tmp_path):
    out, result = _up(project, assets, tmp_path, FakeDocker(health="unhealthy"))
    assert not result.ok and "health" in result.reason
    assert not (out / "receipt.json").exists()


def test_package_receipt_is_not_written_without_the_image_digest(project, assets, tmp_path):
    out, result = _up(project, assets, tmp_path, FakeDocker(digest=""))
    assert not result.ok and "digest" in result.reason and not (out / "receipt.json").exists()
    out, result = _up(project, assets, tmp_path, FakeDocker(digest="latest"))
    assert not result.ok and not (out / "receipt.json").exists()


def test_package_receipt_is_not_written_when_the_container_runs_another_image(project, assets, tmp_path):
    out, result = _up(project, assets, tmp_path, FakeDocker(running="sha256:" + "b2" * 32))
    assert not result.ok and "image" in result.reason and not (out / "receipt.json").exists()


def test_package_receipt_is_not_written_when_the_smoke_chat_or_a_step_fails(project, assets, tmp_path):
    out, result = _up(project, assets, tmp_path, FakeDocker(), smoke=lambda url, token: (False, "run failed"))
    assert not result.ok and not (out / "receipt.json").exists()
    for step in ("build", "run", "--wait"):
        docker = FakeDocker(fail_on=step)
        out, result = _up(project, assets, tmp_path, docker)
        assert not result.ok and not (out / "receipt.json").exists(), step
        assert docker.verbs()[-1] == "down", step  # a failed try is still torn down


def test_up_smoke_overlay_is_a_separate_file_the_deliverable_never_names(project, assets, tmp_path):
    docker = FakeDocker()
    out, result = _up(project, assets, tmp_path, docker)
    assert result.ok, result.reason
    base = (out / "compose.yaml").read_text()
    overlay = yaml.load(docker.overlay, _ComposeLoader)  # read while the stack was up
    assert "fake-gateway" in overlay["services"] and "fake-gateway" not in base and ".smoke" not in base
    assert overlay["services"]["fake-gateway"]["networks"] == ["edge"]
    assert yaml.safe_load(docker.smoke_deploy)["providers"]["anthropic"]["base_url"].startswith("http://fake-gateway:")
    assert any("compose.smoke.yaml" in " ".join(call) for call in docker.calls)
    assert all(str(port).startswith("127.0.0.1:") for service in overlay["services"].values()
               for port in service.get("ports", []))
    # The throwaway values and the stand-in are gone once the try is torn down: the folder can be shipped.
    assert not (out / ".smoke").exists() and not (out / "app.env").exists()
    assert (out / "receipt.json").is_file()
    assert "smoke" not in "\n".join(path.read_text().lower() for path in out.iterdir() if path.is_file()
                                    and path.name not in {"receipt.json", ".dockerignore"})


def test_up_removes_the_smoke_folder_also_after_a_failure(project, assets, tmp_path):
    out, result = _up(project, assets, tmp_path, FakeDocker(fail_on="build"))
    assert not result.ok and not (out / ".smoke").exists()
    out, result = _up(project, assets, tmp_path, FakeDocker(), smoke=lambda url, token: (False, "no"))
    assert not result.ok and not (out / ".smoke").exists()


def test_up_with_keep_leaves_the_smoke_folder_for_the_running_stack(project, assets, tmp_path):
    _out, result = _up(project, assets, tmp_path, FakeDocker(), keep=True)
    assert result.ok and (_out / ".smoke" / "app.env").is_file()


def test_up_keeps_the_stack_only_when_asked(project, assets, tmp_path):
    docker = FakeDocker()
    _out, result = _up(project, assets, tmp_path, docker, keep=True)
    assert result.ok and "down" not in docker.verbs()


# ---- e2e golden bakery D6: the delivered agent answers from its documents with no manual step ----------------------


class KnowledgeDocker(FakeDocker):
    """A Docker whose `exec ... agentogami knowledge load --json` answers what the CLI prints (or fails)."""

    def __init__(self, *, embedded=3, load_code=0, **kw):
        super().__init__(**kw)
        self.embedded, self.load_code = embedded, load_code

    def __call__(self, args, *, timeout=600):
        if "knowledge" in args and "load" in args:
            self.calls.append(list(args))
            payload = {"dry_run": False, "indexes": [{"index": "client-knowledge", "sources": 1, "chunks": 3,
                                                       "embedded": self.embedded}]}
            return self.load_code, json.dumps(payload) if self.load_code == 0 else "embedding route refused (HTTP 401)"
        return super().__call__(args, timeout=timeout)


def _with_knowledge(project):
    folder = project / "knowledge" / "client-knowledge"
    folder.mkdir(parents=True)
    (folder / "manifest.json").write_text("{}")
    (folder / "chunks.jsonl").write_text("{}\n")


def test_up_loads_the_packages_knowledge_before_the_smoke_chat_and_records_it(project, assets, tmp_path):
    _with_knowledge(project)
    docker, order = KnowledgeDocker(), []
    out, result = _up(project, assets, tmp_path, docker, smoke=lambda url, token: order.append("smoke") or (True, "ok"))
    assert result.ok, result.reason
    load = next(call for call in docker.calls if "knowledge" in call)
    assert load[load.index("exec"):] == ["exec", "-T", "app", "agentogami", "knowledge", "load", "--env", "prod", "--json"]
    assert docker.calls.index(load) > docker.calls.index(next(c for c in docker.calls if "ps" in c and "-q" in c))
    assert json.loads((out / "package.json").read_text())["knowledge"] == {"indexes": ["client-knowledge"], "expected": False}
    assert json.loads((out / "receipt.json").read_text())["steps"]["knowledge_loaded"] == 3


@pytest.mark.parametrize("docker", [KnowledgeDocker(embedded=0), KnowledgeDocker(load_code=2)], ids=["empty-index", "load-fails"])
def test_up_fails_when_the_knowledge_did_not_land_in_the_index(project, assets, tmp_path, docker):
    _with_knowledge(project)
    smoked = []
    out, result = _up(project, assets, tmp_path, docker, smoke=lambda url, token: smoked.append(1) or (True, "ok"))
    assert not result.ok and "knowledge" in result.reason and not smoked and not (out / "receipt.json").exists()


def test_a_package_that_lists_knowledge_sources_but_carries_none_fails_the_try():
    from types import SimpleNamespace
    facts = package_module._knowledge_facts(Path("/nonexistent"), SimpleNamespace(
        capabilities={"retrieval": {"index": "client-knowledge", "sources": ["a" * 64]}}))
    assert facts == {"indexes": [], "expected": True}
    problem = package_module._load_knowledge(FakeDocker(), [], {"environment": "prod", "knowledge": facts}, {})
    assert problem and "no knowledge/ folder" in problem
    assert package_module._load_knowledge(FakeDocker(), [], {"environment": "prod", "knowledge": {"indexes": [], "expected": False}}, {}) is None


def test_the_smoke_gateway_embeds_so_the_knowledge_load_can_store_texts():
    namespace = {"__name__": "smoke"}
    exec(compile(package_module._FAKE_GATEWAY, "fake_gateway.py", "exec"), namespace)
    reply = namespace["embeddings"](json.dumps({"model": "m", "input": ["one", "two", "one"], "dimensions": 1536}).encode())
    vectors = [item["embedding"] for item in sorted(reply["data"], key=lambda item: item["index"])]
    assert len(vectors) == 3 and all(len(vector) == 1536 and sum(vector) == 1.0 for vector in vectors)
    assert vectors[0] == vectors[2] != vectors[1]


@pytest.mark.parametrize("wire", ["openai", "anthropic"])
def test_the_smoke_gateway_lists_its_model_so_the_key_check_passes(wire):
    """The appliance's model screen checks a key against smoke mode's stand-in (step 4); a 2xx that is not a model list
    checks no key (`kernel/gateway/probe.py`), so the stand-in answers its model list as the providers do."""
    import asyncio

    import httpx

    from agentogami.kernel.gateway.probe import probe_provider

    namespace = {"__name__": "smoke"}
    exec(compile(package_module._FAKE_GATEWAY, "fake_gateway.py", "exec"), namespace)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=namespace["app"])) as client:
            return await probe_provider(wire, f"http://stand-in/{wire}", "smoke-key-0123", model="stand-in", live=True,
                                        http_client=client)

    assert [(step.step, step.outcome) for step in asyncio.run(go())] == [("reach", "ok"), ("key", "ok"), ("live", "ok")]


# ---- RF-07 (review finding C-09) -----------------------------------------------------------------------------

def _proxied_env(dead_proxy: str) -> dict:
    """The environment Docker gives a container when the client's Docker has a proxy setting: every proxy variable names a
    proxy that is not there, and nothing excludes 127.0.0.1."""
    import os
    env = {key: value for key, value in os.environ.items() if "proxy" not in key.lower()}
    env.update({name: dead_proxy for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy")})
    return env


def _dead_proxy() -> str:
    import socket
    with socket.socket() as sock:   # a port that was free a moment ago and has no listener
        sock.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{sock.getsockname()[1]}"


def _stub_server(body: bytes = b'{"status": "ok"}'):
    import http.server, threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200); self.send_header("Content-Type", "application/json"); self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args): pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_the_app_health_probe_opens_loopback_without_any_proxy(project, assets, tmp_path):
    """C-09: Docker adds the client's proxy variables to a container, and `urlopen` follows them, so the old probe asked the
    proxy for 127.0.0.1, failed, and the app (and the `ui` service waiting for it) never turned healthy. The probe in the
    Dockerfile and in Compose both open loopback directly, as the appliance's does."""
    import subprocess, sys
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    probes = {"constant": package_module.HEALTH_PROBE, "compose": _compose(out)["services"]["app"]["healthcheck"]["test"][3]}
    dockerfile = next(line for line in (out / "Dockerfile").read_text().splitlines() if line.startswith("HEALTHCHECK"))
    probes["dockerfile"] = json.loads(dockerfile[dockerfile.index("CMD ") + 4:])[2]
    assert len(set(probes.values())) == 1
    dead = _dead_proxy()
    for status, body, expect in ((200, b'{"status": "ok"}', 0), (200, b'{"status": "degraded"}', 1)):
        server = _stub_server(body)
        try:
            run = subprocess.run([sys.executable, "-c", probes["constant"].replace(str(package_module.APP_PORT), str(server.server_port))],
                                 env=_proxied_env(dead), capture_output=True, timeout=30)
        finally:
            server.shutdown()
        assert run.returncode == expect, (body, run.stderr[-300:])
    assert "ProxyHandler({})" in probes["constant"]


def test_the_smoke_gateways_probe_opens_loopback_without_any_proxy(project, assets, tmp_path):
    import subprocess, sys
    docker = FakeDocker()
    _up(project, assets, tmp_path, docker)
    overlay = yaml.load(docker.overlay, Loader=_ComposeLoader)
    probe = overlay["services"]["fake-gateway"]["healthcheck"]["test"]
    assert probe[:3] == ["CMD", "python", "-c"] and "9000" in probe[3]
    server = _stub_server()
    try:
        run = subprocess.run([sys.executable, "-c", probe[3].replace("9000", str(server.server_port))],
                             env=_proxied_env(_dead_proxy()), capture_output=True, timeout=30)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-300:]
    assert "ProxyHandler({})" in probe[3]


def test_no_generated_probe_is_left_unchecked_and_the_chat_pages_names_the_direct_switch(project, assets, tmp_path):
    """The `ui` service's own check is busybox `wget`, which also follows `http_proxy`: `-Y off` (its switch) goes direct.
    Every healthcheck in the generated Compose file is either named here or does not open an HTTP socket."""
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    services = _compose(out)["services"]
    ui = services["ui"]["healthcheck"]["test"]
    assert ui[:2] == ["CMD", "wget"] and "-Y" in ui and ui[ui.index("-Y") + 1] == "off", ui
    other = {name: " ".join(service["healthcheck"]["test"]) for name, service in services.items() if name not in ("app", "ui")}
    assert all("pg_isready" in text for text in other.values()), other   # postgres: a socket on its own host, no HTTP


# The health checks of the generated file as they always were. The file also runs on servers nobody here controls, and a Docker
# Engine before 25 refuses `start_interval`, so this is what it holds unless the caller says the engine takes the faster one.
OLD_CHECKS = {"app": {"interval": "10s", "timeout": "4s", "retries": 5, "start_period": "40s"},
              "postgres": {"interval": "5s", "timeout": "4s", "retries": 20},
              "ui": {"interval": "10s", "timeout": "4s", "retries": 5}}
# What each allowed before `start_interval` was added: the failures counted before a service is called unhealthy,
# `start_period` + `retries` x `interval`, in seconds. A service may be probed more often while it starts, never given less time.
START_TIME_BEFORE = {"app": 40 + 5 * 10, "postgres": 20 * 5, "ui": 5 * 10}


def _seconds(text: str) -> int:
    assert text.endswith("s"), text
    return int(text[:-1])


def _checks_without_the_probe(compose: dict) -> dict:
    return {name: {key: value for key, value in service["healthcheck"].items() if key != "test"}
            for name, service in compose["services"].items()}


def test_the_generated_file_keeps_its_health_checks_as_they_were_for_every_docker_engine(project, assets, tmp_path):
    """`start_interval` makes `compose up` fail on a Docker Engine older than 25, and the downloadable file runs on servers we do not
    control: by default (the package, `agentogami package`) no health check has it, and the database and the chat page have no new start period."""
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    assert _checks_without_the_probe(_compose(out)) == OLD_CHECKS
    assert _checks_without_the_probe(package_module._compose("c", "img")) == OLD_CHECKS


def test_a_fast_start_file_probes_every_second_while_the_service_starts_and_gives_none_less_time():
    """A check that waits its full interval made `compose up --wait` of a Go live wait up to 5 or 10 seconds after each service was
    already ready. `start_interval` probes every second during `start_period`, which Docker needs to apply it; the interval, timeout
    and retries stay, so a slow start is still given at least the time it had."""
    plain = package_module._compose("c", "img")
    fast = package_module._compose("c", "img", fast_start=True)
    assert {name: check["start_interval"] for name, check in _checks_without_the_probe(fast).items()} == {
        "app": "1s", "postgres": "1s", "ui": "1s"}
    for name, service in fast["services"].items():
        check, old = service["healthcheck"], plain["services"][name]["healthcheck"]
        assert check["test"] == old["test"], "the probe itself is not changed"
        assert {key: check[key] for key in ("interval", "timeout", "retries")} == {key: old[key] for key in ("interval", "timeout", "retries")}
        assert "start_period" in check, f"{name}: start_interval does nothing without a start_period"
        allowed = _seconds(check["start_period"]) + check["retries"] * _seconds(check["interval"])
        assert allowed >= START_TIME_BEFORE[name], (name, allowed)
    assert fast["services"]["app"]["healthcheck"]["start_period"] == "40s", "the app keeps its own start period"
    # nothing but the health checks differs
    for name in fast["services"]:
        assert {**fast["services"][name], "healthcheck": None} == {**plain["services"][name], "healthcheck": None}


def test_the_chat_pages_probe_runs_direct_behind_a_dead_proxy_under_busybox(project, assets, tmp_path):
    import shutil, subprocess
    if shutil.which("busybox") is None:
        pytest.skip("busybox is not installed on this machine: the ui probe's flags were not run, only checked as text above")
    code, out = _package(project, assets, tmp_path)
    assert code == 0
    ui = _compose(out)["services"]["ui"]["healthcheck"]["test"]
    server = _stub_server()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        run = subprocess.run(["busybox", *[url if part.startswith("http://127.0.0.1") else part for part in ui[1:]]],
                             env=_proxied_env(_dead_proxy()), capture_output=True, timeout=30)
    finally:
        server.shutdown()
    assert run.returncode == 0, run.stderr[-300:]
