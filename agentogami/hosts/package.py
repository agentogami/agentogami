"""`agentogami package`: a client project to a Dockerfile, a hardened Compose file and a runbook (work item 05.52; release.md section 4 row 05.52, T05.52a and T05.52b).

    agentogami package [PROJECT] --wheel FILE --ui-dist DIR [--out DIR] [--env ENV] [--egress-ip IP]
                     [--base-image REF] [--up [--keep]]

`PROJECT` is the client's root (the exported ladder project: `agentogami new`'s layout), the working folder by default.
`--out` is a new or empty folder (default: `<PROJECT>-package` beside it); nothing in it is ever overwritten.

**What it writes** (every file below is in `--out`, which is also the Docker build context):

| File | What |
|---|---|
| `Dockerfile` | the base image pinned by digest; the agentogami release installed from the wheel in `wheels/` after its sha256 is checked; the project copied in; a non-root user; a health check |
| `compose.yaml` | three services: `app` (the one host and its worker), `postgres` (pgvector) and `ui` (the built chat page; nginx proxies `/api` to the app); a fourth, `sandbox`, for an internal agent with the code sandbox (`--sandbox-image`, S2 / ) |
| `app.env.example`, `db.env.example` | the variable NAMES the deployment needs, never a value. The operator copies them to `app.env` and `db.env`, which Compose reads at run time and the image never holds |
| `nginx.conf`, `ui/` | the chat page's server and the built page (`--ui-dist`, the output of `npm run build` in `ui/`) |
| `project/` | the client's files, without any env file, key, certificate, VCS or build folder |
| `wheels/` | the agentogami wheel of the release the project pins |
| `package.json` | what was packaged: the pins, the image tag, the variable names |
| `RUNBOOK.md` | installation, migration order, updates, backups, credential renewal, the fixed egress IP |

**Hardening** (openclaw `docker-compose.yml` L61, the flags copied): `cap_drop: [ALL]`, `no-new-privileges`, a read-only
root file system (the app writes only to its `/data` volume and a tmpfs `/tmp`), no `privileged`, no `cap_add`, no host
network, every published port on `127.0.0.1`, and the database not published at all. Secrets come from env files named in
`env_file`, never from `environment:` and never from a `COPY`/`ARG`/`ENV` of the Dockerfile. Every image is pinned by digest;
a base image that is not (`--base-image`) is refused with nothing written.

**The health check** is `GET /api/healthz` (no token): healthy only when it answers 200 `{"status": "ok"}`; a 503
`degraded` (database or a loop down) or no answer is unhealthy. Every probe opens loopback directly, never through the
proxy variables Docker may add to a container (C-09).

**`--up`** is for local tries only (the brain has no deploy tool; deploying anywhere else is a person's act). It
builds the image, starts the database, runs `agentogami migrate` and then `agentogami migrate --contract`, starts the
stack, reads the app's health back, runs a smoke chat through the chat page's own proxy, reads the image digest back, and
only then writes `receipt.json`. It tears the stack down afterwards unless `--keep`.

**The offline provider** (smoke only). A smoke chat must not call a live model, and the deploy schema has no offline
provider (it has `wire: anthropic|openai`, with a `base_url`). The smallest honest path is to leave the schema alone and
let the try point the provider's `base_url` at a stand-in gateway: `--up` writes `.smoke/` (a Compose override with a
`fake-gateway` service that runs agentogami's own test wire encoder from the same image, a copy of the deploy file with the
`base_url` changed, and throwaway generated values). The deliverable (`compose.yaml`, the image, `project/`) never names
`.smoke/`, so it cannot be switched on in production by accident: it exists only when `--up` writes it, and `receipt.json`
records `provider: offline-smoke`, so a receipt from a stand-in is plainly a local proof.

Pattern from langgraph@49cce0c libs/cli/langgraph_cli/docker.py:compose_as_dict (L190: a Compose document built as a
dict and dumped, the services and their dependencies in code) and openclaw `docker-compose.yml` L61 (the hardening flags),
with changes: the base image is a pinned Python image, not LangGraph's licensed one; the hardening is complete; three fixed
services. The receipt is reference builder `app/services/delivery_receipt.py` (statuses, and a record that is written only from
what was read back), narrowed to one success record.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from agentogami import __version__
from agentogami.adapters.secrets import variable_for
from agentogami.contracts import SecretRef

__all__ = ["BASE_IMAGE", "PackageError", "Packaged", "UpResult", "package", "render_packaged", "up"]

# The pinned images (pins the sandbox image the same way). Looked up 2026-10-17 with `docker pull`; a bump is
# a reviewed edit here and a new release.
BASE_IMAGE = "python:3.12-slim@sha256:a6e34c598f2467ed0e9a8d349809fcd8b5c603269512df273a0bb1784edc11b1"
POSTGRES_IMAGE = "pgvector/pgvector:pg16@sha256:7b822b0aac60967beb1ea5e576b8602c94c300a157d187f385ae3e0da199b90a"
UI_IMAGE = "nginxinc/nginx-unprivileged:1.27-alpine@sha256:65e3e85dbaed8ba248841d9d58a899b6197106c23cb0ff1a132b7bfe0547e4c0"

_PINNED = re.compile(r"^[a-z0-9][a-z0-9._/-]*(:[A-Za-z0-9._-]+)?@sha256:[0-9a-f]{64}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
APP_PORT = 8000
UI_PORT = 8080
DEFAULT_UI_HOST_PORT = 8080
# The health check: `GET /api/healthz`, ok only for 200 with status "ok"; a 503 raises, a "degraded" body exits 1.
# Single quotes only: the probe sits inside a JSON array in the Dockerfile.
# Never through a proxy (C-09): Docker gives a container the client's own proxy variables, `urlopen` follows them, and
# 127.0.0.1 is this container, so the proxy would be asked for a host it cannot reach and the app would never turn healthy
# (the `ui` service waits for it). `ProxyHandler({})` opens loopback directly, as the appliance's probe does
# (deploy/appliance/Dockerfile, hosts/appliance.py).
DIRECT_OPENER = "urllib.request.build_opener(urllib.request.ProxyHandler({}))"
HEALTH_PROBE = (f"import json, sys, urllib.request; "
                f"body = json.load({DIRECT_OPENER}.open('http://127.0.0.1:{APP_PORT}/api/healthz', timeout=3)); "
                f"sys.exit(0 if body.get('status') == 'ok' else 1)")
# The smoke stand-in gateway's own check (the `--up` overlay), direct for the same reason.
SMOKE_GATEWAY_PORT = 9000
SMOKE_GATEWAY_PROBE = (f"import urllib.request; {DIRECT_OPENER}.open('http://127.0.0.1:{SMOKE_GATEWAY_PORT}/', timeout=3)")
# The chat page's check is busybox `wget`, which also follows `http_proxy`; `-Y off` is its switch for going direct.
UI_PROBE = ["wget", "-q", "--spider", "-Y", "off"]
# While a service starts, Docker probes it every `start_interval` instead of every `interval`, for `start_period`. A service that
# answers its first probe is healthy at once, so `compose up --wait` no longer waits out a whole 5 or 10 second interval for a
# service that was ready after one second. The interval, timeout and retries stay as they were. The database and the chat page had no
# start period, which `start_interval` needs, so they get one: failures inside it are not counted, so they may take longer to start
# than before, never less. Docker Engine before 25 refuses a Compose file with `start_interval`, and a generated file also runs on
# servers nobody here controls, so the file has neither value unless the caller asks for `fast_start` (the Go live deployer does, after
# reading its own Docker server's version). PROPOSED (docs/REFERENCE-PARAMETERS.md).
HEALTH_START_INTERVAL = "1s"
HEALTH_START_PERIOD = "30s"
POSTGRES_USER = "agentogami"
POSTGRES_DB = "agentogami"
IMAGE_TAG = "{client}-app:{version}"

# Never copied into the build context: env files, keys, certificates, tokens, credentials, VCS, caches, builds. The copy
# (`_copy_tree`) matches every file and folder NAME at any depth; `.dockerignore` repeats the file patterns with `**/`
# because Docker's `*` does not cross a folder.
_SKIP_DIRS = {".git", ".github", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", ".mypy_cache",
              ".ruff_cache", "build", "dist", ".smoke", "secrets", ".secrets", ".ssh", ".aws", ".gnupg"}
_SECRET_FILES = (".env", ".env.*", "*.env", "*.pem", "*.key", "*.crt", "*.cer", "*.p12", "*.pfx", "*.token",
                 "id_rsa*", "id_ed25519*", "id_ecdsa*", "id_dsa*", "auth.json", ".npmrc", ".netrc", ".pypirc",
                 "credentials", "credentials.*", ".git-credentials")
_SKIP_FILES = _SECRET_FILES + ("*.pyc", "*.sqlite", "*.sqlite3", ".DS_Store")
_DOCKERIGNORE = (".env", "*.env", ".*", "RUNBOOK.md", "*.example", "ui", "nginx.conf",
                 *("**/" + pattern for pattern in _SECRET_FILES),
                 *("**/" + name for name in ("secrets", ".secrets", ".ssh", ".aws", ".gnupg", ".git")))


class PackageError(Exception):
    """A fixed one-line refusal (never a secret value)."""

    def __init__(self, message: str) -> None:
        self.message = message
        super().__init__(message)


@dataclass(frozen=True)
class Packaged:
    out: Path
    client: str
    env: str
    image: str
    secret_variables: tuple[str, ...]
    files: tuple[str, ...]
    skipped: tuple[str, ...]


@dataclass(frozen=True)
class UpResult:
    ok: bool
    reason: str
    receipt: dict[str, Any] | None = None
    url: str | None = None


# ---- inputs ----------------------------------------------------------------------------------------------------------


def _skipped(name: str) -> bool:
    from fnmatch import fnmatch
    return any(fnmatch(name, pattern) for pattern in _SKIP_FILES)


def _pinned_release(project: Path) -> str:
    """The agentogami release the project pins (`agentogami[...] @ git+...@vX.Y.Z` in its pyproject.toml)."""
    try:
        text = (project / "pyproject.toml").read_text(encoding="utf-8")
    except OSError:
        raise PackageError("pyproject.toml: the project has none, so no agentogami release is pinned") from None
    found = re.search(r'"agentogami(?:\[[^\]]*\])?\s*@[^"]*@v(\d+(?:\.\d+)*[A-Za-z0-9.+-]*)"', text)
    if not found:
        raise PackageError("pyproject.toml: it pins no agentogami release (agentogami[kernel,service] @ git+...@vX.Y.Z)")
    return found.group(1)


def _wheel(wheel: Path, release: str) -> tuple[str, str]:
    """The wheel's file name and sha256, after its version equals the project's pin."""
    if not wheel.is_file() or wheel.suffix != ".whl":
        raise PackageError(f"--wheel: {wheel} is not a wheel file")
    found = re.match(r"^agentogami-([^-]+)-[^-]+-[^-]+-[^-]+\.whl$", wheel.name)
    if not found:
        raise PackageError(f"--wheel: {wheel.name} is not an agentogami wheel (agentogami-VERSION-py3-none-any.whl)")
    if found.group(1) != release:
        raise PackageError(f"--wheel: the wheel is agentogami {found.group(1)}, but the project pins {release}")
    return wheel.name, hashlib.sha256(wheel.read_bytes()).hexdigest()


def _secret_variables(deploy) -> tuple[str, ...]:
    """The environment variable of every `{secret: name}` reference of the deploy file, in file order."""
    names: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            if set(node) == {"secret"} and isinstance(node["secret"], str):
                names.append(variable_for(SecretRef(secret=node["secret"])))
            else:
                for value in node.values():
                    walk(value)
        elif isinstance(node, (list, tuple)):
            for value in node:
                walk(value)

    walk(deploy.model_dump(mode="json"))
    return tuple(dict.fromkeys(names))


def _knowledge_facts(project: Path, spec) -> dict[str, Any]:
    """What `--up` checks about the agent's knowledge (e2e golden bakery, D6): the indexes the package carries (`knowledge/<name>/`)
    and whether the spec lists sources it reads (`capabilities.retrieval.sources`), so a package that lists sources and carries
    none is told, not smoked green."""
    folder = project / "knowledge"
    indexes = sorted(path.name for path in folder.iterdir() if path.is_dir()) if folder.is_dir() else []
    listed = (spec.capabilities.get("retrieval") or {}).get("sources")
    return {"indexes": indexes, "expected": bool(listed)}


def _delivery(client):
    """The client's delivery file (05.53), or `None`. A refused file is a `PackageError`."""
    from agentogami.hosts.delivery import DeliveryRefused, load_delivery
    try:
        return load_delivery(client)
    except DeliveryRefused as refused:
        raise PackageError(str(refused)) from None


