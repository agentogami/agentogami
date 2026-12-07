"""05.52 acceptance: the clauses of the row that `test_package.py` leaves to a real try.

`test_package.py` runs the packaging with a fake Docker CLI. This file adds two things.

1. Plain checks of clauses that had no test: the brain has no deploy tool, and the runbook states 's operating model.
2. The row's acceptance, "an exported ladder project boots with Compose and passes its smoke chat", through the real Docker
   CLI: `agentogami new`, `agentogami package --up --keep` with an own Compose project name and ports on 127.0.0.1, the running
   containers read back for their hardening flags, the image history searched for a planted secret, and the stack removed.

The real try needs the two inputs the release produces, a wheel and the built chat page (`ui/dist`): set
`AGENTOGAMI_PACKAGE_WHEEL` (the wheel of this release) and `AGENTOGAMI_PACKAGE_UI_DIST` (the output of `npm run build` in
`ui/`). Without them the real try is skipped, unless `AGENTOGAMI_REQUIRE_PACKAGE_UP=1` (the `package-up` workflow), which makes a
missing input a failure. It needs Docker, the network (the image installs the wheel's extras from the package index) and
about two minutes.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

import agentogami
from agentogami.hosts import package as package_module
from agentogami.hosts.cli import main

PLANTED_KEY = "sk-planted-Vb4m8r-acceptance-key-77d1e3"
PLANTED_DSN = "postgresql://planted-user:Qa2sXk-acceptance-dsn-9f06b2@db.invalid/planted"
REQUIRE = os.environ.get("AGENTOGAMI_REQUIRE_PACKAGE_UP") == "1"
# A name that would deploy, ship or run a package: none may be a tool of the brain (the brain packages, a person
# deploys).
DEPLOYISH = re.compile(r"deploy|package|compose|docker|release|publish|ship|provision|host_agent|go_live|promote", re.IGNORECASE)


def _deployish(names) -> list[str]:
    return [name for name in names if DEPLOYISH.search(name)]


def test_the_brain_has_no_deploy_tool():
    """release.md 05.52: "the brain has no deploy tool". Its own tools and the knowledge tools it is told of."""
    from brain.kernel import KNOWLEDGE_TOOLS, brain_tool_names
    names = [*brain_tool_names(), *KNOWLEDGE_TOOLS]
    assert len(names) > 20, "the brain's tool list is unexpectedly short; the check would prove little"
    assert _deployish(names) == []
    # `build_agent` builds a draft spec and its governed build, never a running deployment.
    assert "brain.build_agent" in names


def test_the_deploy_check_catches_a_deploying_tool_name():
    assert _deployish(["research_read", "deploy_agent", "brain.ship_to_prod", "write_adr"]) == ["deploy_agent", "brain.ship_to_prod"]


def test_the_runbook_states_the_operating_model_of_d162(tmp_path):
    ui = tmp_path / "dist"
    ui.mkdir()
    (ui / "index.html").write_text("<!doctype html><title>chat</title>")
    wheel = tmp_path / f"agentogami-{agentogami.__version__}-py3-none-any.whl"
    wheel.write_bytes(b"hashed only")
    project = tmp_path / "acme-agent"
    assert main(["new", "acme-agent", "--dir", str(project)]) == 0
    out = tmp_path / "pkg"
    assert main(["package", str(project), "--out", str(out), "--ui-dist", str(ui), "--wheel", str(wheel)]) == 0
    runbook = (out / "RUNBOOK.md").read_text()
    for phrase in ("owner and the owner's team operate it", "installation, credential renewal, backups and",
                   "approving updates", "no automatic hosting", "a person does this, on the client's own host"):
        assert " ".join(phrase.split()) in " ".join(runbook.split()), phrase
    # Honest about the two carries: no egress IP was supplied, and the sandbox image is delivered apart.
    assert "NOT YET SUPPLIED" in runbook
    assert "sandbox image and its" in " ".join(runbook.split())


# ---- the real try -----------------------------------------------------------------------------------------------


def _inputs() -> tuple[Path, Path]:
    wheel, ui = os.environ.get("AGENTOGAMI_PACKAGE_WHEEL"), os.environ.get("AGENTOGAMI_PACKAGE_UI_DIST")
    if not (wheel and ui):
        message = "set AGENTOGAMI_PACKAGE_WHEEL and AGENTOGAMI_PACKAGE_UI_DIST (the release wheel and ui/dist) for the real try"
        if REQUIRE:
            pytest.fail(message)
        pytest.skip(message)
    if shutil.which("docker") is None:
        if REQUIRE:
            pytest.fail("docker is required for the real try")
        pytest.skip("docker is not installed")
    return Path(wheel), Path(ui)


def _docker(*args: str) -> str:
    done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=300, check=False)
    assert done.returncode == 0, f"docker {' '.join(args[:3])} failed: {done.stderr[-300:]}"
    return done.stdout.strip()


def test_an_exported_project_boots_with_compose_and_passes_its_smoke_chat(tmp_path, monkeypatch):
    """T05.52 acceptance. Everything below is read back from the real Docker daemon, not from the files that were written."""
    wheel, ui = _inputs()
    project = tmp_path / "acme-agent"
    assert main(["new", "acme-agent", "--dir", str(project)]) == 0
    (project / ".env").write_text(f"AGENTOGAMI_SECRET_ANTHROPIC_API_KEY={PLANTED_KEY}\n")
    (project / "deploy" / "prod.env").write_text(f"POSTGRES_DSN={PLANTED_DSN}\n")
    monkeypatch.setenv("AGENTOGAMI_SECRET_ANTHROPIC_API_KEY", PLANTED_KEY)
    monkeypatch.setenv("AGENTOGAMI_SECRET_POSTGRES_DSN", PLANTED_DSN)
    out = tmp_path / "pkg"
    assert main(["package", str(project), "--out", str(out), "--ui-dist", str(ui), "--wheel", str(wheel),
                 "--egress-ip", "203.0.113.7"]) == 0

    name = "agentogami-pkg-accept-" + uuid.uuid4().hex[:6]
    compose = ["compose", "-p", name, "--project-directory", str(out), "-f", str(out / "compose.yaml"),
               "-f", str(out / ".smoke" / "compose.smoke.yaml")]
    try:
        result = package_module.up(out, project_name=name, keep=True)
        assert result.ok, result.reason

        receipt = json.loads((out / "receipt.json").read_text())
        image_id = _docker("image", "inspect", "--format", "{{.Id}}", receipt["image"]["ref"])
        assert receipt["status"] == "smoke_passed" and receipt["image"]["digest"] == image_id
        assert receipt["health"]["status"] == "healthy" and all(receipt["steps"].values())

        containers = _docker("ps", "--filter", f"label=com.docker.compose.project={name}", "--format", "{{.Names}}").split()
        services = {}
        for container in containers:
            info = json.loads(_docker("inspect", container))[0]
            services[info["Config"]["Labels"]["com.docker.compose.service"]] = info
        assert {"app", "postgres", "ui"} <= set(services), sorted(services)
        for service, info in sorted(services.items()):
            host = info["HostConfig"]
            assert host["ReadonlyRootfs"] is True, service
            assert host["CapDrop"] == ["ALL"] and not host["CapAdd"], service
            assert "no-new-privileges:true" in host["SecurityOpt"], service
            assert host["Privileged"] is False and host["NetworkMode"] != "host", service
            assert info["State"]["Running"], service
            # Every published port is on the loopback address, and only the chat page publishes one.
            for bindings in (info["NetworkSettings"]["Ports"] or {}).values():
                assert all(binding["HostIp"] == "127.0.0.1" for binding in bindings or []), service
        assert services["app"]["State"]["Health"]["Status"] == "healthy"
        assert not [p for p, b in (services["app"]["NetworkSettings"]["Ports"] or {}).items() if b]
        assert not [p for p, b in (services["postgres"]["NetworkSettings"]["Ports"] or {}).items() if b]
        assert services["app"]["Config"]["User"] == "agent" and services["postgres"]["Config"]["User"] == "999:999"

        # No secret was baked: not into the image's history or environment, and not into the files that were written.
        history = _docker("history", "--no-trunc", "--format", "{{.CreatedBy}}", receipt["image"]["ref"])
        env = _docker("image", "inspect", "--format", "{{json .Config.Env}}", receipt["image"]["ref"])
        for secret in (PLANTED_KEY, PLANTED_DSN, "planted-user", "Qa2sXk"):
            assert secret not in history and secret not in env, secret
        assert PLANTED_KEY not in "".join(p.read_text(errors="ignore") for p in out.rglob("*")
                                          if p.is_file() and ".smoke" not in p.parts and p.suffix != ".whl")
    finally:
        subprocess.run(["docker", *compose, "down", "-v", "--remove-orphans"], capture_output=True, timeout=300, check=False)
        shutil.rmtree(out / ".smoke", ignore_errors=True)
    left = _docker("ps", "-a", "--filter", f"label=com.docker.compose.project={name}", "--format", "{{.Names}}")
    assert left == "", "the stack was not removed"
