"""03.15 / design 8.5: local operator queue, using inspect's host/bootstrap path.

The database operator selects a client and tenant, as `inspect` does. The CLI
principal is registered in the host's current-authority adapter; it is never a
caller-supplied identity. No composer, worker, scanner or destination is loaded.
Resolution records evidence only; continuation remains an explicit runtime resume.
"""
from datetime import datetime, timezone
import json
import os

from sqlalchemy import exc as sa_exc

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.contracts import OperationResolution, Principal, PrincipalKind
from agentogami.hosts.auth import Authenticator
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.hosts.inspect_run import InspectError, SUBJECT_ID
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import ENV_VAR, HostSettings
from agentogami.hosts.wiring import DatabaseNotMigrated, schema_is_behind
from agentogami.kernel.dispatch.resolution import OperatorQueue, OPERATOR_SCOPE
from agentogami.kernel.policy.authority import CurrentIdentity
from agentogami.kernel.policy.tenancy import CLIENT_WIDE_TENANT
from agentogami.kernel.state.event_loop import run_async


def reconcile(*, env="dev", tenant=None, op_id=None, resolution=None, evidence=None, limit=100, offset=0):
    """List unknown writes or record one operator resolution; no automatic resume."""
    environ = dict(os.environ)
    environ[ENV_VAR] = env
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        check_environment(client)
        tenant_id = tenant or settings.client_id
        if tenant_id == CLIENT_WIDE_TENANT:
            raise InspectError("name the operation's tenant; the client-wide tenant is reserved")
        actor = Principal(client_id=settings.client_id, tenant_id=tenant_id, subject_id=SUBJECT_ID,
                          kind=PrincipalKind.SERVICE, scopes=frozenset({OPERATOR_SCOPE}))
        async def go():
            async with bootstrap(settings, secrets=EnvSecretResolver(environ), database_ref=client.deploy.state.postgres_dsn) as host:
                service = OperatorQueue(host.units,
                    Authenticator((), identities=[CurrentIdentity(actor, frozenset())]),
                    clock=lambda: datetime.now(timezone.utc))
                try:
                    if op_id is None:
                        return await service.list_unknown(actor, limit=limit, offset=offset)
                    return await service.resolve_operation(op_id, OperationResolution(resolution), evidence, actor)
                except sa_exc.ProgrammingError as error:
                    if not schema_is_behind(error):
                        raise
                raise DatabaseNotMigrated()
        return run_async(go())
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None


def render(value, *, as_json):
    if as_json:
        return json.dumps([row.model_dump(mode="json") for row in value] if isinstance(value, tuple)
                          else value.model_dump(mode="json"), sort_keys=True, indent=2)
    rows = value if isinstance(value, tuple) else (value,)
    return "\n".join(f"{row.op_id}  {row.run_id}  {row.tool}  {row.status.value}"
                     + (f"  {row.resolution.value}" if row.resolution else "") for row in rows) or "No unknown operations."