def _delivery_variables(delivery) -> tuple[str, ...]:
    """The environment variable of every secret the delivery file names (the widget's session and identity secrets)."""
    if delivery is None or delivery.widget is None:
        return ()
    refs = [delivery.widget.session_secret, *([delivery.widget.identity_secret] if delivery.widget.identity_secret else [])]
    return tuple(variable_for(ref) for ref in refs)


def _load(project: Path, env: str):
    """The project's spec and deploy file, checked as the host checks them before a database (no secret is resolved)."""
    from agentogami.capabilities.catalog import CATALOG
    from agentogami.contracts import SpecRejected
    from agentogami.hosts.check import _client_importable  # the client's folder on sys.path for this call only, then put back
    from agentogami.hosts.client import ClientFileMissing, check_environment, load_client
    from agentogami.hosts.requirements import profile_requirements
    from agentogami.hosts.settings import SettingsError
    from agentogami.kernel.compose import validate
    try:
        client = load_client(project, env)
        check_environment(client)
        with _client_importable(client.root, client.spec.tools.modules):
            from agentogami.hosts.code_sandbox import door_binding   # S2 / a project built for the sidecar beside it
            verdict = validate(client.spec, client.deploy, catalog=CATALOG, execution=door_binding(client.spec, env),
                               act_requirements=profile_requirements(client.spec.profile), _client_root=client.root)
            if client.spec.skills:
                # Pinned skills are verified at the client root, as the host's start check does (hosts/__main__.py);
                # a local skill needs no secret, so none is resolved here either.
                from agentogami.kernel.compose.skill_pins import review_skill_pins, verified_skill_report
                verdict = verified_skill_report(verdict, review_skill_pins(
                    client.spec, root=client.root, env=client.deploy.environment, secrets=None))
        # S4-1: the sandbox rules Go live and the appliance build apply (hosts/sandbox_service.py), whatever `validate` says
        from agentogami.hosts.sandbox_service import refusal
        problem = refusal({"capabilities": dict(client.spec.capabilities), "profile": client.spec.profile.value},
                          client.spec.audience, door="a package does not carry; an agent that runs code needs the private code sandbox")
        if problem is not None:
            raise PackageError(f"agent.yaml: {problem}")
    except ClientFileMissing as missing:
        raise PackageError(str(missing)) from None
    except SettingsError as refused:
        raise PackageError(str(refused)) from None
    except SpecRejected:  # a refused file: `agentogami check` names the rule; this line never echoes file content
        raise PackageError(f"agent.yaml or deploy/{env}.yaml is refused: run `agentogami check --env {env}` for the findings") from None
    if not verdict.ok:
        raise PackageError(f"agent.yaml with deploy/{env}.yaml is refused: run `agentogami check --env {env}` for the findings")
    return client


