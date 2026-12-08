"""04.88a/D153: current credential-card authority for fixed trusted metadata.

This reusable host service is deliberately not a route or a model capability.
No task or row approval is minted; plaintext stays in the existing SQL resolver.
"""
from agentogami.adapters.sql import MySQLDriver, PostgresDriver, SqlBinding, SqlHelper, SqlResult
from agentogami.adapters.sql.introspection import IntrospectionResult, SqlIntrospector
from agentogami.contracts import NotFound, SecretRef
from agentogami.hosts import credential_rows as rows
from agentogami.kernel.policy import scope_of

_TIMEOUT_MS = 30_000


def _same_mark(current, row) -> bool:
    return current["dedicated"] == row["dedicated"] and current["dedicated_mark"] == row["dedicated_mark"]


class CredentialIntrospection:
    """Compose the credential service's exact revision/destination and custody."""
    # Reuse the supervised native-operation deadline, including authority waits
    # before the adapter starts. Nested adapter/native budgets inherit its minimum.
    _deadline = SqlHelper._deadline

    def __init__(self, credentials, *, driver=None):
        self._credentials, self._driver = credentials, driver

    async def introspect(self, actor, ref, *, expected_revision=None, profile=None):
        """The login's schema; with `profile` ({schema.table: [columns]}) also those columns' profile, whose values show
        only when the owner marked the login as belonging only to this client, read here at the read."""
        result = await self._deadline(lambda: self._introspect(actor, ref, expected_revision=expected_revision,
                                                               profile=profile), _TIMEOUT_MS)
        if isinstance(result, SqlResult):
            return IntrospectionResult(False, result.error)
        return result

    async def _introspect(self, actor, ref, *, expected_revision=None, profile=None):
        service = self._credentials
        async with service._kernel.host.units(scope_of(actor)) as uow:
            await service._authorize(uow, actor)
            row = await rows.owned(uow, ref, actor, lock=True)
            await service._authorize(uow, actor)  # current authority after lock wait
            if (row is None or row["kind"] not in {"postgresql", "mysql"}
                    or (expected_revision is not None and row["revision"] != expected_revision)):
                raise NotFound("no owned SQL credential")
            binding = SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                SecretRef(secret=ref), str(row["revision"]), row["destination"])

        async def authorize(current_actor, current_binding, action):
            async with service._kernel.host.units(scope_of(current_actor)) as uow:
                await service._authorize(uow, current_actor)
                current = await rows.owned(uow, ref, current_actor)
                return (action == "introspect" and current_binding == binding and current is not None
                    and current["revision"] == row["revision"] and current["kind"] == row["kind"]
                    and current["destination"] == row["destination"] and (profile is None or _same_mark(current, row)))

        async def recheck(uow):
            # Under the custody lock held through the read, the owner's mark is still the one the profile's values were
            # decided from (marking does not move the revision); an unmark waits for the read, so none lands during it
            current = await rows.owned(uow, ref, actor)
            if current is None or not _same_mark(current, row):
                raise NotFound("credential mark changed")

        driver = self._driver
        if driver is None:
            driver = PostgresDriver() if row["kind"] == "postgresql" else MySQLDriver()
        return await SqlIntrospector(binding=binding, driver=driver, authorize_metadata=authorize,
            secrets=service._resolver(actor, ref, revision=row["revision"],
                                     _recheck=None if profile is None else recheck)).introspect(
                actor, profile=profile, values=row["dedicated"] is True)
