"""Shared by the developer-platform tests: a migrated Postgres schema behind the real unit of work, a fake sign-in, the Go
live spool with a deployer state written by hand, and a stand-in kernel with only what the Connect routes and the gateway use."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

from agentogami.contracts import Principal, PrincipalKind, SpecRef
from agentogami.hosts.auth import Unauthorized
from agentogami.hosts.golive_spool import ServeState, atomic_write
from agentogami.kernel.state import SqlUnitOfWorkFactory

NOW = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
SPEC = SpecRef(client_id='c1', name='bakery-assistant', version='v1', spec_hash='1' * 64)
PUBLIC = 'https://app.example.test'
SECRET = 'platform-gateway-secret-0123456789abcdef0123456789abcdef'


def person(subject='alice', client='c1', tenant=None) -> Principal:
    return Principal(client_id=client, tenant_id=tenant or f't-{subject}', subject_id=subject, kind=PrincipalKind.USER,
                     scopes=frozenset({'workspace.build'}))


class Authn:
    """A bearer token per person; anything else is Unauthorized (the real `bearer` dependency calls `authenticate`)."""

    def __init__(self, **tokens: Principal) -> None:
        self.tokens = {f'tok-{name}': who for name, who in tokens.items()}

    def authenticate(self, request, allow_query_token=False, **_more):
        header = request.headers.get('authorization', '')
        if header.startswith('Bearer ') and header[7:] in self.tokens:
            return self.tokens[header[7:]]
        raise Unauthorized('no token')


class Authority:
    def __init__(self, *actors: Principal) -> None:
        self.actors = {(a.client_id, a.tenant_id, a.subject_id): a for a in actors}

    async def current(self, client, tenant, subject):
        found = self.actors.get((client, tenant, subject))
        return None if found is None else SimpleNamespace(principal=found, roles=frozenset(), client_staff=False)


def bearer(name: str) -> dict[str, str]:
    return {'Authorization': f'Bearer tok-{name}'}


def kernel_of(engine, client_id: str = 'c1', clock=lambda: NOW):
    return SimpleNamespace(host=SimpleNamespace(units=SqlUnitOfWorkFactory(engine), settings=SimpleNamespace(client_id=client_id)),
                           clock=clock)


def serve_state(wid: str, *, audience='customer', upstream='http://aklive-aaaaaaaaaaaa-ui:8080', kind='serve', status='live',
                serving=True, spec: SpecRef = SPEC, gateway_sha256='current', origins=(), mcp=False) -> ServeState:
    """A state as the deployer writes it. `gateway_sha256='current'` is the digest of THIS platform's secret for the workspace (the
    agent was started with the secret the platform holds); None is an agent started without one, or with another secret."""
    from agentogami.hosts.developer_keys import GatewayConfig
    digest = GatewayConfig(secret=SECRET.encode(), public_url=PUBLIC).gateway_sha256(wid) if gateway_sha256 == 'current' else gateway_sha256
    return ServeState(workspace_id=wid, request_id='gl-' + 'a' * 32, kind=kind, status=status, spec_ref=spec,
                      serving=spec if serving else None, audience=audience, upstream=upstream, gateway_sha256=digest,
                      allowed_origins=tuple(origins), mcp=mcp, updated_at='2026-10-29T12:00:00+00:00')


def write_state(spool: Path, state: ServeState) -> None:
    folder = spool / 'state'
    folder.mkdir(parents=True, exist_ok=True)
    atomic_write(folder / f'{state.workspace_id}.json', json.dumps(state.dump()))