# ---- rendering -------------------------------------------------------------------------------------------------------


def _dockerfile(base_image: str, wheel_name: str, wheel_sha: str, client_id: str, env: str, egress_ip: str | None = None) -> str:
    # 05.56: the fixed egress IP is shown on the guided credential steps and the helper's page (`AGENTOGAMI_EGRESS_IP`).
    egress = f"ENV AGENTOGAMI_EGRESS_IP={egress_ip}\n" if egress_ip else ""
    return f"""# Written by `agentogami package`. Build context: this folder. No secret is copied or set here:
# secrets reach the container at run time from app.env (see compose.yaml and RUNBOOK.md).
FROM {base_image}
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY wheels/{wheel_name} /wheels/{wheel_name}
RUN echo "{wheel_sha}  /wheels/{wheel_name}" | sha256sum -c - \\
 && pip install "/wheels/{wheel_name}[kernel,service]" \\
 && rm -rf /wheels
COPY project/ /app/project/
RUN useradd --system --uid 10001 --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin agent \\
 && mkdir -p /data/artifacts && chown -R agent:agent /data
# Behind the package's nginx (which overwrites X-Forwarded-For with $remote_addr) the client address is that header.
ENV AGENTOGAMI_TRUST_PROXY=1
{egress}ENV PYTHONPATH=/app/project/src AGENTOGAMI_CLIENT_ROOT=/app/project AGENTOGAMI_ENV={env} AGENTOGAMI_CLIENT_ID={client_id} AGENTOGAMI_BIND=0.0.0.0 \\
    AGENTOGAMI_PORT={APP_PORT} AGENTOGAMI_ARTIFACTS_DIR=/data/artifacts AGENTOGAMI_DATA_DIR=/data HOME=/tmp
USER agent
WORKDIR /app/project
EXPOSE {APP_PORT}
HEALTHCHECK --interval=10s --timeout=4s --start-period=40s --retries=5 CMD ["python", "-c", "{HEALTH_PROBE}"]
CMD ["python", "-m", "agentogami.hosts"]
"""


def _hardened() -> dict[str, Any]:
    return {"cap_drop": ["ALL"], "security_opt": ["no-new-privileges:true"], "read_only": True, "restart": "unless-stopped"}


def _compose(client: str, image: str, sandbox_image: str | None = None, *, fast_start: bool = False) -> dict[str, Any]:
    doc = _compose_services(client, image, fast_start=fast_start)
    if sandbox_image is not None:
        # S2 / the agent's private code sandbox, a second container beside it (hosts/sandbox_service.py)
        from agentogami.hosts.sandbox_service import add_sidecar
        add_sidecar(doc, "app", sandbox_image, skills="./project/skills")
    return doc


def _compose_services(client: str, image: str, *, fast_start: bool = False) -> dict[str, Any]:
    """The three services. `fast_start` adds `start_interval` to each health check (and a start period to the two that had none):
    only for a Docker Engine of 25 or later, which this file cannot know, so the caller says."""
    doc = {
        "name": client,
        "services": {
            "app": {
                "image": image, "build": {"context": ".", "dockerfile": "Dockerfile"}, "init": True,
                **_hardened(),
                "env_file": ["app.env"],
                "networks": ["edge", "backend"],
                "tmpfs": ["/tmp"],
                "volumes": ["data:/data"],
                "depends_on": {"postgres": {"condition": "service_healthy"}},
                "stop_grace_period": "60s",
                "healthcheck": {"test": ["CMD", "python", "-c", HEALTH_PROBE], "interval": "10s", "timeout": "4s",
                                "retries": 5, "start_period": "40s"},
            },
            "postgres": {
                "image": POSTGRES_IMAGE, **_hardened(), "user": "999:999",
                "env_file": ["db.env"],
                "networks": ["backend"],
                "environment": {"POSTGRES_USER": POSTGRES_USER, "POSTGRES_DB": POSTGRES_DB},
                "tmpfs": ["/tmp", "/var/run/postgresql"],
                "volumes": ["pgdata:/var/lib/postgresql/data"],
                "healthcheck": {"test": ["CMD-SHELL", f"pg_isready -U {POSTGRES_USER} -d {POSTGRES_DB}"],
                                "interval": "5s", "timeout": "4s", "retries": 20},
            },
            "ui": {
                "image": UI_IMAGE, **_hardened(),
                "networks": ["edge"],
                "ports": [f"127.0.0.1:${{AGENTOGAMI_UI_PORT:-{DEFAULT_UI_HOST_PORT}}}:{UI_PORT}"],
                "tmpfs": ["/tmp"],
                "volumes": ["./ui:/usr/share/nginx/html:ro", "./nginx.conf:/etc/nginx/conf.d/default.conf:ro"],
                "depends_on": {"app": {"condition": "service_healthy"}},
                "healthcheck": {"test": ["CMD", *UI_PROBE, f"http://127.0.0.1:{UI_PORT}/"],
                                "interval": "10s", "timeout": "4s", "retries": 5},
            },
        },
        # ui <-> app on `edge`; app <-> postgres on `backend`, which has no route out. The ui cannot reach the database.
        "networks": {"edge": {}, "backend": {"internal": True}},
        "volumes": {"data": {}, "pgdata": {}},
    }
    if fast_start:
        for service in doc["services"].values():
            check = service["healthcheck"]
            check.setdefault("start_period", HEALTH_START_PERIOD)     # the app keeps its own
            check["start_interval"] = HEALTH_START_INTERVAL
    return doc


def _instance_body_bytes() -> int:
    """The JSON body cap this instance runs with: `AGENTOGAMI_MAX_BODY_BYTES` when set (as `HostSettings.from_env` reads it), else the
    host's default. A value that is not a positive whole number is the settings loader's refusal to make, not this file's: the default."""
    from agentogami.hosts.settings import MAX_BODY_BYTES_VAR, HostSettings
    raw = os.environ.get(MAX_BODY_BYTES_VAR, "").strip()
    return int(raw) if raw.isdigit() and int(raw) > 0 else HostSettings.max_body_bytes


