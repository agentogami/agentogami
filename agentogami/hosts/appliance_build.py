"""`agentogami appliance build`: one agent, one image, one file the client loads (Docker feature step 7).

    agentogami appliance build AGENT --source DIR --ui-dist DIR [--out DIR] [--product NAME] [--no-smoke] [--keep-image]

`AGENT` is an exported agent project (the 05.44 export unpacked: `agent.yaml` at its root) or the `.zip` itself.
`--source` is the agentogami tree the image is built from (the Docker build context: this release's checkout), `--ui-dist`
the built UI (`npm --prefix ui run build`). `--out` is a new or empty folder; nothing in it is ever overwritten.

**What it writes** (all in `--out`):

| File | What |
|---|---|
| `<name>-<spec hash>.tar.gz` | `docker save` of the agent image, gzipped: the one file the client loads |
| `SHA256SUMS` | the archive's sha256, in `sha256sum -c` form |
| `compose.yaml` | the same run as the runbook's `docker run`, for an owner who prefers Compose |
| `RUNBOOK.md` | load, run, the first-run console, the day budget, updates, backups, moving the agent |
| `receipt.json` | written last, and only from what was read back: the image digest, the smoke run and the archive's own sha256 |

**The two builds** (`deploy/appliance/Dockerfile`): the runtime image, everything but the agent, built once per release;
then the agent image, `FROM` it plus the staged bundle — a layer of kilobytes, so a new agent version is a small build.
The agent image carries labels a later reader can check it by: the agent's name, its spec hash and version, the export's
sha256 when the export was a zip, and the agentogami release.

**The smoke** is the proof the archive is worth sending: the image is started on this machine in the appliance's own
smoke mode (`APPLIANCE_SMOKE=1`, a stand-in model on 127.0.0.1 inside the container, so no provider is called and nothing
is paid), the host's health is read back, one chat is run through the port it serves, and the image digest that answered
is read from the running container. Only then is the archive saved and the receipt written (a delivery is
recorded after it is read back). `--no-smoke` writes no receipt and says so.

Pattern: `hosts/package.py` (the Compose package's `--up`: the steps, the stand-in gateway, `smoke_chat`, and a receipt
written last from read-back facts), narrowed to one container and one archive.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence

from agentogami.hosts.package import Docker, run_docker, smoke_chat
from agentogami.hosts.sandbox_service import SOCKET_VOLUME, add_sidecar, is_pinned, needs_sidecar, refusal

BUILD_TIMEOUT_S = 2700  # the runtime image installs PostgreSQL and the wheel; a cold build on a slow link takes minutes
SAVE_TIMEOUT_S = 1800
HEALTH_WAIT_S = 300  # hosts/appliance.py: PostgreSQL's ready wait (120 s) plus the first start's migrations
SMOKE_WAIT_S = 120
GZIP_LEVEL = 6  # the spike's measurement (handoff/2026-10-26-appliance-spike.md): 221 MB at -6, seconds to make
# The optional HTTPS proxy of the client's compose file. Apache-2.0, the official image's multi-platform index,
# pinned by digest so every client pulls these bytes (`docker buildx imagetools inspect caddy:2.11.7`, 2026-10-27).
CADDY_IMAGE = "caddy:2.11.7@sha256:504a44d7d74bd2bc28a66afc4774912fc21223ca8a67734af1c54ab2f999b489"
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_NAME = re.compile(r"[^a-z0-9]+")
_HASH = re.compile(r"^[0-9a-fA-F]{8,64}$")


def plain(text: str, *, keep: int = 300) -> str:
    """The last line of a Docker message, with assignments and paths taken out: it is the reason a client reads, and
    they are not this server's operator (`golive_deployer._tail`, P58, with the paths added — a build's output carries
    the build context's own folders and a container's log carries whatever it printed)."""
    lines = [line.strip() for line in (text or '').splitlines() if line.strip()]
    last = lines[-1] if lines else 'no message'
    last = re.sub(r'([A-Za-z][A-Za-z0-9_]{2,})=\S+', r'\1=…', last)
    last = re.sub(r'(?i)\b(code|token|key|secret|password|passphrase)s?\s*:\s*\S+', r'\1: …', last)
    last = re.sub(r'(?<![\w.])/[\w./+-]{2,}', '…', last)
    return last[:keep]


class BuildError(Exception):
    """A refusal with one line for the person, and nothing written."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Agent:
    """What the export says about itself. `display` is the name a person reads, `name` the slug the files are named by."""
    folder: Path
    name: str
    display: str
    spec_hash: str
    version: str
    audience: str | None
    export_sha256: str | None
    web: bool = False       # The agent has the web capability, so its compose file asks for the client's optional key
    keys: tuple[dict, ...] = ()   # The connection keys the owner enters on the agent (hosts/connection_keys.py)


@dataclass(frozen=True)
class Built:
    out: Path
    tag: str
    digest: str
    archive: Path
    archive_bytes: int
    archive_sha256: str
    agent: Agent
    smoke: str | None
    receipt: dict[str, Any] | None


def _slug(text: str, limit: int = 48) -> str:
    """A file name's share of a name: lower case, letters, digits and single dashes, cut on a dash."""
    clean = _NAME.sub("-", text.strip().lower()).strip("-")
    return (clean[:limit].rstrip("-") or "agent")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _yaml(path: Path) -> dict:
    import yaml

    try:
        loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, yaml.YAMLError) as problem:
        raise BuildError(f"{path.name} could not be read: {problem}") from None
    if not isinstance(loaded, dict):
        raise BuildError(f"{path.name} is not a mapping")
    return loaded


