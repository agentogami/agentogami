"""The Go live deployer as a Compose service: the `golive` service of `docker-compose.yml` starts here.

    python -m agentogami.hosts.golive_service

It is design/go-live-d353.md's variant (c3), "a deployer sidecar container with the socket": the same deployer
(`golive_deployer.py`), packaged so that `docker compose up` gives a self-hosted server a working Go live with no step on the host.
The platform app still never gets the Docker socket; this container does, and nothing else of the stack does.

It starts as root, only to prepare what the deployer needs, then runs the deployer as the `golive` user (`GOLIVE_UID`, made in the
Dockerfile) with the Docker socket's group added, never as root:

1. checks that `AGENTOGAMI_GOLIVE_HOME` is an absolute path. The served agents' Compose files bind-mount folders of that home, and
   the Docker daemon reads those paths on the host, so the service mounts the home at the SAME path inside (`docker-compose.yml`);
2. checks the Docker socket. Without one it logs one line saying what to set and waits: Studio then says the deployer is not
   running, and the rest of the stack works as before;
3. gives the home (0700) and the two spool folders to the `golive` user: `requests/` 2770 (the app, which carries the group as
   `group_add`, writes requests; the deployer moves them), `state/` 0750 (the deployer writes; the app reads it, mounted read-only);
4. writes the deployer's config into the home (`golive.yaml`, 0600), from the platform's own deploy file: every provider the
   platform has is a provider a served agent may use, at the same `base_url`. Ports, image and environment come from the service's
   environment (`docker-compose.yml`). Model calls of served agents go straight to the providers; a smoke chat is off. When the
   model server is a container of this stack (`deploy/compose.ollama.yml`), `AGENTOGAMI_GOLIVE_NETWORK` names the Docker network
   it is on, and only the served agents' apps join it;
5. writes the provider keys the served agents get (`provider.env`, 0600): exactly the `api_key` references of those providers,
   each resolved as the platform resolves it (a key set in Studio's Operator area first, then the environment), and nothing else
   of the environment, so the platform's database address and Studio's sign-in token never reach a served agent. A key changed in
   Studio reaches served agents after `docker compose restart golive` and a Start of each agent;
6. pulls the two pinned images a served agent runs beside the app (its database and its chat page), which the deployer never pulls.

Nothing here logs a value: a key that cannot be resolved is named, never shown.
"""
from __future__ import annotations

import asyncio
import os
import stat
import subprocess
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import yaml

__all__ = ['GOLIVE_UID', 'ServiceRefused', 'config_doc', 'main', 'parse_ports', 'provider_env', 'provider_refs', 'resolver']

GOLIVE_UID = GOLIVE_GID = 10002    # the Dockerfile's `golive` user; the app's container carries this group (`group_add`)
SPOOL = Path('/golive')             # both containers mount the spool volumes here (`requests/`, `state/`)
SOCKET = Path('/var/run/docker.sock')
PROVIDER_KEYS = Path('/platform/provider-keys.json')   # the app's sealed key store, its volume mounted read-only
CONFIG_FILE, PROVIDER_ENV = 'golive.yaml', 'provider.env'
DEFAULT_PORTS = '8100-8199'         # NET-NEW (REFERENCE-PARAMETERS "Go live in Docker Compose"): beside Studio's 8080
PROVIDER_LABEL = 'self-hosted'      # what a receipt names as the provider route: this server's own keys, no metering proxy


class ServiceRefused(ValueError):
    """The service cannot start the deployer: one line naming the setting, never a value."""


def parse_ports(value: str) -> tuple[int, int]:
    """`8100-8199` -> (8100, 8199): the range the served agents' chat pages are published in, on 127.0.0.1."""
    first, _, last = (value or '').strip().partition('-')
    try:
        low, high = int(first), int(last)
    except ValueError:
        raise ServiceRefused('AGENTOGAMI_GOLIVE_PORTS: a range such as 8100-8199') from None
    if not 1024 <= low <= high <= 65535:
        raise ServiceRefused('AGENTOGAMI_GOLIVE_PORTS: two ports from 1024 to 65535, the first not above the last')
    return low, high