def _upload_body_bytes(max_body_bytes: int | None = None) -> int:
    """The body cap of the attachment upload route, in bytes: the host's own number for that exact route (`hosts/attachments.py:
    upload_body_cap`, from the instance's JSON cap), so neither the proxy nor the host is stricter than the other. NET-NEW
    (docs/REFERENCE-PARAMETERS.md "Attachments"): 's four 25 MiB files plus framing. Everything else keeps its own cap."""
    from agentogami.hosts.attachments import upload_body_cap
    return upload_body_cap(_instance_body_bytes() if max_body_bytes is None else max_body_bytes)


def _nginx(max_body_bytes: int | None = None) -> str:
    proxy = f"""proxy_pass http://app:{APP_PORT};
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $remote_addr;
        proxy_buffering off;
        proxy_cache off;
        proxy_read_timeout 3600s;"""
    body = _instance_body_bytes() if max_body_bytes is None else max_body_bytes
    default_cap = "10m" if body <= 10 * 1024 * 1024 else str(body)   # nginx is never stricter than the host's own JSON cap
    return f"""# Written by `agentogami package`: the chat page, and /api, /widget/, /v1/ and /mcp to the app (the run events are a stream, so no buffering).
server {{
    listen {UI_PORT};
    server_name _;
    root /usr/share/nginx/html;
    index index.html;
    server_tokens off;
    add_header Content-Security-Policy "default-src 'self'; connect-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'" always;
    add_header X-Content-Type-Options nosniff always;
    add_header X-Frame-Options DENY always;
    add_header Referrer-Policy no-referrer always;
    client_max_body_size {default_cap};

    # An attachment upload (Studio's paperclip: up to 25 MiB a file, one file a request; the app takes up to 8 files in a
    # request for an admin or a paid account). Only this exact route may carry more than the default, and only by POST. The regex location
    # wins over /api/. It has no add_header of its own, so the server-wide security headers still apply. The cap is the host's own for the
    # route (a direct body larger than 's four files is refused here); Cloudflare in front allows 100 MB a request and answers 524 after 100 s without a reply.
    location ~ ^/api/sessions/[^/]+/attachments$ {{
        limit_except POST {{
            deny all;
        }}
        client_max_body_size {_upload_body_bytes(body)};
        {proxy}
    }}

    location /api/ {{
        {proxy}
    }}

    # 05.53: the public chat channel (the page and the widget) and the OpenAI-compatible endpoint. The browser's Origin
    # header reaches the app unchanged: the app, not this proxy, decides which sites may use the widget.
    location /widget/ {{
        {proxy}
    }}

    location /v1/ {{
        {proxy}
    }}

    #  phase 2: the MCP endpoint (Streamable HTTP: a POST answered as a server-sent stream, so no buffering, as above). An exact
    # location: only /mcp itself is the app's. The Origin header reaches the app unchanged (it refuses a page of another host).
    location = /mcp {{
        {proxy}
    }}

    # Google's callback carries the sign-in `code` and `state` in its query string. An exact location (it wins over
    # /api/), neither access-logged nor error-logged here, the same treatment as /c/; the app redacts its own access line.
    location = /api/auth/google/callback {{
        access_log off;
        error_log /dev/null;
        {proxy}
    }}

    # 05.56: a client's "send to my developer" link. The link is a bearer secret in the address, so this one place is neither
    # access-logged nor error-logged here (an error line names the request address), and the app answers it with no-store, no-referrer and a policy that loads nothing.
    location /c/ {{
        access_log off;
        error_log /dev/null;
        {proxy}
    }}

    # The delivered chat page (a page of its own, not the studio) and the widget script a client's site loads.
    location = /chat {{
        try_files /chat.html =404;
    }}

    location = /widget.js {{
        try_files /widget.js =404;
        add_header Cache-Control "public, max-age=300" always;
        add_header X-Content-Type-Options nosniff always;
    }}

    location / {{
        try_files $uri $uri/ /index.html;
    }}
}}
"""


def _app_env_example(client: str, variables: Sequence[str]) -> str:
    lines = [f"# {client}: secrets the app reads at run time. Copy to app.env, fill every value, never commit it.",
             "# Reference names come from deploy/<env>.yaml; the DSN uses the password of db.env:",
             f"#   postgresql+psycopg://{POSTGRES_USER}:<POSTGRES_PASSWORD>@postgres:5432/{POSTGRES_DB}"]
    lines += [f"{name}=" for name in variables]
    return "\n".join(lines) + "\n"


def _db_env_example(client: str) -> str:
    return f"# {client}: the database's password. Copy to db.env, fill it, never commit it.\nPOSTGRES_PASSWORD=\n"


def _sandbox_runbook(sandbox_image: str | None, release: str) -> tuple[str, str]:
    """(the install step that loads the sidecar's image, the runbook's closing paragraph about the code sandbox)."""
    if sandbox_image is None:
        return "", ("Run code in a sandbox is not enabled by this package (the app has no Docker access). The sandbox image "
                    "and its distribution materials are delivered separately (04.57).")
    step = f"""
   This agent runs code, so it has a second container, the private code sandbox. Make its image available once, before
   starting (see "The private code sandbox" below): `docker load -i agentogami-code-sandbox-{release}.tar`."""
    words = f"""The agent can write and run code (a script that totals a sheet, a conversion, a skill's script) in a small
private code sandbox: a container of its own, beside the agent, named `sandbox` in `compose.yaml`. It has **no internet,
no passwords or keys, no access to the database and none to your files**; it holds only each conversation's own working
folder, which it clears after an hour of quiet, and it is limited in memory, processes and processor. The agent's own
container never runs the code, and the sandbox starts and stops with it (`docker compose up -d --wait`). Nothing asks
before each run inside the box: it has nothing to protect and nothing to reach.

**The image.** The sandbox is a separate image, delivered with this package as `agentogami-code-sandbox-{release}.tar`
(with its notices). Load it once on the host that runs the stack: `docker load -i agentogami-code-sandbox-{release}.tar`.
If you build it yourself instead, use the `deploy/code-sandbox/` folder of the agentogami repository for release {release}
(`DOCKER_BUILDKIT=0 docker build --network none -f deploy/code-sandbox/Dockerfile agentogami/adapters/code_sandbox`; its
base is the sandbox runtime image delivered with it, 04.57). Either way, check that this is the image `compose.yaml`
names: `docker image inspect --format '{{{{.RepoDigests}}}}' <the image's name>` prints a digest, and `compose.yaml` pins
`{sandbox_image}`. If it differs, run `agentogami package` again with `--sandbox-image NAME@sha256:...` for your build.

**Its notices.** The image carries the licences of everything in it: `docker run --rm --pull never --network none
--entrypoint cat {sandbox_image} /opt/agentogami/THIRD_PARTY_NOTICES.md`, and the `licenses/` folder beside it. Keep them
with the image wherever you pass it on.

**Files.** A person's file goes into their conversation's sandbox folder with
`POST /api/sessions/<conversation>/sandbox/files?name=report.csv` (the file is the request body, at most 8 MiB; it lands
in `uploads/` where the agent reads it), and a file the agent made is listed by `GET /api/sessions/<conversation>/sandbox/files`
and downloaded from `GET /api/sessions/<conversation>/sandbox/files/<path>`, both with the person's token."""
    return step, words


