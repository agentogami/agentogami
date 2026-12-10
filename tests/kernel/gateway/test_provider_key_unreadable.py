"""A provider key saved under one key-encryption key (`AGENTOGAMI_PROVIDER_KEK`) and read after the operator set another: the row is
still there, but it no longer opens. Models & Providers must say so (the card's `key_unreadable`), and every read of the key fails
closed as `internal`, never with the key, its ciphertext or a 500.
"""
from __future__ import annotations

import logging

from gateway_harness import BudgetDb
from sqlalchemy.ext.asyncio import AsyncEngine

from agentogami.contracts import Scope, SecretErrorKind, SecretUnavailable
from agentogami.hosts.tenant_providers import TenantProviderStore
from agentogami.kernel.state import SqlUnitOfWorkFactory

CLIENT, TENANT = "c1", "t-kek-rotated"
KEY = "sk-or-sealed-under-the-old-kek-0123456789"   # a literal fake, never a real credential
OLD, NEW = b"o" * 32, b"n" * 32


def test_a_key_sealed_under_another_kek_is_listed_unreadable_and_never_opens(gateway_db: BudgetDb, caplog) -> None:
    async def go(engine: AsyncEngine):
        units = SqlUnitOfWorkFactory(engine)
        async with units(Scope.system(CLIENT)) as uow:
            await TenantProviderStore(kek=OLD).set_key(uow.session, client_id=CLIENT, tenant_id=TENANT, provider_id="openrouter",
                                                       raw_key=KEY, base_url=None, updated_by="owner", deployment_mode="cloud")
        async with units(Scope.system(CLIENT)) as uow:
            before = await TenantProviderStore(kek=OLD).list_keys(uow.session, client_id=CLIENT, tenant_id=TENANT)
            after = await TenantProviderStore(kek=NEW).list_keys(uow.session, client_id=CLIENT, tenant_id=TENANT)
            try:
                await TenantProviderStore(kek=NEW).resolve_key(uow.session, client_id=CLIENT, tenant_id=TENANT, provider_id="openrouter")
            except SecretUnavailable as refused:
                failure = refused
            else:
                failure = None
        async with units(Scope.system(CLIENT)) as uow:
            await TenantProviderStore(kek=NEW).delete_key(uow.session, client_id=CLIENT, tenant_id=TENANT, provider_id="openrouter")
        return before, after, failure

    with caplog.at_level(logging.DEBUG):
        before, after, failure = gateway_db.run(go)
    assert [row["readable"] for row in before] == [True]
    assert [(row["provider_id"], row["readable"], row["key_suffix"]) for row in after] == [("openrouter", False, before[0]["key_suffix"])]
    assert failure is not None and failure.kind is SecretErrorKind.INTERNAL
    # attack: nothing the listing or the log carries holds the key
    assert KEY not in repr(after) and KEY not in caplog.text and KEY[:-4] not in caplog.text