def provider_refs(deploy: Mapping[str, Any]) -> dict[str, str]:
    """{provider name: the secret name of its `api_key`} for each provider of the platform's deploy file that has one."""
    found = {}
    for name, row in (deploy.get('providers') or {}).items():
        key = row.get('api_key') if isinstance(row, Mapping) else None
        if isinstance(key, Mapping) and isinstance(key.get('secret'), str):
            found[str(name)] = key['secret']
    return found


def config_doc(environ: Mapping[str, str], deploy: Mapping[str, Any], home: Path, spool: Path = SPOOL) -> dict:
    """The deployer's config (golive_deployer.DeployerConfig) for this Compose stack."""
    image = (environ.get('AGENTOGAMI_GOLIVE_IMAGE') or '').strip()
    if not image:
        raise ServiceRefused('AGENTOGAMI_GOLIVE_IMAGE: the image the served agents run (the stack sets it)')
    providers = {}
    for name, row in (deploy.get('providers') or {}).items():
        if isinstance(row, Mapping) and isinstance(row.get('base_url'), str):
            providers[str(name)] = {'base_url': row['base_url']}
    if not providers:
        raise ServiceRefused('the deploy file names no provider with a base_url')
    subnets = (environ.get('AGENTOGAMI_GOLIVE_SUBNETS') or '').strip()
    network = (environ.get('AGENTOGAMI_GOLIVE_NETWORK') or '').strip()
    return {
        **({'subnet_range': subnets} if subnets else {}),
        **({'network': network} if network else {}),
        'spool': str(spool), 'home': str(home), 'image': image,
        'env': (environ.get('AGENTOGAMI_ENV') or 'prod').strip(),
        'ui_dist': (environ.get('AGENTOGAMI_UI_DIR') or '/app/ui-dist').strip(),
        'ports': list(parse_ports(environ.get('AGENTOGAMI_GOLIVE_PORTS') or DEFAULT_PORTS)),
        'project_prefix': 'agentogami-live', 'providers': providers, 'provider_label': PROVIDER_LABEL,
        'provider_env_file': str(home / PROVIDER_ENV), 'smoke_chat': False,
    }


def provider_env(deploy: Mapping[str, Any], resolve: Callable[[str], str | None]) -> tuple[str, list[str]]:
    """(the provider env file's text, the secret names that resolved to nothing). Only the providers' own key references."""
    from agentogami.hosts.golive_deployer import secret_variable
    lines, missing = [], []
    for secret in sorted(set(provider_refs(deploy).values())):
        value = resolve(secret)
        if not value or '\n' in value or '\r' in value:
            missing.append(secret)
            continue
        lines.append(f'{secret_variable(secret)}={value}\n')
    return ''.join(lines), missing


def reranker_line(environ: Mapping[str, str]) -> str:
    """The line of the provider env file that gives each served agent this server's reranker; empty when there is none."""
    from agentogami.hosts.knowledge_wiring import RERANKER_URL_VAR, reranker_at
    found = reranker_at(environ)
    return '' if found is None else f'{RERANKER_URL_VAR}={found.base_url}\n'


def resolver(environ: Mapping[str, str], store_path: Path = PROVIDER_KEYS) -> Callable[[str], str | None]:
    """The platform's own order: a key set in Studio's Operator area (the app's sealed store, read-only here), then the
    environment. A store that is not there, or does not read, leaves the environment."""
    from agentogami.contracts import SecretRef, SecretUnavailable
    from agentogami.hosts.golive_deployer import secret_variable
    store = None
    if store_path.is_file() and store_path.with_name(store_path.name + '.key').is_file():
        from agentogami.hosts.provider_keys import ProviderKeys
        from agentogami.hosts.settings import SettingsError
        try:
            store = ProviderKeys.open(store_path)
        except SettingsError:
            _say('the provider keys set in Studio could not be read; served agents use the keys of .env')

    def resolve(secret: str) -> str | None:
        if store is not None and store.has(secret):
            try:
                return asyncio.run(store.resolve(SecretRef(secret=secret))).reveal()
            except SecretUnavailable:
                pass
        return (environ.get(secret_variable(secret)) or '').strip() or None
    return resolve


