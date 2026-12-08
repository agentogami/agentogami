"""/04.86: one sorted custody scope for DB and SSH companion refs."""
from contextlib import asynccontextmanager

from agentogami.adapters.secrets.sealed_pg import SealedSecretResolver
from agentogami.adapters.sql import SqlBinding
from agentogami.contracts import NotFound, Secret, SecretRef
from agentogami.hosts import credential_rows as rows
from agentogami.kernel.policy import scope_of


async def locked_sql_rows(service, uow, actor, binding):
    """Policy-first sorted companion locks, also used for result acceptance."""
    await service._authorize(uow, actor)
    versions = {binding.credential.secret: int(binding.credential_version),
                binding.ssh.credential.secret: int(binding.ssh.credential_version)}
    current, matches = {}, True
    for ref, version in sorted(versions.items()):
        try:
            row = await rows.owned(uow, ref, actor, lock=True)
        except NotFound:
            row = None
        current[ref] = row
        if row is None or row['revision'] != version:
            matches = False
    await service._authorize(uow, actor)
    root, companion = current[binding.credential.secret], current[binding.ssh.credential.secret]
    if (root is None or companion is None or root['kind'] not in ('postgresql', 'mysql')
            or companion['kind'] != 'ssh' or companion['destination'] is not None):
        matches = False
    else:
        try:
            if binding != SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                    binding.credential, root['revision'], root['destination']):
                matches = False
        except ValueError:
            matches = False  # a malformed stored destination is a changed binding
    return current, matches


class SqlCredentialResolver(SealedSecretResolver):
    def __init__(self, *args, service, actor, ref, revision, generation, custody=None, recheck=None, **kwargs):
        super().__init__(*args, **kwargs)
        self._service, self._actor, self._ref = service, actor, ref
        self._revision, self._generation = revision, generation
        self._custody, self._recheck = custody, recheck

    @asynccontextmanager
    async def _resolve_sql_scoped(self, binding):
        service, actor = self._service, self._actor
        if (binding.ssh is None or binding.credential.secret != self._ref
                or (binding.client_id, binding.tenant_id, binding.subject_id) !=
                   (actor.client_id, actor.tenant_id, actor.subject_id)):
            raise NotFound("credential binding changed")
        versions = {self._ref: int(binding.credential_version),
                    binding.ssh.credential.secret: int(binding.ssh.credential_version)}
        prepared = {}
        
        # external key I/O before locks, policy first, every ref sorted, final
        # current authority after waits, then all decryptions without an await.
        for ref, version in sorted(versions.items()):
            resolver = service._resolver(actor, ref, revision=version)
            candidate = await resolver._prepare(SecretRef(secret=ref))
            if not isinstance(candidate, tuple):
                raise NotFound("credential unavailable")
            prepared[ref] = candidate
        custody = (lambda: service._kernel.host.units(scope_of(actor))) if self._custody is None else self._custody
        async with custody() as uow:
            current, matches = await locked_sql_rows(service, uow, actor, binding)
            if not matches:
                raise NotFound('credential binding changed')
            fields = ("client_id", "tenant_id", "ref", "owner_subject_id", "revision",
                      "key_id", "kind", "destination", "nonce", "ciphertext")
            for ref, (observed, _) in prepared.items():
                value = current[ref]
                if (value is None or value["revision"] != versions[ref]
                        or any(value[name] != observed[name] for name in fields)):
                    raise NotFound("credential changed")
            root, companion = current[self._ref], current[binding.ssh.credential.secret]
            if (root["kind"] not in ("postgresql", "mysql") or companion["kind"] != "ssh"
                    or companion["destination"] is not None
                    or (self._revision is not None and root["revision"] != self._revision)
                    or (self._generation is not None and root["probe_generation"] != self._generation)
                    or binding != SqlBinding.from_metadata(actor.client_id, actor.tenant_id, actor.subject_id,
                        binding.credential, root["revision"], root["destination"])):
                raise NotFound("credential binding changed")
            if self._recheck is not None:
                await self._recheck(uow)
            values = {ref: self._decrypt(observed, key) for ref, (observed, key) in prepared.items()}
            if not all(isinstance(value, Secret) for value in values.values()):
                raise NotFound("credential unavailable")
            yield values[self._ref], values[binding.ssh.credential.secret]