def unpack_export(archive: Path, target: Path) -> Path:
    """An export zip into `target`, the way the deployer unpacks one (`golive_deployer.unpack`): no absolute path, no
    `..`, no link, and `agent.yaml` at the root. Returns the folder the agent is in."""
    from agentogami.hosts.golive_deployer import Refused, unpack

    try:
        unpack(archive, target)
    except Refused as refused:
        raise BuildError(f"the export was refused: {refused}") from None
    return target


def read_agent(agent: Path, *, export_sha256: str | None = None) -> Agent:
    """What the export says about itself, from `agent.yaml` and, when it is there, `export-report.json`."""
    folder = Path(agent).resolve()
    spec = folder / "agent.yaml"
    if not spec.is_file():
        raise BuildError("that is not an exported agent: there is no agent.yaml at its root")
    loaded = _yaml(spec)
    name = str(loaded.get("name") or "").strip()
    version = str(loaded.get("version") or "").strip()
    if not name:
        raise BuildError("agent.yaml names no agent (its `name`)")
    display, spec_hash, audience = name, "", None
    report = folder / "export-report.json"
    if report.is_file():
        try:
            told = json.loads(report.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            told = {}
        if isinstance(told, dict):
            shown = (told.get("inventory") or {}).get("agent_display_name")
            display = shown.strip() if isinstance(shown, str) and shown.strip() else display
            ref = told.get("spec_ref") if isinstance(told.get("spec_ref"), dict) else {}
            spec_hash = str(ref.get("spec_hash") or "")
            version = str(ref.get("version") or version)
            audience = told.get("audience") if told.get("audience") in ("customer", "internal") else None
    # A hash is a hash: the export writes these, and they end up in a file name and an image tag.
    spec_hash = spec_hash if _HASH.match(spec_hash) else ""
    version = version if _HASH.match(version) else ""
    capabilities = loaded.get("capabilities")
    from agentogami.hosts.connection_keys import connection_keys
    return Agent(folder=folder, name=_slug(name), display=display[:200], spec_hash=spec_hash or version,
                 version=version, audience=audience, export_sha256=export_sha256,
                 web=isinstance(capabilities, dict) and "web" in capabilities,
                 keys=tuple(connection_keys(folder, "prod")))   # the appliance serves `prod` unless told otherwise


def archive_name(agent: Agent, product: str) -> str:
    """`<product>-<agent>-<first 12 of the spec hash>.tar.gz`: one file name a person can tell from another."""
    return f"{_slug(product, 24)}-{agent.name}-{agent.spec_hash[:12] or 'nohash'}.tar.gz"


def image_tag(agent: Agent, product: str) -> str:
    return f"{_slug(product, 24)}-{agent.name}:{agent.spec_hash[:12] or 'latest'}"


def save_image(tag: str, archive: Path, *, also: Sequence[str] = (), timeout: float = SAVE_TIMEOUT_S) -> tuple[int, str]:
    """`docker save` straight into a gzip file: the uncompressed tar (about 700 MB) never lands on disk. The deadline is
    on the read itself, not only on the wait: a daemon that stalls mid-stream would otherwise hold the builder for ever.
    Docker's own message goes to this process's stderr, never into a pipe nobody drains. `also` names the images saved in
    the same archive (the companion code sandbox of an agent that runs code: one file, both images)."""
    try:
        # Docker's own message goes to this process's stderr, where the operator reads it: a pipe nobody drains while
        # 700 MB stream through stdout would deadlock the save.
        process = subprocess.Popen(["docker", "save", tag, *also], stdout=subprocess.PIPE)
    except FileNotFoundError:
        return 127, "docker is not installed"
    # A daemon that stops writing but holds the pipe open would block the read for ever, so the deadline kills the
    # child, which turns the read into an end of file.
    watchdog = threading.Timer(timeout, process.kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        with archive.open("wb") as out, gzip.GzipFile(fileobj=out, mode="wb", compresslevel=GZIP_LEVEL, mtime=0) as zipped:
            assert process.stdout is not None
            for chunk in iter(lambda: process.stdout.read(1 << 20), b""):
                zipped.write(chunk)
        code = process.wait(timeout=60)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=30)
        return 124, "docker save timed out"
    finally:
        watchdog.cancel()
        if process.stdout is not None:
            process.stdout.close()
    if code != 0:
        return code, "docker save did not finish (its own message is in this server's log)"
    return 0, ""


Save = Callable[..., "tuple[int, str]"]
Smoke = Callable[..., "tuple[bool, str]"]


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _health(docker: Docker, container: str, *, wait_s: float = HEALTH_WAIT_S, sleep: Callable[[float], None] = time.sleep) -> str:
    """The container's health, read back from Docker until it settles or the wait is over."""
    deadline = time.monotonic() + wait_s
    state = ""
    while time.monotonic() < deadline:
        code, text = docker(["inspect", "--format", "{{.State.Health.Status}}", container], timeout=30)
        state = text.strip()
        if code != 0:
            return state or "the container is gone"
        if state in ("healthy", "unhealthy"):
            return state
        sleep(2)
    return state or "starting"


def smoke_image(tag: str, *, docker: Docker = run_docker, smoke: Smoke = smoke_chat,
                sleep: Callable[[float], None] = time.sleep) -> tuple[bool, str, str]:
    """Start the image here in smoke mode, read its health back, chat through its port, and read back the digest that
    answered. Returns (ok, one line, the digest). The container and its volume are its own and are removed at the end."""
    port = _free_port()
    name = "akbuild-" + secrets.token_hex(4)
    volume = name + "-data"
    token = "smoke-" + secrets.token_hex(24)
    args = ["run", "-d", "--name", name, "-p", f"127.0.0.1:{port}:8080", "-v", f"{volume}:/data", "--read-only",
            "--tmpfs", "/run/agentogami:uid=10001,gid=10001,mode=0700", "--tmpfs", "/tmp", "--stop-timeout", "70",
            "-e", "APPLIANCE_SMOKE=1", "-e", f"AGENTOGAMI_SECRET_SMOKE_TOKEN={token}",
            "-e", f"APPLIANCE_PUBLIC_URL=http://127.0.0.1:{port}", "-e", "APPLIANCE_DAY_BUDGET=20.00", tag]
    try:
        code, text = docker(args, timeout=300)
        if code != 0:
            return False, f"the image did not start: {plain(text)}", ""
        state = _health(docker, name, sleep=sleep)
        if state != "healthy":
            code, logs = docker(["logs", "--tail", "40", name], timeout=60)
            return False, f"the agent did not become healthy ({state}): {plain(logs)}", ""
        code, digest = docker(["inspect", "--format", "{{.Image}}", name], timeout=30)
        digest = digest.strip()
        if code != 0 or not _DIGEST.match(digest):
            return False, "the running image's digest could not be read back", ""
        ok, detail = smoke(f"http://127.0.0.1:{port}", token, wait_s=SMOKE_WAIT_S)
        return ok, detail, digest if ok else ""
    finally:
        # Whatever happened, including a start that failed: the container and its volume are this build's own.
        docker(["rm", "-f", "-v", name], timeout=120)


# The client's own WaterCrawl key, optional. It comes from the `.env` beside the compose file; empty means search says it
# is not set up and pages are still read. The platform's key and price are never here.
_WEB_KEY_LINE = """
      # Optional: your own WaterCrawl key (watercrawl.dev) turns on web search; without it the agent still reads web pages.
      # Put WATERCRAWL_API_KEY=... in .env beside this file. A search costs you WaterCrawl credits.
      AGENTOGAMI_SECRET_WATERCRAWL_API_KEY: "${WATERCRAWL_API_KEY:-}"
"""


def _smoke_override(service: str, name: str, port: int, token: str) -> str:
    """What the smoke changes in the client's own compose file: a name and a port of its own, the smoke mode with its
    stand-in model, and the default bridge instead of a network of the project's own (`docker run -p` does the same for
    the single container): a busy server's Docker may have no address pool left for another network, and the proof must
    not depend on that. The sandbox keeps `network_mode: none`."""
    return f"""services:
  sandbox:
    container_name: {name}-sandbox
  {service}:
    container_name: {name}
    network_mode: bridge
    ports: !override ["127.0.0.1:{port}:8080"]
    environment:
      APPLIANCE_SMOKE: "1"
      AGENTOGAMI_SECRET_SMOKE_TOKEN: "{token}"
      APPLIANCE_PUBLIC_URL: "http://127.0.0.1:{port}"
      APPLIANCE_DAY_BUDGET: "20.00"
      AGENTOGAMI_TRUST_PROXY: ""
"""


# S4-2: run as the sandbox's relay user (the one local peer the server admits, server.RELAY_UID), inside the sidecar: one
# `terminal` call in a throw-away conversation, printing the server's answer.
_RUN_SKILL = (
    "import json,os,socket,sys;os.setgid(65533);os.setuid(65533);s=socket.socket(socket.AF_UNIX);s.settimeout(60);"
    "s.connect('/run/agentogami-sandbox/sandbox.sock');"
    "s.sendall(json.dumps({'v':1,'op':'terminal','conversation':'5' * 32,'args':{'command':sys.argv[1],'timeout':30}}).encode()+b'\\n');"
    "print(s.makefile('rb').readline().decode())")


def _run_skill_script(docker: Docker, container: str, script: str) -> tuple[bool, str]:
    """Run one skill script in the sandbox the way a conversation's code runs (its own uid, /skills read-only). The script may
    need arguments, so a non-zero exit is not a failure; one the sandbox could not read or start (126, 127) or an error of
    the sandbox itself is: that is the folder or its modes being wrong."""
    runner = "python3" if script.endswith(".py") else "sh"
    command = f"{runner} /skills/{script} < /dev/null"
    code, text = docker(["exec", "-i", "-u", "65533:65533", container, "python3", "-I", "-c", _RUN_SKILL, command], timeout=90)
    try:
        answer = json.loads(text.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, f"the skill script could not be run in the sandbox: {plain(text)}"
    result = answer.get("result") if isinstance(answer, dict) else None
    if not isinstance(result, dict) or "exit_code" not in result:
        return False, f"the skill script could not be run in the sandbox: {plain(str(answer))}"
    if result["exit_code"] in (126, 127) or "Permission denied" in str(result.get("stderr", "")):
        return False, f"the skill script could not be started in the sandbox: {plain(str(result.get('stderr', '')))}"
    return True, f"{script} ran in the sandbox (exit {result['exit_code']})"


def smoke_pair(tag: str, companion: str, agent: "Agent", product: str, *, docker: Docker = run_docker,
               smoke: Smoke = smoke_chat, sleep: Callable[[float], None] = time.sleep,
               script: str | None = None) -> tuple[bool, str, str]:
    """`smoke_image` for an agent with its companion sandbox: the client's own `compose.yaml` is started here (a project of
    its own, a port of its own, the smoke mode and a stand-in model on top), so what is proved is the pair the client runs:
    both containers healthy (the sandbox answers its ping), one chat through the agent's port, and the digest read back
    from the container that answered. The project and its volumes are removed at the end, whatever happened."""
    import tempfile

    port = _free_port()
    name = "akbuild-" + secrets.token_hex(4)
    token = "smoke-" + secrets.token_hex(24)
    service = _slug(agent.name, 40)
    folder = Path(tempfile.mkdtemp(prefix=name + "-"))
    (folder / "compose.yaml").write_text(_compose(tag, agent, product, companion), encoding="utf-8")
    (folder / "smoke.yaml").write_text(_smoke_override(service, name, port, token), encoding="utf-8")
    base = ["compose", "-p", name, "-f", str(folder / "compose.yaml"), "-f", str(folder / "smoke.yaml")]
    try:
        code, text = docker([*base, "up", "-d", "--wait", "--wait-timeout", str(HEALTH_WAIT_S)], timeout=HEALTH_WAIT_S + 120)
        if code != 0:
            _code, logs = docker([*base, "logs", "--tail", "40"], timeout=60)
            return False, f"the agent and its sandbox did not start: {plain(logs or text)}", ""
        state = _health(docker, name, sleep=sleep)
        if state != "healthy":
            return False, f"the agent did not become healthy ({state})", ""
        code, digest = docker(["inspect", "--format", "{{.Image}}", name], timeout=30)
        digest = digest.strip()
        if code != 0 or not _DIGEST.match(digest):
            return False, "the running image's digest could not be read back", ""
        ok, detail = smoke(f"http://127.0.0.1:{port}", token, wait_s=SMOKE_WAIT_S)
        if ok and script is not None:
            ran, said = _run_skill_script(docker, f"{name}-sandbox", script)
            if not ran:
                return False, said, ""
            detail = f"{detail}; a script of the agent's skills ran in the sandbox ({said})"
        return ok, detail, digest if ok else ""
    finally:
        docker([*base, "down", "-v", "--remove-orphans"], timeout=180)
        shutil.rmtree(folder, ignore_errors=True)


def check_capabilities(folder: Path) -> bool:
    """B1-07 / S2: the sandbox rules Go live applies (`golive_deployer.check_project`), before anything is built: the
    brain's own task sandbox (`exec`, `tasks`) is never delivered; a customer agent never runs code; the `operator` profile
    belongs to the private code sandbox alone. Returns whether the agent has that sandbox (a companion container)."""
    agent = _yaml(folder / "agent.yaml")
    audience = agent.get("audience", "customer")
    problem = refusal(agent, audience if isinstance(audience, str) else "customer",
                      door="an appliance does not carry; an agent that runs code needs the private code sandbox")
    if problem is not None:
        raise BuildError(problem)
    return needs_sidecar(agent)   # An agent with a custom tool runs its code in the sidecar too


def companion_tag(agent: "Agent", product: str) -> str:
    return f"{_slug(product, 24)}-{agent.name}-sandbox:{agent.spec_hash[:12] or 'latest'}"


def _compose_pair(tag: str, sandbox_tag: str, service: str) -> str:
    """The sandbox's service block and the app's three lines for `_compose` (hosts/sandbox_service.py writes both)."""
    import yaml

    doc = {"services": {service: {}}}
    add_sidecar(doc, service, sandbox_tag, skills=None, pinned=False)   # skills are baked into the companion image
    sidecar = yaml.safe_dump({"sandbox": doc["services"]["sandbox"]}, sort_keys=False, width=1000)
    return "".join("  " + line + "\n" for line in sidecar.splitlines())


def _stage_skills(skills: Path, into: Path) -> None:
    """A copy of the skill folder with the sandbox's modes (S4-2): the launcher's `stage_skills`, which the brain host
    also uses to stage a try-out's skills under its staging root."""
    from agentogami.adapters.code_sandbox.launcher import stage_skills
    stage_skills(skills, into)


def skill_script(skills: Path) -> str | None:
    """One script of the agent's skills to run in the sandbox (`<skill>/scripts/<file>`, a .py or .sh), or None."""
    for path in sorted(skills.glob("*/scripts/*")) if skills.is_dir() else ():
        if path.is_file() and not path.is_symlink() and path.suffix in (".py", ".sh"):
            return path.relative_to(skills).as_posix()
    return None


def bake_companion(docker: Docker, base: str, skills: Path, tag: str) -> str | None:
    """The sidecar image with this agent's own skills in it, read-only at /skills at run time (`docker create`, `cp`,
    `commit`: a classic commit needs no BuildKit, which cannot take the local-only base image by digest). The skills are
    copied from a staged copy with normalised modes. Returns the problem in one line, or None. No skills: the companion is
    the base under the client's tag."""
    import tempfile

    if not skills.is_dir() or not any(skills.rglob("*")):
        code, text = docker(["tag", base, tag], timeout=60)
        return None if code == 0 else f"the code sandbox image could not be tagged: {plain(text)}"
    name = "akbuild-skills-" + secrets.token_hex(4)
    staged = Path(tempfile.mkdtemp(prefix=name + "-")) / "skills"
    try:
        _stage_skills(skills, staged)
        code, text = docker(["create", "--name", name, base], timeout=120)
        if code == 0:
            code, text = docker(["cp", f"{staged}/.", f"{name}:/skills"], timeout=120)
        if code == 0:
            code, text = docker(["commit", name, tag], timeout=300)
        return None if code == 0 else f"the agent's skills could not be put into the code sandbox image: {plain(text)}"
    finally:
        docker(["rm", "-f", name], timeout=60)
        shutil.rmtree(staged.parent, ignore_errors=True)


def _compose(tag: str, agent: Agent, product: str, sandbox_tag: str | None = None) -> str:
    """One service, the run command of `RUNBOOK.md` in Compose's words (the appliance's own flags), and an
    optional Caddy in front of it for HTTPS, off unless the `https` profile is on.

    Compose reads the whole file before it applies profiles, so nothing here may require a variable (`${X:?}`): the
    plain `docker compose up -d` must work with nothing set. The proxy's own guard refuses an empty domain instead,
    because Caddy given none would quietly serve plain HTTP on port 80."""
    service = _slug(agent.name, 40)   # cut on a dash: a container's name never ends mid-word
    pair = sandbox_tag is not None
    # S2 / an agent that runs code has a companion container, its private code sandbox (hosts/sandbox_service.py)
    pair_env = '      AGENTOGAMI_CODE_SANDBOX_SOCKET: "/run/agentogami-sandbox/sandbox.sock"\n' if pair else ""
    pair_volume = "      - sandbox-socket:/run/agentogami-sandbox\n" if pair else ""
    pair_depends = "    depends_on:\n      sandbox:\n        condition: service_healthy\n" if pair else ""
    pair_service = ("  # The private code sandbox: no internet, no keys, nothing of yours; it shares only the socket volume\n"
                    + _compose_pair(tag, sandbox_tag, service)) if pair else ""
    pair_volumes = "  sandbox-socket:\n" if pair else ""
    # S2-1: the runbook's backup, restore and move commands name `{service}-data`; Compose would call the volume
    # `<project>_data`, so the pair's file names it. The single container's file is unchanged (its run command names it).
    pair_data_name = f"\n    name: {service}-data" if pair else ""
    shape = ("Two containers, the agent and its private code sandbox, one port" if pair else "One container, one port") + ", one volume."
    return f"""# {product}: {agent.display}
# {shape} `docker compose up -d` after `docker load`, and the console is on
# http://127.0.0.1:8080/ . Keep the volume: it holds the database, the artifacts and the owner's settings.
#
# On the internet (RUNBOOK.md, section 2), the agent's public name goes in a .env beside this file, and every later
# `docker compose` reads it. Behind a TLS proxy of your own, that is all:
#   echo AGENT_DOMAIN=chat.example.com > .env && docker compose up -d
# With no proxy, the Caddy below is one: point the name at this server, open ports 80 and 443 to it, and run once
#   printf 'AGENT_DOMAIN=chat.example.com\\nCOMPOSE_PROFILES=https\\n' > .env && docker compose up -d
# Caddy then gets a certificate for that name and renews it by itself. Without COMPOSE_PROFILES=https it does not run.
services:
  {service}:
    image: {tag}
    container_name: {service}
    restart: unless-stopped
    environment:
      # The agent stops serving when it has spent this much in a UTC day. Required, and yours to choose: 20.00 is an
      # example.
      APPLIANCE_DAY_BUDGET: "20.00"
      # Where people reach the agent: https://<AGENT_DOMAIN> behind a proxy (the Caddy below, or yours), this machine's
      # port without one. Set the name in .env, not these two lines: they follow it, and Compose would ignore a .env
      # entry for them.
      APPLIANCE_PUBLIC_URL: "${{AGENT_DOMAIN:+https://}}${{AGENT_DOMAIN:-http://127.0.0.1:8080}}"
      # Behind a proxy, a visitor is the address the proxy forwards; without one, no forwarded address is believed.
      AGENTOGAMI_TRUST_PROXY: "${{AGENT_DOMAIN:+1}}"{_WEB_KEY_LINE if agent.web else ""}
{pair_env}    ports:
      - "127.0.0.1:8080:8080"   # only this machine. Put a TLS proxy in front to open it to the internet.
    volumes:
      - data:/data
{pair_volume}    read_only: true
    tmpfs:
      - /run/agentogami:uid=10001,gid=10001,mode=0700
      - /tmp
    stop_grace_period: 70s      # the agent finishes what it is answering, then the database stops cleanly
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
{pair_depends}{pair_service}  https:
    # Optional, and off unless the `https` profile is on (COMPOSE_PROFILES=https in .env, or --profile https).
    image: {CADDY_IMAGE}
    profiles: ["https"]
    restart: unless-stopped
    environment:
      AGENT_DOMAIN: "${{AGENT_DOMAIN:-}}"
    # HSTS is set here, at the one place TLS ends: the agent itself speaks plain HTTP and never sends it.
    command:
      - sh
      - -c
      # One quoted line: a plain YAML scalar holding ": " would be read as a mapping, not as the shell's command.
      - 'test -n "$$AGENT_DOMAIN" || {{ echo "set AGENT_DOMAIN to the name that points at this server" >&2; exit 2; }}; exec caddy reverse-proxy --from "$$AGENT_DOMAIN" --to {service}:8080 --header-down "Strict-Transport-Security: max-age=31536000"'
    ports:
      - "80:80"                 # the certificate's challenge, and a redirect to https
      - "443:443"
      - "443:443/udp"           # HTTP/3, which Caddy offers; browsers fall back to TCP without it
    volumes:
      - caddy-data:/data        # the certificate and its account: keep them, or every restart asks for a new one
      - caddy-config:/config
    read_only: true
    tmpfs:
      - /tmp
    security_opt:
      - no-new-privileges:true
    cap_drop:
      - ALL
    cap_add:
      - NET_BIND_SERVICE        # ports 80 and 443, and nothing else
volumes:
  data:{pair_data_name}
  caddy-data:
  caddy-config:
{pair_volumes}"""


_WEB_RUNBOOK = """- **Web search is optional, and yours.** The agent reads web pages on its own. To let it search the web too, put your own
  WaterCrawl key (watercrawl.dev) in the `.env` beside `compose.yaml` (`WATERCRAWL_API_KEY=...`) and run
  `docker compose up -d` again; with `docker run`, add `-e AGENTOGAMI_SECRET_WATERCRAWL_API_KEY=...`. Each search uses your
  WaterCrawl credits. Without a key the agent says plainly that search is not set up.
"""


_KEY_WORDS = {"shop": "the shop's REST key pair", "connector": "the {name} connector's key", "tool": "the {name} tool's key",
              "mcp": "the {name} MCP server's key", "database": "a database login one of its queries reads",
              "mail": "the mail account it sends email from"}


def _keys_runbook(agent: Agent) -> str:
    """The connection keys the owner enters on the agent: what each is for and the two calls that enter one."""
    if not agent.keys:
        return ""
    rows = "\n".join(f"| `{key['ref']}` | {_KEY_WORDS[key['purpose']].format(name=key['name'] or 'its')} | `{key['kind']}` |"
                      for key in agent.keys)
    return f"""
## Connection keys

This agent reaches systems of yours with keys only you hold, and none of them is in this file: you enter each one on the
agent itself, once. It keeps them sealed in its own database with a key made for this volume, so they are in a backup only
in that sealed form, and they open again on this volume (or a copy of it, "Move it" below). The console's Tools screen
lists them and says which are entered.

| Key | What it is for | Kind |
|---|---|---|
{rows}

Sign in with your passphrase, then put each key under its name (`/api/credentials/<ref>`), from this machine:

```sh
curl -c owner.cookies -H 'Origin: http://127.0.0.1:8080' -H 'Content-Type: application/json' \
  -d '{{"passphrase": "your passphrase"}}' http://127.0.0.1:8080/api/owner/login
curl -b owner.cookies -X PUT -H 'Origin: http://127.0.0.1:8080' -H 'Content-Type: application/json' \
  -d '{{"kind": "http", "value": "the key", "expected_revision": null}}' http://127.0.0.1:8080/api/credentials/<ref>
```

- A mail account is `"kind": "smtp"`, the password as `value`, and where it sends from as `destination`:
  `{{"host": "smtp.example.com", "port": 587, "security": "starttls", "sender": "shop@example.com", "allowed_recipients":
  ["@example.com"]}}` (and `"username"` when it is not the sender). The agent emails only those recipients. Until it is
  entered, the agent says plainly that its mail account is not connected, and sends nothing.
- A database login is `"kind": "postgresql"` or `"mysql"`, the password as `value`, and the `destination` its query was
  approved for (`host`, `port`, `database`, `schema`, `driver`).
- To replace a key, send it again with `"expected_revision"` set to the revision `GET /api/credentials` shows for it.
  `POST /api/credentials/<ref>/test?expected_revision=<revision>` tries a shop's key pair or a database login.
"""


def _runbook(tag: str, archive: str, agent: Agent, product: str, *, sha256: str, sandbox_tag: str | None = None) -> str:
    """What the owner does with the file, in their words. Everything here is a command they run on their own server."""
    service = _slug(agent.name, 40)
    pair = sandbox_tag is not None
    if pair:
        run = f"""This agent can write and run code, so it is two containers: the agent and its private code sandbox. Start them
together with the `compose.yaml` beside this file:

```sh
docker compose up -d
```

Never start the agent image alone with `docker run`: it would have no sandbox, and its code would not run. `docker load`
printed two image names (`{tag}` and `{sandbox_tag}`); the compose file uses both."""
    else:
        run = f"""```sh
docker run -d --name {service} \\
  -p 127.0.0.1:8080:8080 \\
  -v {service}-data:/data \\
  -e APPLIANCE_DAY_BUDGET=20.00 \\
  --read-only --tmpfs /run/agentogami:uid=10001,gid=10001,mode=0700 --tmpfs /tmp \\
  --stop-timeout 70 --restart unless-stopped \\
  {tag}
```

Or, with the `compose.yaml` beside this file: `docker compose up -d`."""
    sandbox_section = f"""
## The private code sandbox

The agent runs the code it writes (a script that totals a sheet, a conversion, a script of one of its skills) in its own
small container, `sandbox`, beside it. That container has **no internet, no passwords or keys, no access to the database
and none to your files**: the agent and the sandbox share one private volume for a socket and nothing else. Each
conversation has a working folder there, cleared after an hour of quiet, and the box is limited in memory, processes and
processor. Nothing asks before each run inside it: it has nothing to protect and nothing to reach.

Files go in and out through the agent's own API, with the person's token: `POST /api/sessions/<conversation>/sandbox/files?name=report.csv`
puts the request body (at most 8 MiB) in `uploads/` for the agent; `GET /api/sessions/<conversation>/sandbox/files` lists
what the agent made and `GET /api/sessions/<conversation>/sandbox/files/<path>` downloads it.

The sandbox image carries the licences of everything in it: `docker run --rm --pull never --network none --entrypoint cat
{sandbox_tag} /opt/agentogami/THIRD_PARTY_NOTICES.md`, and the `licenses/` folder beside it. Keep them with the image if you
pass it on.
""" if pair else ""
    stop = "docker compose stop" if pair else f"docker stop {service}"
    return f"""# {agent.display}

This is your agent, as {"two Docker images" if pair else "one Docker image"}. It runs on your own server: the agent, its database and its console in one
container, on one port{", and beside it the private code sandbox" if pair else ""}. Nothing is sent to {product}.

## 1. Check the file and load it

```sh
sha256sum -c SHA256SUMS            # says: {archive}: OK
docker load -i {archive}
```

Loading prints the image's name: `{tag}`.

## 2. Run it

{run}

- **The day budget is required, and it is your number.** `APPLIANCE_DAY_BUDGET` is the most the agent may spend on
  models in a UTC day; 20.00 above is only an example. Without it the agent does not serve and the page says so.
- **The port is on this machine only.** To open the agent to the internet, put a TLS proxy in front of it (Caddy,
  nginx, Traefik or a tunnel such as Cloudflare's or Tailscale's) and tell the agent its public name. With the
  `compose.yaml` beside this file, that name is the one setting: `echo AGENT_DOMAIN=chat.example.com > .env` in this
  folder, then `docker compose up -d`. The agent then answers as `https://chat.example.com` and counts each visitor by
  the address your proxy forwards, never by one a visitor sends (set the name there, not the two settings it drives:
  Compose ignores a `.env` entry for them). With `docker run`, pass both yourself:
  `-e APPLIANCE_PUBLIC_URL=https://chat.example.com -e AGENTOGAMI_TRUST_PROXY=1`. Your proxy must keep the browser's
  `Host`, put the visitor's own address in `X-Forwarded-For` and say it spoke HTTPS (nginx:
  `proxy_set_header Host $host;`, `proxy_set_header X-Forwarded-For $remote_addr;` and
  `proxy_set_header X-Forwarded-Proto $scheme;`, without which your console cookie is never the secure kind).
- **No proxy yet? The `compose.yaml` carries one.** Point the name straight at this server (a plain DNS record, not
  proxied by a CDN, or the agent counts the CDN's addresses instead of your visitors'), open ports 80 and 443 to it, and
  run once, in this folder:

  ```sh
  printf 'AGENT_DOMAIN=chat.example.com\\nCOMPOSE_PROFILES=https\\n' > .env && docker compose up -d
  ```

  Caddy gets the certificate for that name, renews it by itself, and tells browsers to come back over HTTPS only
  (HSTS). Every later `docker compose` command reads the same `.env`; without `COMPOSE_PROFILES=https` Caddy does not
  run. If the name does not answer, `docker compose logs https` says why (a missing `AGENT_DOMAIN` is refused there).
  Ports 80 and 443 belong to one Caddy, so a second agent on the same server needs a proxy of yours in front of both.
  This file was checked with Docker Compose v5.6.0.
{_WEB_RUNBOOK if agent.web else ""}- **Keep the volume.** `{service}-data` holds the database, the files the agent made and your own settings. Removing it
  removes the conversations.

## 3. Open the console

Go to `http://127.0.0.1:8080/` on this machine, or to `https://<your name>/` once a proxy is in front. On the first
visit it asks for a one-time setup code, which is in the container's log:

```sh
docker logs {service} | grep "owner setup code"
```

Enter it with a passphrase of your own (at least 12 characters) and you are in. The console shows what the agent
answered, what it cost, what it used and anything that needs you; its Models screen is where you put your provider key,
and its Channels screen has the chat page's link, the website snippet and your API keys.

Your customers' chat page is `http://127.0.0.1:8080/chat` (through your proxy: the address you gave).
{_keys_runbook(agent)}
## 4. Backups, updates and moving it

- **Back up what the agent has recorded, while it keeps working:** the console's System screen has **Back up now**,
  and each backup in the list has a Download link, so you can keep the file wherever you keep your own backups. The
  console is the only way to back up while the agent is answering, because one container at a time owns the volume;
  from the command line, stop it first: `docker stop {service}` and then
  `docker run --rm -v {service}-data:/data {tag} python -m agentogami.hosts.appliance backup`.
  The file holds the agent's database: its conversations, its knowledge index and the records the console shows. It
  does not hold your passphrase, your provider keys or the agent's own image — they stay on this server, which is
  also why a backup you downloaded carries no key of yours.
- **Put a backup back:** **Put back** on that same screen. The agent stops, the backup takes the place of its
  database and it answers again in a moment; everything it recorded since that backup is gone, so take a backup
  first if you may want today's conversations. A restore that cannot finish leaves the agent on the database it had.
  From the command line, with the container stopped:
  `docker run --rm -v {service}-data:/data {tag} python -m agentogami.hosts.appliance restore <the backup's name>`.
- **Update:** load the newer file you got from {product}, stop the container, and start the new image on the same
  volume. The agent backs its database up before it changes anything, and refuses to start on a volume from a newer
  version.
- **Undo an update:** start the older image again and it will refuse the volume, which is the point — it does not
  know what the newer one changed. Put back the backup the update itself took (its name says which revisions it is
  between) with the older image's own `restore` command above, and then start the older image.
- **Move it to another server:** the volume is the agent. With the container stopped,
  `docker run --rm -v {service}-data:/data -v "$PWD":/out alpine tar czf /out/{service}-volume.tar.gz -C /data .`
  copies all of it, keys and settings included; copy that file and this one to the other server, load the image
  there, unpack the volume and start it.
- **Stop:** `{stop}` (it has 70 seconds to finish what it is answering).

## What is in the file

| | |
|---|---|
| Agent | {agent.display} |
| Version | `{agent.spec_hash[:12]}` |
| Image | `{tag}` |
| Archive sha256 | `{sha256}` |

`receipt.json` beside this file records the image digest, the health check and the chat that was run on the build
machine with a stand-in model, before the archive was made.
{sandbox_section}"""


def build(agent: Path, out: Path, *, source: Path, ui_dist: Path, product: str = "agentogami",
          runtime_tag: str | None = None, tag: str | None = None, docker: Docker = run_docker,
          save: Save = save_image, smoke: Smoke = smoke_chat, run_smoke: bool = True, keep_image: bool = True,
          sleep: Callable[[float], None] = time.sleep, work: Path | None = None, sandbox_image: str | None = None) -> Built:
    """Build the agent's appliance image, prove it here, and write the folder the client gets (the module docstring)."""
    source, out = Path(source).resolve(), Path(out).resolve()
    ui_dist = Path(ui_dist).resolve()
    dockerfile = source / "deploy" / "appliance" / "Dockerfile"
    # A path on this server is the operator's business, not the client's (P58): these say what is wrong, not where.
    if not dockerfile.is_file():
        raise BuildError("the --source folder is not an agentogami tree: it has no deploy/appliance/Dockerfile")
    if not (ui_dist / "console.html").is_file():
        raise BuildError("the --ui-dist folder holds no console.html: run `npm --prefix ui run build` first")
    if out.exists() and any(out.iterdir()):
        raise BuildError("the --out folder is not empty; nothing was written")

    given = Path(agent)
    export_sha = None
    unpacked = None
    if given.is_file() and zipfile.is_zipfile(given):
        export_sha = _sha256(given)
        unpacked = Path(work or out.parent) / f".export-{secrets.token_hex(4)}"
        unpacked.parent.mkdir(parents=True, exist_ok=True)  # `unpack` makes the folder itself, and refuses an existing one
        folder = unpack_export(given, unpacked)
    else:
        folder = given
    try:
        facts = read_agent(folder, export_sha256=export_sha)
        sandboxed = check_capabilities(facts.folder)   # B1-07: the rules Go live applies, before anything is built or written
        if sandboxed:
            if sandbox_image is None:
                raise BuildError("this agent runs code in its own private sandbox, so the build needs the sandbox image "
                                 "(sandbox_image in the builder's config, or --sandbox-image)")
            if not is_pinned(sandbox_image):
                raise BuildError("the code sandbox image must be pinned by digest (name@sha256:<64 hex>)")
            code, _found = docker(["image", "inspect", "--format", "{{.Id}}", sandbox_image], timeout=60)
            if code != 0:
                raise BuildError("the code sandbox image is not on this machine (docker load it, then build again)")
        out.mkdir(parents=True, exist_ok=True)
        runtime = runtime_tag or f"{_slug(product, 24)}-runtime:{_version()}"
        image = tag or image_tag(facts, product)
        context = ["-f", str(dockerfile), "--build-context", f"ui={ui_dist}", str(source)]
        code, text = docker(["build", *context, "--build-arg", f"PRODUCT_NAME={product}", "--target", "runtime",
                             "-t", runtime], timeout=BUILD_TIMEOUT_S)
        if code != 0:
            raise BuildError(f"the runtime image did not build: {plain(text, keep=400)}")
        labels = ["--label", f"com.agentogami.agent={facts.display[:120]}",
                  "--label", f"com.agentogami.agent.name={facts.name}",
                  "--label", f"com.agentogami.spec-hash={facts.spec_hash}",
                  "--label", f"com.agentogami.version={facts.version}",
                  "--label", f"com.agentogami.release={_version()}"]
        if export_sha:
            labels += ["--label", f"com.agentogami.export-sha256={export_sha}"]
        code, text = docker(["build", *context, "--build-arg", f"PRODUCT_NAME={product}",
                             "--build-context", f"agent={facts.folder}", *labels, "-t", image], timeout=BUILD_TIMEOUT_S)
        if code != 0:
            raise BuildError(f"the agent image did not build: {plain(text, keep=400)}")

        companion = None
        if sandboxed:   # the sidecar image with this agent's own skills in it, tagged for the client
            companion = companion_tag(facts, product)
            problem = bake_companion(docker, sandbox_image, facts.folder / "skills", companion)
            if problem is not None:
                raise BuildError(problem)

        smoked: str | None = None
        digest = ""
        if run_smoke and companion is not None:
            ok, detail, digest = smoke_pair(image, companion, facts, product, docker=docker, smoke=smoke, sleep=sleep,
                                            script=skill_script(facts.folder / "skills"))
            if not ok:
                raise BuildError(f"the images were built but did not pass the smoke: {detail}")
            smoked = detail
        elif run_smoke:
            ok, detail, digest = smoke_image(image, docker=docker, smoke=smoke, sleep=sleep)
            if not ok:
                raise BuildError(f"the image was built but did not pass the smoke: {detail}")
            smoked = detail
        else:
            code, read = docker(["image", "inspect", "--format", "{{.Id}}", image], timeout=60)
            digest = read.strip()
            if code != 0 or not _DIGEST.match(digest):
                raise BuildError("the image digest could not be read back")

        if run_smoke:
            # The tag is what `docker save` writes: it must still be the image whose container answered, or the archive
            # and the receipt would describe different things (package.py's digest check, 05.52).
            code, now = docker(["image", "inspect", "--format", "{{.Id}}", image], timeout=60)
            if code != 0 or now.strip() != digest:
                raise BuildError("the image changed while it was being proved; nothing was saved")
        archive = out / archive_name(facts, product)
        code, problem = save(image, archive, **({} if companion is None else {"also": (companion,)}))
        if code != 0:
            archive.unlink(missing_ok=True)
            raise BuildError(f"the image could not be saved: {plain(problem) if problem else code}")
        archive_sha = _sha256(archive)
        size = archive.stat().st_size
        (out / "SHA256SUMS").write_text(f"{archive_sha}  {archive.name}\n", encoding="utf-8")
        (out / "compose.yaml").write_text(_compose(image, facts, product, companion), encoding="utf-8")
        (out / "RUNBOOK.md").write_text(_runbook(image, archive.name, facts, product, sha256=archive_sha,
                                                 sandbox_tag=companion), encoding="utf-8")
        receipt: dict[str, Any] | None = None
        if run_smoke:
            receipt = {
                "schema": 1, "status": "smoke_passed", "product": product, "agentogami_version": _version(),
                "agent": {"name": facts.name, "display": facts.display, "spec_hash": facts.spec_hash,
                          "version": facts.version, "audience": facts.audience, "export_sha256": export_sha},
                "image": {"ref": image, "digest": digest, "runtime": runtime},
                "archive": {"name": archive.name, "bytes": size, "sha256": archive_sha},
                "health": {"service": "appliance", "status": "healthy"},
                **({"sandbox": {"image": companion, "base": sandbox_image}} if companion else {}),
                "smoke": smoked, "provider": "offline-smoke",
                "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            }
            (out / "receipt.json").write_text(json.dumps(receipt, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        if not keep_image:
            docker(["image", "rm", "-f", image, *([companion] if companion else [])], timeout=120)
        return Built(out=out, tag=image, digest=digest, archive=archive, archive_bytes=size,
                     archive_sha256=archive_sha, agent=facts, smoke=smoked, receipt=receipt)
    finally:
        if unpacked is not None:
            shutil.rmtree(unpacked, ignore_errors=True)


def _version() -> str:
    from agentogami import __version__

    return __version__


def human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1000 or unit == "GB":
            return f"{size:.0f} {unit}" if size >= 10 or unit == "B" else f"{size:.1f} {unit}"
        size /= 1000
    return f"{size:.0f} GB"


def _cli(args: Sequence[str] | None = None) -> int:  # pragma: no cover - the CLI wires this; hosts/cli.py tests it
    raise SystemExit("use `agentogami appliance build`")