def _say(line: str) -> None:
    print(f'golive service: {line}', file=sys.stderr, flush=True)


def _wait_forever(reason: str) -> None:
    """A deployer that cannot work says why once and stays up without restarting, so `docker compose up --wait` and Studio work."""
    _say(reason)
    while True:
        time.sleep(3600)


def _own(path: Path, mode: int) -> None:
    path.mkdir(parents=True, exist_ok=True)
    try:
        os.chown(path, GOLIVE_UID, GOLIVE_GID)
    except PermissionError:
        _say(f'{path} could not be given to the golive user')
    os.chmod(path, mode)


def _write(path: Path, text: str) -> None:
    descriptor = os.open(path.with_name(path.name + '.part'), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, 'w', encoding='utf-8') as handle:
        handle.write(text)
    os.chown(path.with_name(path.name + '.part'), GOLIVE_UID, GOLIVE_GID)
    os.replace(path.with_name(path.name + '.part'), path)


def _pull(image: str) -> None:
    if subprocess.run(['docker', 'image', 'inspect', image], capture_output=True, check=False).returncode == 0:
        return
    _say(f'pulling {image.split("@")[0]} for the served agents')
    if subprocess.run(['docker', 'pull', '-q', image], capture_output=True, check=False).returncode != 0:
        _say(f'{image.split("@")[0]} could not be pulled; a Go live fails until it is on this server')


def main(environ: Mapping[str, str] | None = None) -> None:
    environ = os.environ if environ is None else environ
    raw_home = (environ.get('AGENTOGAMI_GOLIVE_HOME') or '').strip()
    if not raw_home or not Path(raw_home).is_absolute():
        _wait_forever('AGENTOGAMI_GOLIVE_HOME must be an absolute path, mounted at the same path (docker-compose.yml)')
    home = Path(raw_home)
    try:
        socket_gid = os.stat(SOCKET).st_gid if stat.S_ISSOCK(os.stat(SOCKET).st_mode) else None
    except OSError:
        socket_gid = None
    if socket_gid is None:
        _wait_forever(f'no Docker socket at {SOCKET}: set DOCKER_SOCKET in .env to your Docker socket and run '
                      '`docker compose up -d` again; until then Go live waits')
    root = Path(environ.get('AGENTOGAMI_CLIENT_ROOT') or '/app/clients/brain')
    env = (environ.get('AGENTOGAMI_ENV') or 'prod').strip()
    try:
        deploy = yaml.safe_load((root / 'deploy' / f'{env}.yaml').read_text(encoding='utf-8')) or {}
        doc = config_doc(environ, deploy, home)
    except (OSError, yaml.YAMLError, ServiceRefused) as error:
        _wait_forever(f'the deployer config could not be made: {error if isinstance(error, ServiceRefused) else type(error).__name__}')
    _own(home, 0o700)
    _own(SPOOL / 'requests', 0o2770)
    _own(SPOOL / 'state', 0o750)
    text, missing = provider_env(deploy, resolver(environ))
    if missing:
        _say('no key for ' + ', '.join(missing) + ': served agents that use it cannot answer until it is set')
    _write(home / PROVIDER_ENV, text + reranker_line(environ))
    _write(home / CONFIG_FILE, yaml.safe_dump(doc, sort_keys=False))
    from agentogami.hosts.package import POSTGRES_IMAGE, UI_IMAGE
    for image in (POSTGRES_IMAGE, UI_IMAGE):
        _pull(image)
    groups = sorted({socket_gid} - {GOLIVE_GID})
    os.setgroups(groups)
    os.setgid(GOLIVE_GID)
    os.setuid(GOLIVE_UID)
    os.environ['HOME'] = '/tmp'
    _say(f'serving Go live from {home}, chat pages on 127.0.0.1:{doc["ports"][0]}-{doc["ports"][1]}')
    os.execv(sys.executable, [sys.executable, '-m', 'agentogami.hosts.golive_deployer', '--config', str(home / CONFIG_FILE)])


if __name__ == '__main__':
    main()