def _runbook(client: str, env: str, image: str, release: str, variables: Sequence[str], egress_ip: str | None,
             knowledge: bool = False, sandbox_image: str | None = None) -> str:
    load = (f"""
   The project carries exported knowledge (`knowledge/`): load it once the stack is up, through this project's own embedding
   route (texts only were exported, no vector and no key):
   `docker compose exec app agentogami knowledge load --env {env}`; add `--tenant ACCOUNT` for the account that will search it
   (the client's id by default) and `--dry-run` to check the export first. A second run refreshes, it never duplicates."""
            if knowledge else "")
    ip = egress_ip if egress_ip else "NOT YET SUPPLIED"
    sandbox_step, sandbox_words = _sandbox_runbook(sandbox_image, release)
    names = "\n".join(f"- `{name}`" for name in variables)
    return f"""# {client}: runbook (agentogami {release}, environment `{env}`)

One container per client: this folder is {client}'s alone. It is never shared with another client's data,
database or credentials. The owner and the owner's team operate it: installation, credential renewal, backups and
approving updates. There is no automatic hosting.

## Fixed egress IP

| Field | Value |
|---|---|
| Fixed egress IP (the address a client database allowlists for this deployment) | **{ip}** |

The value is the deployment's reserved public address, observed at the destination. See `deploy/sandbox/DELIVERY.md`
in the agentogami repository, section 1, for the record to keep. A client database must allow this address and no pool.

## Install (a person does this, on the client's own host)

1. `cp app.env.example app.env` and `cp db.env.example db.env`; fill every value. Set the password in the DSN to the
   one in `db.env`. The variables the app reads:
{names}
2. `docker compose build app`{sandbox_step}
3. `docker compose up -d --wait postgres`
4. Migrate, in this order:
   - `docker compose run --rm --no-deps app agentogami migrate --env {env}`
   - stop any older deployment of this client, then
     `docker compose run --rm --no-deps app agentogami migrate --env {env} --contract`
5. `docker compose up -d --wait`{load}
6. Open `http://127.0.0.1:${{AGENTOGAMI_UI_PORT:-{DEFAULT_UI_HOST_PORT}}}/`. Every published port is bound to 127.0.0.1;
   to reach it from elsewhere, use an SSH tunnel or a TLS reverse proxy you operate.

## Ways to reach the agent (05.53)

- The chat page: `http://127.0.0.1:${{AGENTOGAMI_UI_PORT:-{DEFAULT_UI_HOST_PORT}}}/chat`, when `deploy/{env}.delivery.yaml`
  has a `widget:` block. The page's own address must be in that block's `allowed_origins`.
- The widget, on the client's site (one script tag; the site's server computes the signed user values, never the browser):
  `<script src="https://YOUR-HOST/widget.js" data-key="PUBLIC_KEY" async></script>`.
  A signed user adds `data-user-id`, `data-user-ts` and `data-user-hmac`
  (`HMAC-SHA256(identity secret, "agentogami-widget-identity-v1" LF key LF ts LF user id)`, hex).
- The OpenAI-compatible endpoint: `POST /v1/chat/completions` with a token of `identity.tokens` as the API key. A key that
  serves several end users must send the OpenAI `user` field (or `X-Agentogami-Session`) per person, or two people who open
  alike share one conversation.
- The API reference: `/api/docs`, when the delivery file sets `docs: true`.
- A "send to my developer" link (`/c/...`, made on a credential card) opens one write-only card for whoever holds it: single
  use, 24 hours, revocable. It is a secret in the address, so this package's nginx does not access-log that path; do not
  turn that back on, and do not paste such a link into a ticket or a chat that others read. The card shows the fixed egress
  IP above when the image was built with it.
- **Never publish the app's own port.** The rate limit reads the client address from the `X-Forwarded-For` header that this
  package's nginx writes (`AGENTOGAMI_TRUST_PROXY=1` in the image); a client that can reach the app directly could send that header
  itself and dodge the limit. Publish only the nginx port. If you put another proxy or a CDN in front of this nginx, every
  visitor shares that proxy's address and one rate-limit bucket (10 sessions a minute for everyone: it fails safe, but it
  locks your own customers out); that setup needs nginx's `real_ip` module configured first.

## Operate

- Health: `docker compose ps` (the app, the database and the page each have a health check). The app's check is
  `GET /api/healthz` (200 ok, or 503 degraded when the database or a loop is down).
- Logs: `docker compose logs -f app`. They hold no secret value.
- Backups: dump the database (`docker compose exec postgres pg_dump -U {POSTGRES_USER} {POSTGRES_DB}`) and keep the
  `data` volume (artifacts). Test a restore before relying on one.
- Credential renewal: change the value in `app.env`, then `docker compose up -d --force-recreate app`.
- Update: agentogami releases are pinned (05.45). Bump the pin, build a new package, repeat steps 2 to 5. A release with a
  contract migration needs the maintenance stop in step 4.

## What this package pins

| Part | Pinned as |
|---|---|
| Base image | `{BASE_IMAGE}` |
| Database | `{POSTGRES_IMAGE}` |
| Chat page server | `{UI_IMAGE}` |
| App image tag | `{image}` |
| agentogami | wheel `{release}`, sha256 checked in the Dockerfile |
{('| Code sandbox image | `' + sandbox_image + '` |' + chr(10)) if sandbox_image else ''}
{('## The private code sandbox' + chr(10) + chr(10)) if sandbox_image else ''}{sandbox_words}
"""


