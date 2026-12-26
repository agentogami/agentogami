"""03.27, design 12.6: expand the selected deployment before opening its kernel.

Reuse inspect_run's settings/client/bootstrap path and the packaged Alembic runner
. No composition,
provider credentials, workers or approval callbacks run during migration.
"""

from __future__ import annotations

import os
from collections.abc import Mapping

from alembic.runtime.migration import MigrationContext
from alembic.util.exc import CommandError

from agentogami.adapters.secrets import EnvSecretResolver
from agentogami.hosts.bootstrap import bootstrap
from agentogami.hosts.client import check_environment, load_client
from agentogami.hosts.inspect_run import InspectError
from agentogami.hosts.refusals import REFUSED, refusal_for
from agentogami.hosts.settings import ENV_VAR, HostSettings
from agentogami.kernel.state.event_loop import run_async
from agentogami.kernel.state.migrate import MigrationRefused, pending_kinds, upgrade


def migrate(*, env: str = "dev", environ: Mapping[str, str] | None = None, contract: bool = False) -> str:
    """Upgrade the host's database and return its actual revision; never open_kernel."""
    async def apply(engine) -> str:
        await upgrade(engine, contract=contract)
        async with engine.connect() as connection:
            return await connection.run_sync(lambda conn: MigrationContext.configure(conn).get_current_revision())

    return _on_database(apply, env, environ)


def plan(*, env: str = "dev", environ: Mapping[str, str] | None = None) -> list[str | None]:
    """The kinds of the migrations that wait for the host's database (`expand`: earlier code runs on it), oldest first; changes nothing."""
    return _on_database(pending_kinds, env, environ)


def _on_database(work, env: str, environ: Mapping[str, str] | None):
    environ = dict(os.environ if environ is None else environ)
    environ[ENV_VAR] = env
    settings = None
    try:
        settings = HostSettings.from_env(environ)
        client = load_client(settings.client_root, settings.env)
        check_environment(client)

        async def on_engine():
            async with bootstrap(settings, secrets=EnvSecretResolver(environ),
                                 database_ref=client.deploy.state.postgres_dsn) as host:
                return await work(host.engine)

        return run_async(on_engine())
    except MigrationRefused as error:
        raise InspectError(str(error)) from None
    except REFUSED as error:
        raise InspectError(refusal_for(error, settings).why) from None
    except CommandError:
        # Alembic quotes the revision stored in the database. Keep untrusted
        # database contents out of CLI output, as refusal_for does for driver errors.
        raise InspectError("database migration history is incompatible; check its revision") from None