def render_packaged(project: Path, out: Path, *, wheel: Path, ui_dist: Path, env: str = "prod",
                    base_image: str = BASE_IMAGE, egress_ip: str | None = None,
                    sandbox_image: str | None = None) -> Packaged:
    """Write the package to `out`. Raises `PackageError` with nothing left behind."""
    project = project.resolve()
    if not _PINNED.match(base_image):
        raise PackageError("--base-image: the base image must be pinned by digest (name[:tag]@sha256:<64 hex>)")
    if egress_ip is not None:
        try:
            egress_ip = str(ipaddress.ip_address(egress_ip))
        except ValueError:
            raise PackageError("--egress-ip: not an IP address") from None
    if not (ui_dist / "index.html").is_file():
        raise PackageError(f"--ui-dist: {ui_dist} holds no index.html (build the chat page: npm run build in ui/)")
    release = _pinned_release(project)
    wheel_name, wheel_sha = _wheel(wheel, release)
    if release != __version__:
        raise PackageError(f"the project pins agentogami {release}, but this is agentogami {__version__}: package with the pinned release")
    client = _load(project, env)
    # An agent with a custom tool runs its code only in the sidecar, as one with the code sandbox does
    sandboxed = ("code_sandbox" in client.spec.capabilities
                 or any(module.startswith("agentogami_tool_") for module in client.spec.tools.modules))
    if sandboxed and not (sandbox_image and _PINNED.match(sandbox_image)):
        raise PackageError("--sandbox-image: this agent runs code in a private sandbox, whose image must be named and pinned by "
                           "digest (name[:tag]@sha256:<64 hex>); RUNBOOK.md of the delivery says how to get it")
    if not sandboxed and sandbox_image is not None:
        raise PackageError("--sandbox-image: this agent has no code sandbox, so it has no sandbox image")
    delivery = _delivery(client)
    if delivery is not None and delivery.widget is not None:
        for name in ("chat.html", "widget.js"):
            if not (ui_dist / name).is_file():
                raise PackageError(f"--ui-dist: {ui_dist} holds no {name} (the project delivers a chat widget: npm run build in ui/)")
    variables = tuple(dict.fromkeys((*_secret_variables(client.deploy), *_delivery_variables(delivery))))
    name = client.spec.name
    image = IMAGE_TAG.format(client=name, version=release)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise PackageError(f"--out: {out} exists and is not empty (nothing is ever overwritten)")
    created_root = not out.exists()
    skipped: list[str] = []
    files: list[str] = []
    try:
        out.mkdir(parents=True, exist_ok=True)
        _copy_tree(project, out / "project", skipped, files, root=out, filter_names=True)
        if sandboxed:
            (out / "project" / "skills").mkdir(exist_ok=True)   # the sidecar's read-only /skills: its source always exists
        _copy_tree(ui_dist, out / "ui", [], files, root=out, filter_names=False)
        (out / "wheels").mkdir()
        shutil.copyfile(wheel, out / "wheels" / wheel_name)
        files.append(f"wheels/{wheel_name}")
        texts = {
            "Dockerfile": _dockerfile(base_image, wheel_name, wheel_sha, name, env, egress_ip),
            "compose.yaml": "# Written by `agentogami package`. Hardened; secrets from app.env and db.env only.\n"
                            + yaml.safe_dump(_compose(name, image, sandbox_image), sort_keys=False),
            "nginx.conf": _nginx(),
            ".dockerignore": "\n".join(_DOCKERIGNORE) + "\n",
            "app.env.example": _app_env_example(name, variables),
            "db.env.example": _db_env_example(name),
            "RUNBOOK.md": _runbook(name, env, image, release, variables, egress_ip, (project / "knowledge").is_dir(),
                                sandbox_image),
            "package.json": json.dumps({
                "schema": 1, "client": name, "environment": env, "agentogami_version": release, "image": image,
                "base_image": base_image, "wheel": {"name": wheel_name, "sha256": wheel_sha},
                "images": {"postgres": POSTGRES_IMAGE, "ui": UI_IMAGE, **({"sandbox": sandbox_image} if sandbox_image else {})},
                "secret_variables": list(variables),
                "egress_ip": egress_ip, "knowledge": _knowledge_facts(project, client.spec),
            }, indent=2, sort_keys=True) + "\n",
        }
        for relative, text in texts.items():
            (out / relative).write_text(text, encoding="utf-8")
            files.append(relative)
    except BaseException:
        if created_root:
            shutil.rmtree(out, ignore_errors=True)
        else:
            for child in out.iterdir():
                shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink(missing_ok=True)
        raise
    return Packaged(out=out, client=name, env=env, image=image, secret_variables=variables, files=tuple(sorted(files)),
                    skipped=tuple(sorted(set(skipped))))


def _copy_tree(source: Path, destination: Path, skipped: list[str], files: list[str], *, root: Path,
               filter_names: bool) -> None:
    """Copy regular files only: no link is followed, and (for the project) no env file, key or build folder is taken."""
    destination.mkdir()
    for current, dirs, names in os.walk(source, followlinks=False):
        here = Path(current)
        relative = here.relative_to(source)
        kept = []
        for directory in sorted(dirs):
            if (here / directory).is_symlink():
                raise PackageError(f"{(relative / directory).as_posix()}: a link is not packaged")
            if filter_names and directory in _SKIP_DIRS:
                skipped.append(directory + "/")
            else:
                kept.append(directory)
        dirs[:] = kept
        for directory in kept:
            (destination / relative / directory).mkdir(parents=True, exist_ok=True)
        for filename in sorted(names):
            path = here / filename
            if path.is_symlink() or not path.is_file():
                raise PackageError(f"{(relative / filename).as_posix()}: only regular files are packaged")
            if filter_names and _skipped(filename):
                skipped.append(filename)
                continue
            target = destination / relative / filename
            shutil.copyfile(path, target)
            files.append(target.relative_to(root).as_posix())


def package(project: Path, out: Path | None, **kwargs: Any) -> Packaged:
    """`render_packaged` with the default `--out` (`<PROJECT>-package` beside the project)."""
    project = project.resolve()
    return render_packaged(project, out if out is not None else project.parent / f"{project.name}-package", **kwargs)


# ---- --up ------------------------------------------------------------------------------------------------------------

Docker = Callable[..., "tuple[int, str]"]


def run_docker(args: Sequence[str], *, timeout: float = 900) -> tuple[int, str]:
    """The Docker CLI: (exit code, stdout and stderr). Never raises for a failed command."""
    try:
        done = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=timeout, check=False)
    except FileNotFoundError:
        return 127, "docker is not installed"
    except subprocess.TimeoutExpired:
        return 124, f"docker {' '.join(args[:3])} timed out"
    return done.returncode, (done.stdout + done.stderr).strip()


_FAKE_GATEWAY = '''"""Stand-in for the model gateway, for `agentogami package --up` only. It answers every POST with a fixed text on the
wire the request used, through agentogami's own test wire encoder, an embeddings POST with a hashed vector per text, and a
GET of a model list with its one model, `stand-in`. It calls nothing and holds no key."""
import httpx, uvicorn
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from agentogami.testing.census.models import CensusTransport, Text

REPLY = "Smoke reply: the agent host, worker and database are working."


def embeddings(body):
    """One unit vector per input (a 1 at a position the text hashes to), `dimensions` long (1536 by default): enough for the
    knowledge load to store the texts and for a query to find them, with no model."""
    import hashlib, json
    asked = json.loads(body)
    size = int(asked.get("dimensions") or 1536)
    texts = asked["input"] if isinstance(asked["input"], list) else [asked["input"]]
    data = []
    for index, text in enumerate(texts):
        vector = [0.0] * size
        vector[int.from_bytes(hashlib.sha256(str(text).encode()).digest()[:4], "big") % size] = 1.0
        data.append({"object": "embedding", "index": index, "embedding": vector})
    return {"object": "list", "data": data, "model": asked.get("model", "smoke"),
            "usage": {"prompt_tokens": 0, "total_tokens": 0}}


async def handle(request):
    if request.method == "GET" and request.url.path.endswith("/models"):  # the model screen's key check (both wires)
        return JSONResponse({"object": "list", "data": [{"id": "stand-in", "object": "model"}], "has_more": False})
    if request.method == "GET":
        return JSONResponse({"ok": True})
    wire = "openai" if "/openai" in request.url.path else "anthropic"
    body = await request.body()
    if request.url.path.endswith("/embeddings"):
        return JSONResponse(embeddings(body))
    transport = CensusTransport(wire, [Text(REPLY, chunk_chars=12)])
    req = httpx.Request("POST", str(request.url), headers=dict(request.headers), content=body)
    resp = await transport.handle_async_request(req)
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        return StreamingResponse(resp.aiter_raw(), media_type="text/event-stream")
    return JSONResponse(resp.json())


app = Starlette(routes=[Route("/{path:path}", handle, methods=["GET", "POST"])])
if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=9000, log_level="warning")
'''


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _smoke_files(out: Path, manifest: dict[str, Any], image: str, ui_port: int) -> str:
    """Write `.smoke/` (see the module docstring) and return the smoke bearer token. Every value is generated here, now,
    and local to this folder."""
    smoke = out / ".smoke"
    shutil.rmtree(smoke, ignore_errors=True)
    smoke.mkdir()
    env = manifest["environment"]
    client = manifest["client"]
    password = secrets.token_urlsafe(24)
    token = "smoke-" + secrets.token_urlsafe(32)
    deploy = yaml.safe_load((out / "project" / "deploy" / f"{env}.yaml").read_text(encoding="utf-8"))
    for provider in deploy["providers"].values():
        provider["base_url"] = f"http://fake-gateway:9000/{provider['wire']}"
    deploy["identity"] = {"tokens": [{"token": {"secret": "smoke_token"}, "account": client, "user": "smoke",
                                      "scopes": ["tools.read", "workspace.build"], "roles": ["client"]}]}
    (smoke / f"deploy-{env}.yaml").write_text(yaml.safe_dump(deploy, sort_keys=False), encoding="utf-8")
    values = {name: ("postgresql+psycopg://%s:%s@postgres:5432/%s" % (POSTGRES_USER, password, POSTGRES_DB)
                     if name.endswith("_DSN") else "sk-smoke-" + secrets.token_urlsafe(24))
              for name in manifest["secret_variables"]}
    values["AGENTOGAMI_SECRET_SMOKE_TOKEN"] = token
    (smoke / "app.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    (smoke / "db.env").write_text(f"POSTGRES_PASSWORD={password}\n", encoding="utf-8")
    (smoke / "fake_gateway.py").write_text(_FAKE_GATEWAY, encoding="utf-8")
    overlay = f"""# Written by `agentogami package --up`; local tries only. The delivered package never names this file.
services:
  app:
    env_file: !override [.smoke/app.env]
    volumes:
      - data:/data
      - ./.smoke/deploy-{env}.yaml:/app/project/deploy/{env}.yaml:ro
    depends_on:
      fake-gateway: {{condition: service_healthy}}
  postgres:
    env_file: !override [.smoke/db.env]
  ui:
    ports: !override ["127.0.0.1:{ui_port}:{UI_PORT}"]
  fake-gateway:
    image: {image}
    pull_policy: never
    networks: [edge]
    cap_drop: [ALL]
    security_opt: ["no-new-privileges:true"]
    read_only: true
    tmpfs: [/tmp]
    command: ["python", "/smoke/fake_gateway.py"]
    volumes: ["./.smoke/fake_gateway.py:/smoke/fake_gateway.py:ro"]
    healthcheck:
      test: ["CMD", "python", "-c", "{SMOKE_GATEWAY_PROBE}"]
      interval: 3s
      timeout: 3s
      retries: 20
"""
    (smoke / "compose.smoke.yaml").write_text(overlay, encoding="utf-8")
    return token


# What the first chat's check keeps of a failed run: its id, the error's class name and 's reason code, never text
_ERROR_CLASS = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
MAX_EVENTS_BYTES = 262_144      # NET-NEW: one smoke run's replayed events; a longer stream is not read past this
PROVIDER_AUTH_WORDS = "the AI provider did not accept the account or key the agent uses (provider_auth)"
# The first chat's line for each of the registry's shown reasons (`kernel/events/registry.py:SHOWN_FAILURE_REASONS`)
REASON_WORDS = {
    "provider_auth": PROVIDER_AUTH_WORDS,
    "byok_key_unavailable": "the agent runs on your own provider key, which is missing or no longer opens; add it in Models & "
                            "Providers (byok_key_unavailable)",
    "model_settings_refused": "the agent's model settings cannot run on this deployment; change them in Models & Providers "
                              "(model_settings_refused)",
}


def failed_run_facts(events_text: str, *, shown: frozenset[str] | None = None) -> dict:
    """(B): `{error, reason}` of the last `run.failed` event in a run's replayed SSE body (`kernel/events/sse.frame`): the error's
    class name when it is one (a name, never a message), and the reason only when it is one of 's fixed codes. Anything else
    is left out, so no provider's words and no secret can be kept. `shown` widens the codes for the developer's own terminal
    chat (`hosts/dev_chat.py`), which may read every fixed code of the kernel; a host page keeps the default."""
    from agentogami.kernel.events.registry import SHOWN_FAILURE_REASONS
    allowed = SHOWN_FAILURE_REASONS if shown is None else shown
    found, event = {}, None
    for line in events_text.splitlines():
        if line.startswith("event: "):
            event = line[len("event: "):].strip()
        elif line.startswith("data: ") and event == "run.failed":
            try:
                payload = (json.loads(line[len("data: "):]) or {}).get("payload") or {}
            except (ValueError, AttributeError):
                continue
            error, reason = payload.get("error"), payload.get("reason")
            found = {"error": error if isinstance(error, str) and _ERROR_CLASS.fullmatch(error) else None,
                     "reason": reason if isinstance(reason, str) and reason in allowed else None}
        elif not line.strip():
            event = None
    return found


def smoke_chat(base_url: str, token: str, *, wait_s: float = 90, facts: dict | None = None, _call=None) -> tuple[bool, str]:
    """One chat through the chat page's own proxy: the page loads, `/api` answers 401 without a token, and a run started
    with the token completes. Returns (ok, one line). (B): a run that ended failed is read once more, its replayed events
    (`failed_run_facts`), so the line names a refused provider account or key, or the error's class; `facts`, when given, is
    filled with `{run_id, error, reason}` for the caller's record. `_call` replaces the HTTP call (tests only)."""
    import time

    def call(method: str, path: str, body: dict | None = None, auth: bool = True) -> tuple[int, Any]:
        if _call is not None:
            return _call(method, path, body, auth)
        request = urllib.request.Request(base_url + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json",
                                                  **({"Authorization": f"Bearer {token}"} if auth else {})})
        try:
            with urllib.request.urlopen(request, timeout=30) as reply:
                # A run's replayed events are read up to a bound; a failed run's stream ends after its terminal event
                raw = reply.read(MAX_EVENTS_BYTES) if path.endswith("/events") else reply.read()
                return reply.status, (json.loads(raw) if raw[:1] in (b"{", b"[") else raw.decode("utf-8", "replace"))
        except urllib.error.HTTPError as error:
            return error.code, None
        except OSError as error:
            return 0, type(error).__name__

    status, page = call("GET", "/", auth=False)
    if status != 200 or "<html" not in str(page).lower():
        return False, f"the chat page did not load (HTTP {status})"
    status, _ = call("GET", "/api/runs/none", auth=False)
    if status != 401:
        return False, f"/api without a token answered HTTP {status}, not 401"
    session = "smoke-" + secrets.token_hex(4)
    status, started = call("POST", f"/api/sessions/{session}/runs",
                           {"input": "Say hello.", "request_key": "smoke-" + secrets.token_hex(8)})
    if status != 202 or not isinstance(started, dict) or "run_id" not in started:
        return False, f"starting a run answered HTTP {status}"
    run_id = started["run_id"]
    deadline = time.monotonic() + wait_s
    last = ""
    while time.monotonic() < deadline:
        status, result = call("GET", f"/api/runs/{run_id}")
        last = str(result.get("status")) if isinstance(result, dict) else f"HTTP {status}"
        if last == "completed":
            return True, f"run {run_id} completed through the chat page"
        if last == "failed":
            return False, _failed_line(call, run_id, facts)
        if last in {"cancelled", "refused", "error"}:
            return False, f"run {run_id} ended {last}"
        time.sleep(1)
    return False, f"run {run_id} did not complete in {wait_s:.0f}s (last: {last})"


def _failed_line(call, run_id: str, facts: dict | None) -> str:
    """The line of a failed smoke run, from its own `run.failed` event when the events can be read (else today's words)."""
    status, body = call("GET", f"/api/runs/{run_id}/events")
    found = failed_run_facts(body[:MAX_EVENTS_BYTES]) if status == 200 and isinstance(body, str) else {}
    if facts is not None:
        facts.update(run_id=run_id, error=found.get("error"), reason=found.get("reason"))
    if found.get("reason") in REASON_WORDS:
        return f"run {run_id} ended failed: {REASON_WORDS[found['reason']]}"
    if found.get("error"):
        return f"run {run_id} ended failed ({found['error']})"
    return f"run {run_id} ended failed"


def _load_knowledge(docker: Docker, compose: Sequence[str], manifest: dict[str, Any], steps: dict[str, Any]) -> str | None:
    """The delivered agent answers from its documents with no manual step (e2e golden bakery, D6): a package that carries
    `knowledge/` has it loaded into the running stack's index (`agentogami knowledge load`, the step the runbook documents), and the
    try fails unless chunks were stored. A spec that lists knowledge sources while the package carries none fails too: the
    smoke chat's stand-in model would answer it green with an empty index. Returns the failure, or None."""
    facts = manifest.get("knowledge") or {}
    if not facts.get("indexes"):
        if facts.get("expected"):
            return ("the spec lists knowledge sources, but the package carries no knowledge/ folder to load: "
                    "the agent would answer from an empty index")
        return None
    code, text = docker([*compose, "exec", "-T", "app", "agentogami", "knowledge", "load", "--env", manifest["environment"],
                         "--json"], timeout=600)
    if code != 0:
        return "the knowledge load failed: " + text[-400:]
    try:
        loaded = json.loads(text.strip().splitlines()[-1])["indexes"]
        chunks = sum(int(item["embedded"]) for item in loaded)
    except (ValueError, KeyError, TypeError, IndexError):
        return "the knowledge load answered something this try cannot read"
    if chunks <= 0 or {item["index"] for item in loaded} != set(facts["indexes"]):
        return "the knowledge index is empty after the load: the agent would answer from nothing"
    steps["knowledge_loaded"] = chunks
    return None


def up(out: Path, *, docker: Docker = run_docker, smoke: Callable[[str, str], tuple[bool, str]] = smoke_chat,
       project_name: str | None = None, keep: bool = False, ui_port: int | None = None) -> UpResult:
    """A local try of the package in `out` (see the module docstring). The receipt is written last, and only if every step
    passed and the image digest and the app's health were read back."""
    out = out.resolve()
    receipt_file = out / "receipt.json"
    receipt_file.unlink(missing_ok=True)
    try:
        manifest = json.loads((out / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return UpResult(False, "package.json is missing: run `agentogami package` first")
    project_name = project_name or "agentogami-pkg-" + secrets.token_hex(3)
    image = manifest["image"]
    port = ui_port or _free_port()
    token = _smoke_files(out, manifest, image, port)
    compose = ["compose", "-p", project_name, "--project-directory", str(out), "-f", str(out / "compose.yaml"),
               "-f", str(out / ".smoke" / "compose.smoke.yaml")]
    steps = {"built": False, "booted": False, "migrated": False, "smoke_passed": False}

    def fail(reason: str) -> UpResult:
        return UpResult(False, reason)

    def step(label: str, args: Sequence[str], timeout: float = 900) -> str | None:
        code, text = docker([*compose, *args], timeout=timeout)
        return None if code == 0 else f"{label} failed: {text[-400:]}"

    url = f"http://127.0.0.1:{port}"
    try:
        for label, args in (("build", ["build", "app"]),):
            if problem := step(label, args):
                return fail(problem)
        steps["built"] = True
        if problem := step("start database", ["up", "-d", "--wait", "postgres"]):
            return fail("the database did not become healthy: " + problem)
        for args in (["agentogami", "migrate", "--env", manifest["environment"]],
                     ["agentogami", "migrate", "--env", manifest["environment"], "--contract"]):
            if problem := step("migrate", ["run", "--rm", "--no-deps", "app", *args]):
                return fail(problem)
        steps["migrated"] = True
        if problem := step("start", ["up", "-d", "--wait"], 600):
            return fail("the stack did not become healthy: " + problem)
        code, container = docker([*compose, "ps", "-q", "app"])
        container = container.strip()
        if code != 0 or not container:
            return fail("health could not be read back: the app container was not found")
        code, health = docker(["inspect", "--format", "{{.State.Health.Status}}", container])
        if code != 0 or health.strip() != "healthy":
            return fail(f"health read back as {health.strip() or 'nothing'}, not healthy")
        code, digest = docker(["image", "inspect", "--format", "{{.Id}}", image])
        digest = digest.strip()
        if code != 0 or not _DIGEST.match(digest):
            return fail("image digest could not be read back")
        code, running = docker(["inspect", "--format", "{{.Image}}", container])
        if code != 0 or running.strip() != digest:
            return fail("the running app container is not the image that was built (digest mismatch)")
        steps["booted"] = True
        if problem := _load_knowledge(docker, compose, manifest, steps):
            return fail(problem)
        ok, detail = smoke(url, token)
        if not ok:
            return fail("smoke chat failed: " + detail)
        steps["smoke_passed"] = True
        receipt = {
            "schema": 1, "status": "smoke_passed", "client": manifest["client"],
            "agentogami_version": manifest["agentogami_version"], "environment": manifest["environment"],
            "image": {"ref": image, "digest": digest, "base": manifest["base_image"]},
            "health": {"service": "app", "status": "healthy"}, "steps": steps,
            "smoke": detail, "provider": "offline-smoke",
            "note": "A local try with a stand-in model gateway. It is not a deployment.",
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        receipt_file.write_text(json.dumps(receipt, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return UpResult(True, detail, receipt, url if keep else None)
    finally:
        if not keep:
            docker([*compose, "down", "-v", "--remove-orphans"], timeout=300)
            # The throwaway values, the smoke token and the stand-in overlay are only for the try: a folder that has been
            # tried can be shipped. (`--keep` leaves them, for the stack that is still running.)
            shutil.rmtree(out / ".smoke", ignore_errors=True)
